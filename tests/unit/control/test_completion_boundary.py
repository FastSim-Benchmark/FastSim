from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from fastsim.control.audit import ControlAuditEnvelope, ControlAuditHub, ControlAuditKind
from fastsim.control.authority import ControlAuthorityDriver
from fastsim.control.contracts import (
    ActuatorResource,
    AuthorityActuationPort,
    ChunkExecutionPolicy,
    ChunkStatus,
    ControlChunk,
    ControlFrame,
    ControlTrack,
    PreemptionPolicy,
    ResourceGroupId,
    ResourceSet,
    SessionPolicy,
    TerminalPolicy,
    WorldDependencyStamp,
)
from fastsim.control.controllers import default_passthrough_registry
from fastsim.control.errors import ControlBackendError, ControlRunCompletingError
from fastsim.control.executor import ControlChunkExecutor
from fastsim.control.service import ControlService
from fastsim.runtime import BackendTick, EntityId, RuntimeKernel, RuntimeOptions, RuntimeState


class _Backend:
    def __init__(self, *, dt: float = 0.01, gate_step: bool = False) -> None:
        self.dt = dt
        self.tick = 0
        self.sim_time_s = 0.0
        self.gate_step = gate_step
        self.step_entered = threading.Event()
        self.step_release = threading.Event()

    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        del plan, seed
        return BackendTick(0, 0.0)

    def reset(self, *, seed: int) -> BackendTick:
        del seed
        self.tick = 0
        self.sim_time_s = 0.0
        return BackendTick(0, 0.0)

    def step(self) -> BackendTick:
        self.step_entered.set()
        if self.gate_step and not self.step_release.wait(2.0):
            raise TimeoutError("test did not release the physics step")
        self.tick += 1
        self.sim_time_s = self.tick * self.dt
        return BackendTick(self.tick, self.sim_time_s)

    def read_observation(self, entity_id: str, provider_key: str) -> object:
        raise AssertionError(f"unexpected observation read {entity_id}:{provider_key}")

    def close(self) -> None:
        return None


class _DependencyProvider:
    def current(self, *, generation: int, scopes: tuple[str, ...]) -> WorldDependencyStamp:
        return WorldDependencyStamp(
            generation,
            "scene-static",
            "collision-static",
            tuple((scope, f"revision-{scope}") for scope in scopes),
        )


class _Actuation(AuthorityActuationPort):
    def __init__(self, *, fail_hold: bool = False) -> None:
        self.frames = []
        self.terminals: list[tuple[ResourceSet, TerminalPolicy]] = []
        self.fail_hold = fail_hold

    def apply_control(self, frame) -> None:
        self.frames.append(frame)

    def apply_terminal(self, resources: ResourceSet, policy: TerminalPolicy) -> None:
        self.terminals.append((resources, policy))
        if self.fail_hold:
            raise ControlBackendError("completion HOLD failed")

    def controller_converged(self, controller, resource) -> bool:
        del controller, resource
        return False


class _BlockingCommand:
    operation = "tests.block_authority"

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def execute(self, backend, context) -> None:
        del backend, context
        self.entered.set()
        if not self.release.wait(2.0):
            raise TimeoutError("test did not release authority")


class _BlockingGatePublication(threading.Event):
    """Expose the gate while holding its caller inside ``set``."""

    def __init__(self) -> None:
        super().__init__()
        self.set_entered = threading.Event()
        self.set_release = threading.Event()

    def set(self) -> None:
        super().set()
        self.set_entered.set()
        if not self.set_release.wait(2.0):
            raise TimeoutError("test did not release completion gate publication")


