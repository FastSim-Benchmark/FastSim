from __future__ import annotations

import threading
from contextlib import suppress
from types import SimpleNamespace

import pytest

from fastsim.control.audit import ControlAdmissionFailure, ControlAuditEnvelope, ControlAuditHub, ControlAuditKind
from fastsim.control.authority import ControlAuthorityDriver
from fastsim.control.contracts import (
    ActuatorResource,
    AuthorityActuationPort,
    ChunkExecutionPolicy,
    CommandSpaceId,
    ControlChunk,
    ControlFrame,
    ControllerId,
    ControlTrack,
    PreemptionPolicy,
    ResourceGroupId,
    ResourceSet,
    SessionPolicy,
    WorldDependencyStamp,
)
from fastsim.control.controllers import default_passthrough_registry
from fastsim.control.errors import ControlAuditOverflowError, ControlGenerationError, ControlValidationError
from fastsim.control.executor import ControlChunkExecutor
from fastsim.control.service import ControlService
from fastsim.runtime import BackendTick, EntityId, RuntimeKernel, RuntimeOptions, RuntimeState


class Backend:
    def __init__(self, dt: float = 0.01) -> None:
        self.dt = dt
        self.tick = 0
        self.sim_time = 0.0

    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        del plan, seed
        return BackendTick(0, 0.0)

    def reset(self, *, seed: int) -> BackendTick:
        del seed
        self.tick = 0
        self.sim_time = 0.0
        return BackendTick(0, 0.0)

    def step(self) -> BackendTick:
        self.tick += 1
        self.sim_time += self.dt
        return BackendTick(self.tick, self.sim_time)

    def read_observation(self, entity_id: str, provider_key: str) -> object:
        raise AssertionError(f"unexpected observation read {entity_id}:{provider_key}")

    def close(self) -> None:
        pass


class DependencyProvider:
    def current(self, *, generation: int, scopes: tuple[str, ...]) -> WorldDependencyStamp:
        return WorldDependencyStamp(
            generation,
            "scene-static",
            "collision-static",
            tuple((scope, f"revision-{scope}") for scope in scopes),
        )


class Actuation(AuthorityActuationPort):
    def __init__(self) -> None:
        self.frames = []
        self.terminals = []
        self.thread_ids: list[int] = []

    def apply_control(self, frame) -> None:
        self.thread_ids.append(threading.get_ident())
        self.frames.append(frame)

    def apply_terminal(self, resources, policy) -> None:
        self.thread_ids.append(threading.get_ident())
        self.terminals.append((resources, policy))

    def controller_converged(self, controller, resource) -> bool:
        del controller, resource
        return False