class _Harness:
    def __init__(
        self,
        *,
        gate_step: bool = False,
        fail_hold: bool = False,
        step_pacing_seconds: float | None = 0.001,
    ) -> None:
        self.backend = _Backend(gate_step=gate_step)
        self.actuation = _Actuation(fail_hold=fail_hold)
        self.audit_hub = ControlAuditHub()
        holder: dict[str, RuntimeKernel] = {}
        self.completion_authority_submissions: list[object] = []

        def submit_authority(command, **kwargs):
            if getattr(command, "operation", None) == "control.completion_boundary":
                self.completion_authority_submissions.append(command)
            return holder["runtime"].submit_authority(command, **kwargs)

        self.executor = ControlChunkExecutor(
            "run-completion",
            controller_registry=default_passthrough_registry(),
            dependency_provider=_DependencyProvider(),
            authority_submitter=submit_authority,
            audit_hub=self.audit_hub,
        )
        self.driver = ControlAuthorityDriver(self.executor, self.actuation)
        self.runtime = RuntimeKernel(
            SimpleNamespace(runtime={"seed": 23, "physics_hz": 100.0}),
            self.backend,
            run_id="run-completion",
            options=RuntimeOptions(step_pacing_seconds=step_pacing_seconds),
            authority_participants=(self.driver.participant_spec(),),
        )
        holder["runtime"] = self.runtime
        self.service = ControlService(self.executor)
        self.executor.request_start().result(1.0)
        self.runtime.prepare(timeout=1.0)
        self.arm = ActuatorResource(EntityId("robots.droid"), ResourceGroupId("arm"))
        self.gripper = ActuatorResource(EntityId("robots.droid"), ResourceGroupId("gripper"))
        self.bound = self.service.bind_session_factory(
            SessionPolicy(
                principal_id="plugin:rules",
                source_id="rules",
                allowed_resources=ResourceSet((self.arm, self.gripper)),
                observation_channels=(),
                precedence_tier=0,
            )
        )

    def close(self) -> None:
        if self.runtime.state in {RuntimeState.READY, RuntimeState.RUNNING, RuntimeState.PAUSED}:
            self.executor.request_close().result(1.0)
        if self.runtime.state is not RuntimeState.CLOSED:
            self.runtime.close(timeout=1.0)


def _chunk(session, context, chunk_id: str, resources: tuple[ActuatorResource, ...]) -> ControlChunk:
    return ControlChunk(
        run_id="run-completion",
        chunk_id=chunk_id,
        session_id=session.session_id,
        generation=context.generation,
        dependency=context.dependency,
        observation=context.observation_ref,
        tracks=tuple(
            ControlTrack(
                track_id=str(resource.group),
                resource=resource,
                controller="joint.passthrough@1",
                command_space="joint.position@1",
                frames=(
                    ControlFrame(0.0, (f"{resource.group}_joint",), (0.1,), ("rad",)),
                    ControlFrame(1.0, (f"{resource.group}_joint",), (0.9,), ("rad",)),
                ),
            )
            for resource in resources
        ),
        execution=ChunkExecutionPolicy(preemption=PreemptionPolicy.DENY, terminal=TerminalPolicy.ZERO),
    )


def _wait_until(predicate, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.001)
    raise TimeoutError("condition did not become true")


def _audit_through(subscription, sequence: int) -> list[ControlAuditEnvelope]:
    items: list[ControlAuditEnvelope] = []
    while not items or items[-1].sequence < sequence:
        item = subscription.get(1.0)
        assert isinstance(item, ControlAuditEnvelope)
        items.append(item)
    return items


def test_running_tick_completion_cancels_queued_and_active_at_one_boundary() -> None:
    harness = _Harness(gate_step=True)
    audit = harness.audit_hub.subscribe(256, 16 * 1024 * 1024)
    try:
        session = harness.bound.open_session()
        context = session.observe(timeout=1.0)
        active = session.submit(_chunk(session, context, "active", (harness.arm, harness.gripper)))
        queued = session.submit(_chunk(session, context, "queued", (harness.arm,)))
        assert active.wait_admitted(1.0).accepted_sequence == 1
        assert queued.wait_admitted(1.0).accepted_sequence == 2

        harness.runtime.start(timeout=1.0)
        assert harness.backend.step_entered.wait(1.0)
        outer = harness.service.request_completion_boundary()
        operation = outer.result(1.0)

        with pytest.raises(ControlRunCompletingError, match=r"^RUN_COMPLETING$"):
            harness.bound.open_session()
        rejected = session.submit(_chunk(session, context, "rejected", (harness.gripper,)))
        with pytest.raises(ControlRunCompletingError, match=r"^RUN_COMPLETING$"):
            rejected.wait_admitted(1.0)
        rejected_result = rejected.wait_result(1.0)
        assert rejected_result.status is ChunkStatus.REJECTED
        assert rejected_result.reason_code == "RUN_COMPLETING"

        harness.backend.step_release.set()
        receipt = operation.result(1.0)
        _wait_until(lambda: harness.runtime.state is RuntimeState.PAUSED)

        active_result = active.wait_result(1.0)
        queued_result = queued.wait_result(1.0)
        assert active_result.status is queued_result.status is ChunkStatus.CANCELLED
        assert active_result.finished_tick == queued_result.finished_tick == receipt.sim_tick == 1
        assert active_result.applied_frames == 2
        assert queued_result.applied_frames == 0
        assert receipt.queued_cancelled == 1
        assert receipt.active_cancelled == 1
        assert receipt.held_resource_count == 2
        assert receipt.terminal_result_count == 2

        assert len(harness.actuation.terminals) == 1
        held, terminal_policy = harness.actuation.terminals[0]
        assert held == ResourceSet((harness.arm, harness.gripper))
        assert terminal_policy is TerminalPolicy.HOLD

        audit_items = _audit_through(audit, receipt.last_audit_sequence)
        terminal_results = [
            item.payload.chunk_id for item in audit_items if item.kind is ControlAuditKind.CHUNK_RESULT
        ]
        assert terminal_results[-2:] == ["active", "queued"]
        terminal_events = [
            item.payload.chunk_id
            for item in audit_items
            if item.kind is ControlAuditKind.CONTROL_EVENT
            and item.payload.kind.value == "chunk_cancelled"
        ]
        assert terminal_events[-2:] == ["active", "queued"]
        assert audit_items[-1].sequence == receipt.last_audit_sequence

        assert harness.service.request_completion_boundary() is outer
        assert outer.result(0.0) is operation
        assert operation.result(0.0) == receipt
        assert len(harness.actuation.terminals) == 1
    finally:
        harness.backend.step_release.set()
        harness.close()


def test_paused_completion_uses_existing_boundary_and_survives_reset() -> None:
    harness = _Harness(step_pacing_seconds=0.2)
    try:
        session = harness.bound.open_session()
        context = session.observe(timeout=1.0)
        active = session.submit(_chunk(session, context, "paused-active", (harness.arm,)))
        active.wait_admitted(1.0)
        harness.runtime.start(timeout=1.0)
        _wait_until(lambda: len(harness.actuation.frames) >= 1)
        paused = harness.runtime.pause(timeout=1.0)
        boundary_tick = paused.tick
        backend_tick = harness.backend.tick

        operation = harness.service.request_completion_boundary().result(1.0)
        receipt = operation.result(1.0)
        assert receipt.sim_tick == boundary_tick
        assert harness.backend.tick == backend_tick
        assert harness.runtime.state is RuntimeState.PAUSED
        assert active.wait_result(1.0).finished_tick == boundary_tick
        assert len(harness.actuation.terminals) == 1

        reset = harness.runtime.reset(timeout=1.0)
        assert reset.state is RuntimeState.PAUSED
        assert reset.generation == 2
        with pytest.raises(ControlRunCompletingError, match=r"^RUN_COMPLETING$"):
            harness.bound.open_session()
    finally:
        harness.close()


def test_submit_racing_gate_is_rejected_by_authority_second_check() -> None:
    harness = _Harness(step_pacing_seconds=None)
    blocker = _BlockingCommand()
    try:
        session = harness.bound.open_session()
        context = session.observe(timeout=1.0)
        blocking_ticket = harness.runtime.submit_authority(blocker)
        assert blocker.entered.wait(1.0)

        raced = session.submit(_chunk(session, context, "raced", (harness.arm,)))
        admission_operation = raced.admission.result(1.0)
        boundary_operation = harness.service.request_completion_boundary().result(1.0)
        blocker.release.set()
        blocking_ticket.result(1.0)

        with pytest.raises(ControlRunCompletingError, match=r"^RUN_COMPLETING$"):
            admission_operation.result(1.0)
        result = raced.wait_result(1.0)
        assert result.status is ChunkStatus.REJECTED
        assert result.reason_code == "RUN_COMPLETING"
        receipt = boundary_operation.result(1.0)
        assert receipt.sim_tick == 0
        assert harness.backend.tick == 0
    finally:
        blocker.release.set()
        harness.close()