def test_open_submit_single_tick_apply_and_post_commit_result() -> None:
    backend = Backend()
    dependency = DependencyProvider()
    actuation = Actuation()
    runtime_holder: dict[str, RuntimeKernel] = {}
    executor = ControlChunkExecutor(
        "run-control",
        controller_registry=default_passthrough_registry(),
        dependency_provider=dependency,
        authority_submitter=lambda command, **kwargs: runtime_holder["runtime"].submit_authority(command, **kwargs),
    )
    audit = executor.audit_hub.subscribe(64, 16 * 1024 * 1024)
    driver = ControlAuthorityDriver(executor, actuation)
    runtime = RuntimeKernel(
        SimpleNamespace(runtime={"seed": 7, "physics_hz": 100.0}),
        backend,
        run_id="run-control",
        options=RuntimeOptions(step_pacing_seconds=0.001),
        authority_participants=(driver.participant_spec(),),
    )
    runtime_holder["runtime"] = runtime
    executor.request_start().result(1)
    runtime.prepare(timeout=1)

    arm = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm"))
    policy = SessionPolicy(
        principal_id="plugin:test",
        source_id="test-source",
        allowed_resources=ResourceSet((arm,)),
        observation_channels=(),
        precedence_tier=0,
    )
    session = ControlService(executor).bind_session_factory(policy).open_session()
    context = session.observe(timeout=1)
    chunk = ControlChunk(
        run_id="run-control",
        chunk_id="single",
        session_id=session.session_id,
        generation=context.generation,
        dependency=context.dependency,
        observation=context.observation_ref,
        tracks=(
            ControlTrack(
                track_id="arm",
                resource=arm,
                controller=ControllerId("joint.passthrough@1"),
                command_space=CommandSpaceId("joint.position@1"),
                frames=(ControlFrame(0.0, ("joint1",), (0.25,), ("rad",)),),
            ),
        ),
    )
    submission = session.submit(chunk)
    admission = submission.wait_admitted(timeout=1)
    assert admission.accepted_tick == 0

    runtime.start(timeout=1)
    result = submission.wait_result(timeout=1)
    assert result.status.value == "succeeded"
    assert result.applied_frames == 1
    assert result.started_tick == result.finished_tick == 1
    assert result.final_observation is not None
    assert result.final_observation.sim_tick == 1
    assert [(frame.apply_tick, frame.commands[0].values) for frame in actuation.frames] == [(1, (0.25,))]
    assert set(actuation.thread_ids) == {runtime.authority_thread_id}

    audit_items: list[ControlAuditEnvelope] = []
    while not any(item.kind is ControlAuditKind.CHUNK_RESULT for item in audit_items):
        item = audit.get(1)
        assert isinstance(item, ControlAuditEnvelope)
        audit_items.append(item)
    kinds = [item.kind for item in audit_items]
    assert ControlAuditKind.SUBMITTED in kinds
    assert ControlAuditKind.CHUNK_ACCEPTED in kinds
    assert ControlAuditKind.APPLIED_FRAME in kinds
    assert ControlAuditKind.CONTROL_EVENT in kinds
    assert ControlAuditKind.CHUNK_RESULT in kinds
    assert next(item.payload for item in audit_items if item.kind is ControlAuditKind.CHUNK_ACCEPTED) == chunk
    assert (
        next(item.payload for item in audit_items if item.kind is ControlAuditKind.APPLIED_FRAME) == actuation.frames[0]
    )
    assert next(item.payload for item in audit_items if item.kind is ControlAuditKind.CHUNK_RESULT) == result

    runtime.close(timeout=1)
    assert audit.closed
    executor.request_close().result(1)


def test_rejected_submission_emits_sanitized_failure_and_terminal_result() -> None:
    backend = Backend()
    runtime_holder: dict[str, RuntimeKernel] = {}
    hub = ControlAuditHub()
    executor = ControlChunkExecutor(
        "run-audit-rejection",
        controller_registry=default_passthrough_registry(),
        dependency_provider=DependencyProvider(),
        authority_submitter=lambda command, **kwargs: runtime_holder["runtime"].submit_authority(command, **kwargs),
        audit_hub=hub,
    )
    audit = hub.subscribe(32, 16 * 1024 * 1024)
    runtime = RuntimeKernel(
        SimpleNamespace(runtime={"seed": 7, "physics_hz": 100.0}),
        backend,
        run_id="run-audit-rejection",
        authority_participants=(ControlAuthorityDriver(executor, Actuation()).participant_spec(),),
    )
    runtime_holder["runtime"] = runtime
    executor.request_start().result(1)
    runtime.prepare(timeout=1)
    arm = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm"))
    session = (
        ControlService(executor)
        .bind_session_factory(
            SessionPolicy(
                principal_id="plugin:test",
                source_id="test-source",
                allowed_resources=ResourceSet((arm,)),
                observation_channels=(),
                precedence_tier=0,
            )
        )
        .open_session()
    )
    context = session.observe(timeout=1)
    wrong_generation = context.generation + 1
    rejected_chunk = ControlChunk(
        run_id="run-audit-rejection",
        chunk_id="rejected",
        session_id=session.session_id,
        generation=wrong_generation,
        dependency=WorldDependencyStamp(wrong_generation, "scene-static", "collision-static"),
        observation=type(context.observation_ref)(
            context.observation_ref.run_id,
            wrong_generation,
            context.observation_ref.sim_tick,
            context.observation_ref.sim_time_s,
            context.observation_ref.sequence,
            context.observation_ref.captured_monotonic_ns,
            context.observation_ref.schema_version,
        ),
        tracks=(
            ControlTrack(
                track_id="arm",
                resource=arm,
                controller=ControllerId("joint.passthrough@1"),
                command_space=CommandSpaceId("joint.position@1"),
                frames=(ControlFrame(0.0, ("joint1",), (0.25,), ("rad",)),),
            ),
        ),
    )
    submission = session.submit(rejected_chunk)
    with pytest.raises(ControlGenerationError, match="generation"):
        submission.wait_admitted(timeout=1)
    result = submission.wait_result(timeout=1)
    assert result.status.value == "rejected"

    items: list[ControlAuditEnvelope] = []
    while not any(item.kind is ControlAuditKind.CHUNK_RESULT for item in items):
        value = audit.get(1)
        assert isinstance(value, ControlAuditEnvelope)
        items.append(value)
    rejection = next(item.payload for item in items if item.kind is ControlAuditKind.SUBMISSION_REJECTED)
    assert isinstance(rejection, ControlAdmissionFailure)
    assert rejection.attempt.chunk_id == "rejected"
    assert "exception" not in rejection.__dataclass_fields__
    assert next(item.payload for item in items if item.kind is ControlAuditKind.CHUNK_RESULT) == result

    runtime.close(timeout=1)
    executor.request_close().result(1)


def test_fail_run_audit_overflow_is_latched_and_fails_runtime_at_authority_boundary() -> None:
    backend = Backend()
    runtime_holder: dict[str, RuntimeKernel] = {}
    hub = ControlAuditHub()
    executor = ControlChunkExecutor(
        "run-audit-overflow",
        controller_registry=default_passthrough_registry(),
        dependency_provider=DependencyProvider(),
        authority_submitter=lambda command, **kwargs: runtime_holder["runtime"].submit_authority(command, **kwargs),
        audit_hub=hub,
    )
    hub.subscribe(1, 16 * 1024 * 1024)
    runtime = RuntimeKernel(
        SimpleNamespace(runtime={"seed": 7, "physics_hz": 100.0}),
        backend,
        run_id="run-audit-overflow",
        authority_participants=(ControlAuthorityDriver(executor, Actuation()).participant_spec(),),
    )
    runtime_holder["runtime"] = runtime
    executor.request_start().result(1)
    runtime.prepare(timeout=1)
    arm = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm"))
    session = (
        ControlService(executor)
        .bind_session_factory(
            SessionPolicy(
                principal_id="plugin:test",
                source_id="test-source",
                allowed_resources=ResourceSet((arm,)),
                observation_channels=(),
                precedence_tier=0,
            )
        )
        .open_session()
    )
    session.heartbeat(timeout=1).result(1)
    assert hub.fatal_error is not None

    runtime.start(timeout=1)
    failed = runtime.wait_until_terminated(timeout=1)
    assert failed.state is RuntimeState.FAILED
    assert isinstance(runtime.failure.__cause__, ControlAuditOverflowError)

    runtime.close(timeout=1)
    executor.request_close().result(1)