def test_concurrent_completion_requests_share_one_gate_and_authority_operation() -> None:
    harness = _Harness(step_pacing_seconds=None)
    callers = 24
    barrier = threading.Barrier(callers)
    requests = []
    failures: list[BaseException] = []
    results_lock = threading.Lock()

    def request_boundary() -> None:
        try:
            barrier.wait(timeout=1.0)
            request = harness.service.request_completion_boundary()
            with results_lock:
                requests.append(request)
        except BaseException as error:
            with results_lock:
                failures.append(error)

    threads = [threading.Thread(target=request_boundary) for _ in range(callers)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(1.0)
        assert all(not thread.is_alive() for thread in threads)
        assert not failures
        assert len(requests) == callers
        assert len({id(request) for request in requests}) == 1

        operation = requests[0].result(1.0)
        receipt = operation.result(1.0)
        assert receipt.sim_tick == 0
        assert receipt.terminal_result_count == 0
        assert all(request.result(0.0) is operation for request in requests)
        assert not harness.actuation.terminals
    finally:
        for thread in threads:
            thread.join(1.0)
        harness.close()


def test_completion_hold_failure_is_fatal_and_never_forges_receipt_or_retries_hold() -> None:
    harness = _Harness(gate_step=True, fail_hold=True)
    try:
        session = harness.bound.open_session()
        context = session.observe(timeout=1.0)
        active = session.submit(_chunk(session, context, "hold-fails", (harness.arm, harness.gripper)))
        active.wait_admitted(1.0)
        harness.runtime.start(timeout=1.0)
        assert harness.backend.step_entered.wait(1.0)
        outer = harness.service.request_completion_boundary()
        operation = outer.result(1.0)
        harness.backend.step_release.set()

        with pytest.raises(ControlBackendError, match="completion HOLD failed"):
            operation.result(1.0)
        _wait_until(lambda: harness.runtime.state is RuntimeState.FAILED)
        assert active.wait_result(1.0).status is ChunkStatus.CANCELLED
        assert len(harness.actuation.terminals) == 1
        assert harness.service.request_completion_boundary() is outer
        with pytest.raises(ControlBackendError, match="completion HOLD failed"):
            outer.result(0.0).result(0.0)
        assert len(harness.actuation.terminals) == 1
    finally:
        harness.backend.step_release.set()
        harness.close()


def test_completion_operation_is_published_before_gate_can_win_success_race() -> None:
    harness = _Harness(gate_step=True)
    gate = _BlockingGatePublication()
    requests = []
    failures: list[BaseException] = []

    def request_boundary() -> None:
        try:
            requests.append(harness.service.request_completion_boundary())
        except BaseException as error:
            failures.append(error)

    request_thread = threading.Thread(target=request_boundary)
    try:
        session = harness.bound.open_session()
        context = session.observe(timeout=1.0)
        active = session.submit(_chunk(session, context, "publication-success", (harness.arm,)))
        active.wait_admitted(1.0)
        harness.executor._completion_requested = gate

        harness.runtime.start(timeout=1.0)
        assert harness.backend.step_entered.wait(1.0)
        request_thread.start()
        assert gate.set_entered.wait(1.0)

        # Authority can observe and complete the gate while the requesting
        # thread has not yet enqueued its explicit authority command.
        harness.backend.step_release.set()
        _wait_until(lambda: harness.runtime.state is RuntimeState.PAUSED)
        result = active.wait_result(1.0)
        assert result.status is ChunkStatus.CANCELLED

        gate.set_release.set()
        request_thread.join(1.0)
        assert not request_thread.is_alive()
        assert not failures
        assert len(requests) == 1
        operation = requests[0].result(1.0)
        receipt = operation.result(0.0)
        assert receipt.sim_tick == result.finished_tick == 1
        assert len(harness.actuation.terminals) == 1
        # ``submit`` must observe the authority-settled operation and avoid a
        # redundant late command after Runtime has already paused.
        assert not harness.completion_authority_submissions
    finally:
        gate.set_release.set()
        harness.backend.step_release.set()
        request_thread.join(1.0)
        harness.close()


def test_completion_operation_preserves_hold_failure_when_gate_wins_race() -> None:
    harness = _Harness(gate_step=True, fail_hold=True)
    gate = _BlockingGatePublication()
    requests = []
    failures: list[BaseException] = []

    def request_boundary() -> None:
        try:
            requests.append(harness.service.request_completion_boundary())
        except BaseException as error:
            failures.append(error)

    request_thread = threading.Thread(target=request_boundary)
    try:
        session = harness.bound.open_session()
        context = session.observe(timeout=1.0)
        active = session.submit(_chunk(session, context, "publication-failure", (harness.arm,)))
        active.wait_admitted(1.0)
        harness.executor._completion_requested = gate

        harness.runtime.start(timeout=1.0)
        assert harness.backend.step_entered.wait(1.0)
        request_thread.start()
        assert gate.set_entered.wait(1.0)

        harness.backend.step_release.set()
        _wait_until(lambda: harness.runtime.state is RuntimeState.FAILED)
        assert active.wait_result(1.0).status is ChunkStatus.CANCELLED

        gate.set_release.set()
        request_thread.join(1.0)
        assert not request_thread.is_alive()
        assert not failures
        assert len(requests) == 1
        operation = requests[0].result(1.0)
        with pytest.raises(ControlBackendError, match="completion HOLD failed"):
            operation.result(0.0)
        assert len(harness.actuation.terminals) == 1
        # The original portable backend failure is already settled before
        # coordination resumes, so a failed Runtime cannot replace it.
        assert not harness.completion_authority_submissions
    finally:
        gate.set_release.set()
        harness.backend.step_release.set()
        request_thread.join(1.0)
        harness.close()