def test_observation_freshness_exact_latest_and_window_boundary() -> None:
    backend = Backend()
    actuation = Actuation()
    runtime_holder: dict[str, RuntimeKernel] = {}
    executor = ControlChunkExecutor(
        "run-freshness",
        controller_registry=default_passthrough_registry(),
        dependency_provider=DependencyProvider(),
        authority_submitter=lambda command, **kwargs: runtime_holder["runtime"].submit_authority(command, **kwargs),
    )
    runtime = RuntimeKernel(
        SimpleNamespace(runtime={"seed": 7, "physics_hz": 100.0}),
        backend,
        run_id="run-freshness",
        authority_participants=(ControlAuthorityDriver(executor, actuation).participant_spec(),),
    )
    runtime_holder["runtime"] = runtime
    executor.request_start().result(1)
    runtime.prepare(timeout=1)
    runtime.start(timeout=1)
    runtime.pause(timeout=1)
    runtime.reset(timeout=1)

    arm = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm"))
    service = ControlService(executor)
    exact = service.bind_session_factory(
        SessionPolicy(
            principal_id="plugin:exact",
            source_id="exact",
            allowed_resources=ResourceSet((arm,)),
            observation_channels=(),
            precedence_tier=0,
        )
    ).open_session()
    window = service.bind_session_factory(
        SessionPolicy(
            principal_id="plugin:window",
            source_id="window",
            allowed_resources=ResourceSet((arm,)),
            observation_channels=(),
            precedence_tier=0,
            max_observation_age_sim_s=0.02,
        )
    ).open_session()
    exact_tick_zero = exact.observe(timeout=1)
    window_tick_zero = window.observe(timeout=1)

    def chunk_for(session, context, chunk_id: str) -> ControlChunk:
        return ControlChunk(
            run_id="run-freshness",
            chunk_id=chunk_id,
            session_id=session.session_id,
            generation=context.generation,
            dependency=context.dependency,
            observation=context.observation_ref,
            tracks=(
                ControlTrack(
                    track_id="arm",
                    resource=arm,
                    controller=ControllerId("joint.passthrough@1"),
                    command_space=CommandSpaceId("joint.position@1"),
                    frames=(ControlFrame(0.0, ("joint1",), (0.25,), ("rad",)),),
                ),
            ),
        )

    runtime.single_step(timeout=1)
    exact_stale = exact.submit(chunk_for(exact, exact_tick_zero, "exact-stale"))
    with pytest.raises(ControlValidationError, match="exact-freshness"):
        exact_stale.wait_admitted(timeout=1)
    assert exact_stale.wait_result(timeout=1).status.value == "rejected"
    assert runtime.state.value == "paused"

    runtime.single_step(timeout=1)
    equal_boundary = window.submit(chunk_for(window, window_tick_zero, "window-equal"))
    equal_boundary.wait_admitted(timeout=1)
    assert window.cancel("window-equal", timeout=1).result(1)
    assert equal_boundary.wait_result(timeout=1).status.value == "cancelled"

    runtime.single_step(timeout=1)
    beyond_boundary = window.submit(chunk_for(window, window_tick_zero, "window-too-old"))
    with pytest.raises(ControlValidationError, match="freshness window"):
        beyond_boundary.wait_admitted(timeout=1)
    assert beyond_boundary.wait_result(timeout=1).status.value == "rejected"
    assert runtime.state.value == "paused"

    runtime.close(timeout=1)
    executor.request_close().result(1)


def test_preemption_transfers_overlap_without_loser_terminal_side_effect() -> None:
    backend = Backend()
    actuation = Actuation()
    runtime_holder: dict[str, RuntimeKernel] = {}
    executor = ControlChunkExecutor(
        "run-transfer",
        controller_registry=default_passthrough_registry(),
        dependency_provider=DependencyProvider(),
        authority_submitter=lambda command, **kwargs: runtime_holder["runtime"].submit_authority(command, **kwargs),
    )
    runtime = RuntimeKernel(
        SimpleNamespace(runtime={"seed": 7, "physics_hz": 100.0}),
        backend,
        run_id="run-transfer",
        authority_participants=(ControlAuthorityDriver(executor, actuation).participant_spec(),),
    )
    runtime_holder["runtime"] = runtime
    executor.request_start().result(1)
    runtime.prepare(timeout=1)
    runtime.start(timeout=1)
    runtime.pause(timeout=1)
    runtime.reset(timeout=1)

    arm = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm"))
    gripper = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("gripper"))
    service = ControlService(executor)
    low = service.bind_session_factory(
        SessionPolicy(
            principal_id="plugin:low",
            source_id="low",
            allowed_resources=ResourceSet((arm, gripper)),
            observation_channels=(),
            precedence_tier=2,
        )
    ).open_session()
    high = service.bind_session_factory(
        SessionPolicy(
            principal_id="plugin:high",
            source_id="high",
            allowed_resources=ResourceSet((arm,)),
            observation_channels=(),
            precedence_tier=0,
        )
    ).open_session()

    def track(track_id: str, resource: ActuatorResource, value: float) -> ControlTrack:
        return ControlTrack(
            track_id=track_id,
            resource=resource,
            controller=ControllerId("joint.passthrough@1"),
            command_space=CommandSpaceId("joint.position@1"),
            frames=(
                ControlFrame(0.0, (track_id,), (value,), ("rad",)),
                ControlFrame(1.0, (track_id,), (value,), ("rad",)),
            ),
        )

    low_context = low.observe(timeout=1)
    incumbent = low.submit(
        ControlChunk(
            run_id="run-transfer",
            chunk_id="incumbent",
            session_id=low.session_id,
            generation=low_context.generation,
            dependency=low_context.dependency,
            observation=low_context.observation_ref,
            tracks=(track("arm", arm, 1.0), track("gripper", gripper, 0.5)),
        )
    )
    incumbent.wait_admitted(timeout=1)
    runtime.single_step(timeout=1)

    high_context = high.observe(timeout=1)
    challenger = high.submit(
        ControlChunk(
            run_id="run-transfer",
            chunk_id="challenger",
            session_id=high.session_id,
            generation=high_context.generation,
            dependency=high_context.dependency,
            observation=high_context.observation_ref,
            tracks=(track("arm", arm, 9.0),),
        )
    )
    challenger.wait_admitted(timeout=1)
    actuation.terminals.clear()
    runtime.single_step(timeout=1)

    assert incumbent.wait_result(timeout=1).status.value == "preempted"
    assert not challenger.execution.done
    assert len(actuation.terminals) == 1
    assert tuple(actuation.terminals[0][0]) == (gripper,)
    assert all(arm not in resources for resources, _ in actuation.terminals)
    assert any(lease.chunk_id == "incumbent" and lease.status.value == "preempted" for lease in executor.leases)

    assert high.cancel("challenger", timeout=1).result(1)
    assert challenger.wait_result(timeout=1).status.value == "cancelled"
    runtime.close(timeout=1)
    executor.request_close().result(1)


def _self_preemption_harness():
    backend = Backend()
    actuation = Actuation()
    holder: dict[str, RuntimeKernel] = {}
    executor = ControlChunkExecutor(
        "run-self-preemption",
        controller_registry=default_passthrough_registry(),
        dependency_provider=DependencyProvider(),
        authority_submitter=lambda command, **kwargs: holder["runtime"].submit_authority(command, **kwargs),
    )
    runtime = RuntimeKernel(
        SimpleNamespace(runtime={"seed": 7, "physics_hz": 100.0}),
        backend,
        run_id="run-self-preemption",
        authority_participants=(ControlAuthorityDriver(executor, actuation).participant_spec(),),
    )
    holder["runtime"] = runtime
    executor.request_start().result(1.0)
    runtime.prepare(timeout=1.0)
    runtime.start(timeout=1.0)
    runtime.pause(timeout=1.0)
    runtime.reset(timeout=1.0)
    return runtime, executor, ControlService(executor), actuation


def _self_preemption_session(
    service: ControlService,
    source: str,
    resources: tuple[ActuatorResource, ...],
    *,
    may_preempt: bool = True,
    precedence_tier: int = 0,
):
    return service.bind_session_factory(
        SessionPolicy(
            principal_id=f"plugin:{source}",
            source_id=source,
            allowed_resources=ResourceSet(resources),
            observation_channels=(),
            precedence_tier=precedence_tier,
            may_preempt=may_preempt,
        )
    ).open_session()


def _self_preemption_track(
    track_id: str,
    resource: ActuatorResource,
    value: float,
) -> ControlTrack:
    return ControlTrack(
        track_id=track_id,
        resource=resource,
        controller="joint.passthrough@1",
        command_space="joint.position@1",
        frames=(
            ControlFrame(0.0, (track_id,), (value,), ("rad",)),
            ControlFrame(1.0, (track_id,), (value,), ("rad",)),
        ),
    )


def _self_preemption_chunk(
    session,
    chunk_id: str,
    tracks: tuple[ControlTrack, ...],
    *,
    preemption: PreemptionPolicy = PreemptionPolicy.ALLOW,
) -> ControlChunk:
    context = session.observe(timeout=1.0)
    return ControlChunk(
        run_id="run-self-preemption",
        chunk_id=chunk_id,
        session_id=session.session_id,
        generation=context.generation,
        dependency=context.dependency,
        observation=context.observation_ref,
        tracks=tracks,
        execution=ChunkExecutionPolicy(preemption=preemption),
    )


def _close_self_preemption(runtime, executor, sessions) -> None:
    for session in reversed(sessions):
        with suppress(Exception):
            session.close(timeout=1.0)
    with suppress(Exception):
        runtime.close(timeout=1.0)
    with suppress(Exception):
        executor.request_close().result(1.0)


def test_same_session_new_chunk_preempts_old_chunk_at_authority_boundary() -> None:
    runtime, executor, service, actuation = _self_preemption_harness()
    arm = ActuatorResource("robots.arm", "arm")
    gripper = ActuatorResource("robots.arm", "gripper")
    session = _self_preemption_session(service, "model", (arm, gripper))
    try:
        incumbent = session.submit(
            _self_preemption_chunk(
                session,
                "old-chunk",
                (
                    _self_preemption_track("arm", arm, 1.0),
                    _self_preemption_track("gripper", gripper, 0.5),
                ),
            )
        )
        incumbent.wait_admitted(timeout=1.0)
        runtime.single_step(timeout=1.0)

        challenger = session.submit(
            _self_preemption_chunk(
                session,
                "new-chunk",
                (_self_preemption_track("new-arm", arm, 9.0),),
            )
        )
        challenger.wait_admitted(timeout=1.0)
        waiter = executor.arbitration_snapshot.waiters
        assert len(waiter) == 1
        assert waiter[0].waiting_reason == "waiting_for_self_preemption_boundary"

        actuation.terminals.clear()
        runtime.single_step(timeout=1.0)
        result = incumbent.wait_result(timeout=1.0)
        assert result.status.value == "preempted"
        assert result.finished_tick == runtime.snapshot.tick
        assert not challenger.execution.done
        assert len(actuation.terminals) == 1
        assert tuple(actuation.terminals[0][0]) == (gripper,)
        assert all(arm not in resources for resources, _ in actuation.terminals)

        assert session.cancel("new-chunk", timeout=1.0).result(1.0)
        assert challenger.wait_result(timeout=1.0).status.value == "cancelled"
        session.close(timeout=1.0)
        assert executor.live_session_count == 0
        assert executor.queued_chunk_count == 0
        assert executor.active_chunk_count == 0
    finally:
        _close_self_preemption(runtime, executor, (session,))


def test_same_session_cannot_replace_chunk_that_denies_preemption() -> None:
    runtime, executor, service, _ = _self_preemption_harness()
    arm = ActuatorResource("robots.arm", "arm")
    session = _self_preemption_session(service, "model", (arm,))
    try:
        incumbent = session.submit(
            _self_preemption_chunk(
                session,
                "deny-old",
                (_self_preemption_track("arm", arm, 1.0),),
                preemption=PreemptionPolicy.DENY,
            )
        )
        incumbent.wait_admitted(timeout=1.0)
        runtime.single_step(timeout=1.0)
        challenger = session.submit(
            _self_preemption_chunk(
                session,
                "deny-new",
                (_self_preemption_track("new-arm", arm, 2.0),),
            )
        )
        challenger.wait_admitted(timeout=1.0)
        runtime.single_step(timeout=1.0)

        assert not incumbent.execution.done
        assert not challenger.execution.done
        waiter = executor.arbitration_snapshot.waiters
        assert len(waiter) == 1
        assert waiter[0].waiting_reason == "resource_preemption_denied"

        assert session.cancel("deny-old", timeout=1.0).result(1.0)
        assert incumbent.wait_result(timeout=1.0).status.value == "cancelled"
        runtime.single_step(timeout=1.0)
        assert session.cancel("deny-new", timeout=1.0).result(1.0)
        assert challenger.wait_result(timeout=1.0).status.value == "cancelled"
    finally:
        _close_self_preemption(runtime, executor, (session,))


def test_equal_precedence_different_session_does_not_preempt() -> None:
    runtime, executor, service, _ = _self_preemption_harness()
    arm = ActuatorResource("robots.arm", "arm")
    first = _self_preemption_session(service, "first", (arm,))
    second = _self_preemption_session(service, "second", (arm,))
    try:
        incumbent = first.submit(
            _self_preemption_chunk(
                first,
                "equal-old",
                (_self_preemption_track("arm", arm, 1.0),),
            )
        )
        incumbent.wait_admitted(timeout=1.0)
        runtime.single_step(timeout=1.0)
        challenger = second.submit(
            _self_preemption_chunk(
                second,
                "equal-new",
                (_self_preemption_track("new-arm", arm, 2.0),),
            )
        )
        challenger.wait_admitted(timeout=1.0)
        runtime.single_step(timeout=1.0)

        assert not incumbent.execution.done
        assert not challenger.execution.done
        waiter = executor.arbitration_snapshot.waiters
        assert len(waiter) == 1
        assert waiter[0].waiting_reason == "resource_owned_by_equal_precedence"
        assert first.cancel("equal-old", timeout=1.0).result(1.0)
        runtime.single_step(timeout=1.0)
        assert second.cancel("equal-new", timeout=1.0).result(1.0)
    finally:
        _close_self_preemption(runtime, executor, (first, second))


def test_self_preemption_does_not_bypass_an_equal_external_conflict() -> None:
    runtime, executor, service, _ = _self_preemption_harness()
    arm = ActuatorResource("robots.arm", "arm")
    gripper = ActuatorResource("robots.arm", "gripper")
    own = _self_preemption_session(service, "own", (arm, gripper))
    peer = _self_preemption_session(service, "peer", (gripper,))
    try:
        own_old = own.submit(
            _self_preemption_chunk(
                own,
                "own-old",
                (_self_preemption_track("arm", arm, 1.0),),
            )
        )
        peer_old = peer.submit(
            _self_preemption_chunk(
                peer,
                "peer-old",
                (_self_preemption_track("gripper", gripper, 0.5),),
            )
        )
        own_old.wait_admitted(timeout=1.0)
        peer_old.wait_admitted(timeout=1.0)
        runtime.single_step(timeout=1.0)

        challenger = own.submit(
            _self_preemption_chunk(
                own,
                "mixed-new",
                (
                    _self_preemption_track("new-arm", arm, 2.0),
                    _self_preemption_track("new-gripper", gripper, 0.8),
                ),
            )
        )
        challenger.wait_admitted(timeout=1.0)
        runtime.single_step(timeout=1.0)

        assert not own_old.execution.done
        assert not peer_old.execution.done
        assert not challenger.execution.done
        waiter = executor.arbitration_snapshot.waiters
        assert len(waiter) == 1
        assert waiter[0].waiting_reason == "resource_owned_by_equal_precedence"

        assert own.cancel("own-old", timeout=1.0).result(1.0)
        assert peer.cancel("peer-old", timeout=1.0).result(1.0)
        runtime.single_step(timeout=1.0)
        assert own.cancel("mixed-new", timeout=1.0).result(1.0)
    finally:
        _close_self_preemption(runtime, executor, (own, peer))


def test_self_preemption_can_atomically_replace_own_and_weaker_external_chunks() -> None:
    runtime, executor, service, actuation = _self_preemption_harness()
    arm = ActuatorResource("robots.arm", "arm")
    gripper = ActuatorResource("robots.arm", "gripper")
    own = _self_preemption_session(service, "own", (arm, gripper))
    weaker = _self_preemption_session(
        service,
        "weaker",
        (gripper,),
        precedence_tier=2,
    )
    try:
        own_old = own.submit(
            _self_preemption_chunk(
                own,
                "own-old-weaker-case",
                (_self_preemption_track("arm", arm, 1.0),),
            )
        )
        weaker_old = weaker.submit(
            _self_preemption_chunk(
                weaker,
                "weaker-old",
                (_self_preemption_track("gripper", gripper, 0.5),),
            )
        )
        own_old.wait_admitted(timeout=1.0)
        weaker_old.wait_admitted(timeout=1.0)
        runtime.single_step(timeout=1.0)

        challenger = own.submit(
            _self_preemption_chunk(
                own,
                "mixed-replacement",
                (
                    _self_preemption_track("new-arm", arm, 2.0),
                    _self_preemption_track("new-gripper", gripper, 0.8),
                ),
            )
        )
        challenger.wait_admitted(timeout=1.0)
        waiter = executor.arbitration_snapshot.waiters
        assert len(waiter) == 1
        assert waiter[0].waiting_reason == "waiting_for_preemption_boundary"

        actuation.terminals.clear()
        runtime.single_step(timeout=1.0)
        assert own_old.wait_result(timeout=1.0).status.value == "preempted"
        assert weaker_old.wait_result(timeout=1.0).status.value == "preempted"
        assert not challenger.execution.done
        assert actuation.terminals == []
        assert own.cancel("mixed-replacement", timeout=1.0).result(1.0)
    finally:
        _close_self_preemption(runtime, executor, (own, weaker))
