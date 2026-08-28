from __future__ import annotations

import asyncio
import inspect
import math
import threading
from concurrent.futures import Future

import pytest

from fastsim.control.contracts import (
    ActuatorResource,
    ChunkResult,
    ChunkStatus,
    ControlChunk,
    ControlFrame,
    ControlObservationRef,
    ControlProvenance,
    ControlTrack,
    ResourceGroupId,
    ResourceSet,
    SessionPolicy,
    TrackResult,
    WorldDependencyStamp,
)
from fastsim.control.errors import ControlSessionError, ControlTicketTimeoutError, ControlValidationError
from fastsim.control.service import (
    ChunkAdmission,
    ControlPolicyFactory,
    ControlService,
    ControlSessionState,
    ExecutorSessionHandle,
)
from fastsim.control.tickets import ChunkTicket, ControlOperationTicket, ControlRequest
from fastsim.plan import ExecutionPlan, FrozenDict, ResolvedComponent, ScenarioPlan, content_digest, freeze
from fastsim.plugins import PluginServices
from fastsim.runtime import EntityId


def operation_ticket(value):
    ticket = ControlOperationTicket()
    ticket._succeed(value)
    return ticket


class CompletionSink:
    def __init__(self) -> None:
        self.items: list[ChunkTicket] = []

    def publish(self, ticket: ChunkTicket) -> None:
        self.items.append(ticket)


class FakeExecutor:
    def __init__(self) -> None:
        self._run_id = "run-1"
        self._completion_sink = CompletionSink()
        self.open_future: Future | None = None
        self.submit_future: Future | None = None
        self.close_future: Future | None = None
        self.close_calls = 0
        self.reclaimed_handles: list[ExecutorSessionHandle] = []
        self.handle = ExecutorSessionHandle("session-1", "run-1", 1, "rules", object())

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def completion_sink(self) -> CompletionSink:
        return self._completion_sink

    def request_start(self):
        return ControlRequest.completed(None)

    def request_open_session(self, policy):
        if self.open_future is not None:
            return ControlRequest(self.open_future)
        return ControlRequest.completed(operation_ticket(self.handle))

    def reclaim_abandoned_session(self, handle):
        self.reclaimed_handles.append(handle)

    def request_submit(self, handle, chunk, ticket):
        if self.submit_future is not None:
            return ControlRequest(self.submit_future)
        admission = ChunkAdmission(chunk.chunk_id, handle.session_id, 1, 0, chunk.generation, 100)
        return ControlRequest.completed(operation_ticket(admission))

    def request_cancel(self, handle, chunk_id):
        return ControlRequest.completed(operation_ticket(True))

    def request_heartbeat(self, handle):
        return ControlRequest.completed(operation_ticket(None))

    def request_close_session(self, handle):
        self.close_calls += 1
        if self.close_future is not None:
            return ControlRequest(self.close_future)
        return ControlRequest.completed(operation_ticket(None))

    def request_context(self, handle):
        raise NotImplementedError

    def request_query(self, handle, chunk_id):
        raise NotImplementedError

    def request_close(self):
        return ControlRequest.completed(None)


def policy() -> SessionPolicy:
    return SessionPolicy(
        principal_id="plugin:rules",
        source_id="rules",
        allowed_resources=ResourceSet((ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm")),)),
        observation_channels=("robot.joint_position",),
        precedence_tier=0,
    )


def control_chunk(*, generation: int = 1) -> ControlChunk:
    return ControlChunk(
        run_id="run-1",
        chunk_id=f"chunk-{generation}",
        session_id="session-1",
        generation=generation,
        dependency=WorldDependencyStamp(generation, "scene-a", "collision-a"),
        observation=ControlObservationRef(
            "run-1",
            generation,
            0,
            0.0,
            generation,
            generation,
            "fastsim-observation/1",
        ),
        tracks=(
            ControlTrack(
                "arm",
                ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm")),
                "joint.passthrough@1",
                "joint.position@1",
                (ControlFrame(0.0, ("joint1",), (0.0,), ("rad",)),),
            ),
        ),
        provenance=ControlProvenance("tests", "v1", "trace-1"),
    )


def terminal_result(ticket: ChunkTicket) -> ChunkResult:
    return ChunkResult(
        chunk_id=ticket.chunk_id,
        session_id=ticket.session_id,
        status=ChunkStatus.SUCCEEDED,
        accepted_sequence=1,
        accepted_tick=0,
        started_tick=1,
        finished_tick=1,
        planned_frames=1,
        applied_batches=1,
        applied_frames=1,
        track_results=(TrackResult("arm", 1, 1, 1, 0),),
        final_observation=ControlObservationRef("run-1", 1, 1, 1 / 120, 2, 100, "fastsim-observation/1"),
    )


def test_bound_service_has_fixed_policy_surface_and_plugin_service_facade() -> None:
    executor = FakeExecutor()
    bound = ControlService(executor).bind_session_factory(policy())
    assert bound.service_id == "fastsim.control@1"
    assert tuple(inspect.signature(bound.open_session).parameters) == ()
    assert tuple(inspect.signature(bound.request_open_session).parameters) == ()
    catalog = PluginServices({"control": bound})
    assert catalog.require("control") is bound
    assert not hasattr(bound, "executor")
    assert not hasattr(bound, "policy")


def test_completion_boundary_is_an_additive_trusted_executor_capability() -> None:
    service = ControlService(FakeExecutor())

    with pytest.raises(ControlValidationError, match="completion boundary is unavailable"):
        service.request_completion_boundary()


def test_open_timeout_retains_request_and_later_recovers_same_session() -> None:
    executor = FakeExecutor()
    executor.open_future = Future()
    opening = ControlService(executor).bind_session_factory(policy()).request_open_session()
    with pytest.raises(ControlTicketTimeoutError):
        opening.result(0.0)
    executor.open_future.set_result(operation_ticket(executor.handle))
    first = opening.result(0.1)
    second = opening.result(0.1)
    assert first is second
    assert first.session_id == "session-1"


def test_public_timeouts_reject_platform_overflow_before_wait_or_side_effect() -> None:
    pending_ticket: ControlOperationTicket[None] = ControlOperationTicket()
    pending_request, _ = ControlRequest.pending()
    too_large = math.nextafter(threading.TIMEOUT_MAX, math.inf)

    for invalid in (2**2000, 1e300, too_large):
        with pytest.raises(ValueError, match="platform wait range"):
            pending_ticket.result(invalid)
        with pytest.raises(ValueError, match="platform wait range"):
            pending_request.result(invalid)

    completed = operation_ticket(None)
    assert completed.result(threading.TIMEOUT_MAX) is None

    class HostileFloat(float):
        def __float__(self) -> float:
            raise RuntimeError("subclass conversion must not run")

    assert completed.result(HostileFloat(0.0)) is None

    executor = FakeExecutor()
    executor.open_future = Future()
    opening = ControlService(executor).bind_session_factory(policy()).request_open_session()
    with pytest.raises(ValueError, match="platform wait range"):
        opening.result(1e300)
    assert not executor.open_future.cancelled()
    assert executor.close_calls == 0


def test_open_async_caller_cancellation_keeps_the_same_request_alive() -> None:
    executor = FakeExecutor()
    executor.open_future = Future()
    opening = ControlService(executor).bind_session_factory(policy()).request_open_session()

    async def cancel_then_resume() -> None:
        waiter = asyncio.create_task(opening.async_result())
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not executor.open_future.cancelled()
        executor.open_future.set_result(operation_ticket(executor.handle))
        recovered = await opening.async_result()
        assert recovered.session_id == "session-1"

    asyncio.run(cancel_then_resume())


def test_convenience_open_async_cancellation_reclaims_eventual_session() -> None:
    executor = FakeExecutor()
    executor.open_future = Future()
    bound = ControlService(executor).bind_session_factory(policy())

    async def cancel_then_release() -> None:
        waiter = asyncio.create_task(bound.open_session_async())
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not executor.open_future.cancelled()
        executor.open_future.set_result(operation_ticket(executor.handle))
        for _ in range(20):
            if executor.reclaimed_handles:
                break
            await asyncio.sleep(0)
        assert executor.reclaimed_handles == [executor.handle]

    asyncio.run(cancel_then_release())


def test_cancelled_convenience_open_reclamation_is_independent_of_caller_event_loop() -> None:
    executor = FakeExecutor()
    executor.open_future = Future()
    bound = ControlService(executor).bind_session_factory(policy())

    async def cancel_without_completing_open() -> None:
        waiter = asyncio.create_task(bound.open_session_async())
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter

    asyncio.run(cancel_without_completing_open())
    assert executor.reclaimed_handles == []
    executor.open_future.set_result(operation_ticket(executor.handle))
    assert executor.reclaimed_handles == [executor.handle]


def test_submit_returns_both_trackable_tickets_without_waiting_for_coordination() -> None:
    executor = FakeExecutor()
    session = ControlService(executor).bind_session_factory(policy()).open_session()
    signature = inspect.signature(session.submit)
    assert tuple(signature.parameters) == ("chunk", "planning_submission")
    assert signature.parameters["planning_submission"].kind is inspect.Parameter.KEYWORD_ONLY
    async_signature = inspect.signature(session.submit_async)
    assert tuple(async_signature.parameters) == ("chunk", "planning_submission")
    assert async_signature.parameters["planning_submission"].kind is inspect.Parameter.KEYWORD_ONLY
    executor.submit_future = Future()
    submission = session.submit(control_chunk())
    assert not submission.admission.done
    assert not submission.execution.done
    with pytest.raises(ControlTicketTimeoutError):
        submission.wait_admitted(0.0)

    admission = ChunkAdmission("chunk-1", "session-1", 7, 2, 1, 200)
    executor.submit_future.set_result(operation_ticket(admission))
    assert submission.wait_admitted(0.1) == admission
    assert not submission.execution.done


def test_chunk_admission_requires_strict_identity_and_server_receive_evidence() -> None:
    admission = ChunkAdmission("chunk-1", "session-1", 1, 0, 1, 100)
    assert admission.received_monotonic_ns == 100
    with pytest.raises(ControlValidationError, match="counters"):
        ChunkAdmission("chunk-1", "session-1", True, 0, 1, 100)
    with pytest.raises(ControlValidationError, match="invalid"):
        ChunkAdmission("chunk-1", "session-1", 1, 0, 1, 0)


def test_chunk_ticket_callbacks_are_dispatched_outside_terminal_writer_and_isolated() -> None:
    sink = CompletionSink()
    ticket = ChunkTicket(
        chunk_id="chunk-1",
        session_id="session-1",
        generation=1,
        planned_frames=1,
        completion_sink=sink,
    )
    called: list[int] = []
    callback_thread: list[int] = []

    def bad_callback(completed: ChunkTicket) -> None:
        called.append(1)
        callback_thread.append(threading.get_ident())
        raise RuntimeError("isolated")

    ticket.add_done_callback(bad_callback)
    assert ticket._finish(terminal_result(ticket))
    assert called == []
    assert sink.items == [ticket]
    dispatcher_thread: list[int] = []
    failures: list[BaseException] = []

    def dispatch() -> None:
        dispatcher_thread.append(threading.get_ident())
        failures.extend(ticket._dispatch_callbacks())

    thread = threading.Thread(target=dispatch)
    thread.start()
    thread.join()
    assert called == [1]
    assert callback_thread == dispatcher_thread
    assert callback_thread != [threading.get_ident()]
    assert len(failures) == 1 and isinstance(failures[0], RuntimeError)


def test_chunk_ticket_waits_for_applied_frame_threshold_without_polling() -> None:
    ticket = ChunkTicket(
        chunk_id="chunk-progress",
        session_id="session-1",
        generation=1,
        planned_frames=4,
    )
    ticket._mark_queued(accepted_sequence=1, accepted_tick=0)
    ticket._mark_scheduled(scheduled_tick=1)
    ticket._mark_running(started_tick=1)

    async def wait_then_apply() -> None:
        waiter = asyncio.create_task(ticket.wait_for_applied_frames_async(2, 0.5))
        for _ in range(100):
            if ticket._progress_waiters == 1:
                break
            await asyncio.sleep(0)
        assert ticket._progress_waiters == 1
        ticket._record_applied(tick=2, newly_applied_frames=2)
        progress = await waiter
        assert progress.status is ChunkStatus.RUNNING
        assert progress.applied_frames == 2
        assert progress.applied_batches == 1
        assert ticket._progress_waiters == 0

    asyncio.run(wait_then_apply())


def test_chunk_ticket_frame_wait_returns_terminal_progress_before_threshold() -> None:
    ticket = ChunkTicket(
        chunk_id="chunk-terminal-progress",
        session_id="session-1",
        generation=1,
        planned_frames=4,
    )
    ticket._mark_queued(accepted_sequence=1, accepted_tick=0)
    ticket._mark_scheduled(scheduled_tick=1)
    ticket._mark_running(started_tick=1)
    ticket._record_applied(tick=2, newly_applied_frames=1)
    result = ChunkResult(
        chunk_id=ticket.chunk_id,
        session_id=ticket.session_id,
        status=ChunkStatus.PREEMPTED,
        accepted_sequence=1,
        accepted_tick=0,
        started_tick=1,
        finished_tick=2,
        planned_frames=4,
        applied_batches=1,
        applied_frames=1,
        track_results=(TrackResult("arm", 4, 1, 1, 0),),
        final_observation=ControlObservationRef("run-1", 1, 2, 2 / 120, 2, 100, "fastsim-observation/1"),
    )
    assert ticket._finish(result)

    progress = ticket.wait_for_applied_frames(3, 0.0)
    assert progress.status is ChunkStatus.PREEMPTED
    assert progress.applied_frames == 1


def test_chunk_ticket_frame_wait_validates_threshold_and_keeps_timeout_retryable() -> None:
    ticket = ChunkTicket(
        chunk_id="chunk-progress-timeout",
        session_id="session-1",
        generation=1,
        planned_frames=4,
    )
    for invalid in (False, 0, -1, 5):
        with pytest.raises(ControlValidationError, match="minimum_applied_frames"):
            ticket.wait_for_applied_frames(invalid, 0.0)
    with pytest.raises(ControlTicketTimeoutError, match="did not reach 2 applied frames"):
        ticket.wait_for_applied_frames(2, 0.0)
    assert not ticket.done
    assert ticket._progress_waiters == 0


def test_session_close_timeout_is_retryable_and_success_is_idempotent() -> None:
    executor = FakeExecutor()
    session = ControlService(executor).bind_session_factory(policy()).open_session()
    executor.close_future = Future()
    with pytest.raises(ControlTicketTimeoutError):
        session.close(0.0)
    assert session.state is ControlSessionState.CLOSING
    executor.close_future.set_result(operation_ticket(None))
    session.close(0.1)
    assert session.state is ControlSessionState.CLOSED
    session.close(0.1)
    assert executor.close_calls == 1


def test_session_close_operation_ticket_timeout_retains_same_inflight_close() -> None:
    executor = FakeExecutor()
    session = ControlService(executor).bind_session_factory(policy()).open_session()
    pending_operation = ControlOperationTicket[None]()
    executor.close_future = Future()
    executor.close_future.set_result(pending_operation)
    with pytest.raises(ControlTicketTimeoutError):
        session.close(0.0)
    assert session.state is ControlSessionState.CLOSING
    with pytest.raises(ControlSessionError, match="closing"):
        session.submit(control_chunk())
    pending_operation._succeed(None)
    session.close(0.1)
    assert session.state is ControlSessionState.CLOSED
    assert executor.close_calls == 1


def test_session_close_async_cancellation_retains_inflight_close() -> None:
    executor = FakeExecutor()
    session = ControlService(executor).bind_session_factory(policy()).open_session()
    executor.close_future = Future()

    async def cancel_then_resume() -> None:
        waiter = asyncio.create_task(session.close_async())
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert session.state is ControlSessionState.CLOSING
        assert executor.close_calls == 1
        assert not executor.close_future.cancelled()
        executor.close_future.set_result(operation_ticket(None))
        await session.close_async(0.1)
        assert session.state is ControlSessionState.CLOSED
        assert executor.close_calls == 1

    asyncio.run(cancel_then_resume())


def test_control_operation_ticket_timeout_and_double_completion_do_not_mutate_result() -> None:
    ticket = ControlOperationTicket[int]()
    with pytest.raises(ControlTicketTimeoutError):
        ticket.result(0.0)
    assert not ticket.done
    assert ticket._succeed(7)
    assert not ticket._fail(RuntimeError("late"))
    assert ticket.result(0.0) == 7

    failed = ControlOperationTicket[int]()
    error = ControlSessionError("rejected")
    assert failed._fail(error)
    assert not failed._succeed(3)
    with pytest.raises(ControlSessionError, match="rejected"):
        failed.result(0.0)


def plugin_contract(
    *,
    identity: str,
    role: str = "control_producer",
    bindings: dict | None = None,
    control: dict | None = None,
    observe: list[str] | None = None,
    services: list[str] | None = None,
    session: dict | None = None,
    requirements: dict | None = None,
    access_extra: dict | None = None,
) -> dict:
    effective_control = {} if control is None else control
    effective_observe = [] if observe is None else observe
    effective_services = (
        (["control", "observations"] if role == "control_producer" else ["observations"])
        if services is None
        else services
    )
    access = {
        "control": effective_control,
        "observe": effective_observe,
        "services": effective_services,
    }
    if access_extra is not None:
        access.update(access_extra)
    return {
        "component": {
            "identity": identity,
            "manifest_sha256": "a" * 64,
            "variant": "*",
            "version": "1.0.0",
        },
        "role": role,
        "requirements": (
            {
                "control_groups": effective_control,
                "observation_channels": effective_observe,
                "services": effective_services,
            }
            if requirements is None
            else requirements
        ),
        "bindings": {} if bindings is None else bindings,
        "access": access,
        "session": {} if session is None else session,
        "config": {},
    }


def policy_plan(
    plugins: dict,
    precedence: list[str],
    *,
    control_capabilities: set[str] | None = None,
) -> ExecutionPlan:
    if control_capabilities is None:
        control_capabilities = {
            str(plugin["component"]["identity"])
            for plugin in plugins.values()
            if plugin.get("role") == "control_producer"
        }
    components = tuple(
        ResolvedComponent(
            requested=str(plugin["component"]["identity"]),
            identity=str(plugin["component"]["identity"]),
            version=str(plugin["component"]["version"]),
            kind="plugin",
            manifest_sha256=str(plugin["component"]["manifest_sha256"]),
            manifest_source="<policy-test>",
            variant=str(plugin["component"]["variant"]),
            capabilities=(
                ("plugin.control_producer",) if plugin["component"]["identity"] in control_capabilities else ()
            ),
            requires=(),
            semantics=FrozenDict(),
            defaults=FrozenDict(),
            config_schema=FrozenDict(),
            resources=(),
        )
        for _, plugin in sorted(plugins.items())
    )
    scenario = ScenarioPlan(
        schema="fastsim-scenario-plan/1",
        source=FrozenDict({"authoring_path": "scenario", "kind": "inline"}),
        scene=FrozenDict(),
        behavior=None,
        evaluation=None,
        digest=content_digest({"behavior": None, "evaluation": None, "scene": {}, "schema": "fastsim-scenario-plan/1"}),
    )
    return ExecutionPlan(
        schema="fastsim-execution-plan/2",
        name="policy",
        backend="oracle",
        runtime=freeze({}),
        scenario=scenario,
        entities=freeze({}),
        control=freeze({"default_robot": None, "precedence": precedence}),
        plugins=freeze(plugins),
        components=components,
        provenance=freeze({}),
        authoring_sha256="a" * 64,
        effective_sha256="b" * 64,
        digest="c" * 64,
    )


def test_plan_precedence_and_exact_role_scope_compile_to_server_session_policy() -> None:
    plan = policy_plan(
        {
            "teleop": plugin_contract(
                identity="plugin://example/teleop",
                bindings={
                    "driver": "robots.mobile",
                    "appliance": "articulations.microwave",
                },
                control={"driver": ["base", "arm"], "appliance": ["door"]},
                observe=["robot.joint_position"],
            ),
            "model": plugin_contract(
                identity="plugin://example/model",
                bindings={"appliance": "articulations.microwave"},
                control={"appliance": ["door"]},
                observe=["scene.articulation_state"],
            ),
        },
        ["teleop", "model"],
    )
    factory = ControlPolicyFactory(
        plan,
        max_observation_age_sim_s=0.25,
        lease_timeout_wall_s=2.0,
        heartbeat_timeout_wall_s=1.0,
    )
    teleop = factory.for_plugin("teleop")
    model = factory.for_plugin("model")
    assert teleop.precedence_tier == 0 < model.precedence_tier
    assert teleop.priority == model.priority == 0
    assert teleop.max_observation_age_sim_s == model.max_observation_age_sim_s == 0.25
    assert teleop.observation_channels == ("robot.joint_position",)
    assert {str(resource) for resource in teleop.allowed_resources} == {
        "articulations.microwave:door",
        "robots.mobile:arm",
        "robots.mobile:base",
    }
    assert {str(resource) for resource in model.allowed_resources} == {"articulations.microwave:door"}


def test_policy_uses_narrowed_access_not_manifest_requirements() -> None:
    plan = policy_plan(
        {
            "model": plugin_contract(
                identity="plugin://example/model",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
                observe=["robot.joint_position"],
                requirements={
                    "control_groups": {"robot": ["arm", "gripper"]},
                    "observation_channels": ["robot.joint_position", "scene.contacts"],
                    "services": ["control", "observations"],
                },
            )
        },
        ["model"],
    )

    policy = ControlPolicyFactory(plan).for_plugin("model")

    assert {str(resource) for resource in policy.allowed_resources} == {"robots.franka:arm"}
    assert policy.observation_channels == ("robot.joint_position",)


@pytest.mark.parametrize(
    ("control", "observe", "message"),
    (
        ({"robot": ["arm", "gripper"]}, ["robot.joint_position"], r"access\.control\.robot exceeds"),
        ({"robot": ["arm"]}, ["scene.contacts"], r"access\.observe exceeds"),
    ),
)
def test_policy_defensively_rejects_access_beyond_manifest_requirements(
    control: dict,
    observe: list[str],
    message: str,
) -> None:
    plan = policy_plan(
        {
            "model": plugin_contract(
                identity="plugin://example/model",
                bindings={"robot": "robots.franka"},
                control=control,
                observe=observe,
                requirements={
                    "control_groups": {"robot": ["arm"]},
                    "observation_channels": ["robot.joint_position"],
                    "services": ["control", "observations"],
                },
            )
        },
        ["model"],
    )

    with pytest.raises(ControlValidationError, match=message):
        ControlPolicyFactory(plan).for_plugin("model")


def test_policy_accepts_service_subset_without_projecting_services_into_session_policy() -> None:
    plan = policy_plan(
        {
            "model": plugin_contract(
                identity="plugin://example/model",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
                services=["control", "observations"],
                requirements={
                    "control_groups": {"robot": ["arm"]},
                    "observation_channels": [],
                    "services": ["artifact.read", "control", "observations"],
                },
            )
        },
        ["model"],
    )

    policy = ControlPolicyFactory(plan).for_plugin("model")

    assert {str(resource) for resource in policy.allowed_resources} == {"robots.franka:arm"}
    assert not hasattr(policy, "services")


def test_policy_rejects_service_access_beyond_manifest_requirements() -> None:
    plan = policy_plan(
        {
            "model": plugin_contract(
                identity="plugin://example/model",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
                services=["observations", "artifact.admin"],
                requirements={
                    "control_groups": {"robot": ["arm"]},
                    "observation_channels": [],
                    "services": ["observations"],
                },
            )
        },
        ["model"],
    )

    with pytest.raises(ControlValidationError, match=r"access\.services exceeds.*artifact\.admin"):
        ControlPolicyFactory(plan).for_plugin("model")


def test_policy_rejects_missing_requirement_services() -> None:
    plan = policy_plan(
        {
            "model": plugin_contract(
                identity="plugin://example/model",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
                requirements={
                    "control_groups": {"robot": ["arm"]},
                    "observation_channels": [],
                },
            )
        },
        ["model"],
    )

    with pytest.raises(ControlValidationError, match="requirement services"):
        ControlPolicyFactory(plan).for_plugin("model")


@pytest.mark.parametrize(
    "requirements_services",
    (
        "observations",
        ["observations", "observations"],
        [1],
        ["artifact admin"],
        ["1artifact"],
        ["artifact..admin"],
    ),
)
def test_policy_rejects_malformed_requirement_services(requirements_services: object) -> None:
    plan = policy_plan(
        {
            "model": plugin_contract(
                identity="plugin://example/model",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
                requirements={
                    "control_groups": {"robot": ["arm"]},
                    "observation_channels": [],
                    "services": requirements_services,
                },
            )
        },
        ["model"],
    )

    with pytest.raises(ControlValidationError, match="requirement services"):
        ControlPolicyFactory(plan).for_plugin("model")


def test_policy_maps_session_timeouts_and_deployment_overrides_take_precedence() -> None:
    plan = policy_plan(
        {
            "model": plugin_contract(
                identity="plugin://example/model",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
                session={
                    "freshness": {"max_observation_age_sim_s": 0.4},
                    "lease": {"timeout_s": 4.0},
                    "heartbeat": {"timeout_s": 1.5},
                },
            )
        },
        ["model"],
    )

    authored = ControlPolicyFactory(plan).for_plugin("model")
    overridden = ControlPolicyFactory(
        plan,
        max_observation_age_sim_s=0.2,
        lease_timeout_wall_s=2.0,
        heartbeat_timeout_wall_s=0.75,
    ).for_plugin("model")

    assert authored.max_observation_age_sim_s == 0.4
    assert authored.lease_timeout_wall_s == 4.0
    assert authored.heartbeat_timeout_wall_s == 1.5
    assert overridden.max_observation_age_sim_s == 0.2
    assert overridden.lease_timeout_wall_s == 2.0
    assert overridden.heartbeat_timeout_wall_s == 0.75


@pytest.mark.parametrize(
    "session",
    (
        {"freshness": {"max_observation_age_sim_s": False}},
        {"lease": {"timeout_s": 0.0}},
        {"heartbeat": {"timeout_s": "soon"}},
        {"freshness": "not-a-mapping"},
        {"freshness": None},
        {"lease": {"timeout_s": None}},
    ),
)
def test_policy_rejects_invalid_authored_session_timeout(session: dict) -> None:
    plan = policy_plan(
        {
            "model": plugin_contract(
                identity="plugin://example/model",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
                session=session,
            )
        },
        ["model"],
    )

    with pytest.raises(ControlValidationError, match=r"session\.(freshness|lease|heartbeat)"):
        ControlPolicyFactory(plan).for_plugin("model")


@pytest.mark.parametrize(
    ("keyword", "value"),
    (
        ("max_observation_age_sim_s", True),
        ("lease_timeout_wall_s", 0.0),
        ("heartbeat_timeout_wall_s", float("inf")),
        ("lease_timeout_wall_s", 10**400),
    ),
)
def test_policy_factory_rejects_invalid_deployment_timeout_override(keyword: str, value: object) -> None:
    plan = policy_plan({}, [])
    with pytest.raises(ControlValidationError, match="finite and positive"):
        ControlPolicyFactory(plan, **{keyword: value})


def test_policy_rejects_unresolved_control_role() -> None:
    plan = policy_plan(
        {
            "model": plugin_contract(
                identity="plugin://example/model",
                bindings={"robot": "robots.franka"},
                control={"tool": ["gripper"]},
            )
        },
        ["model"],
    )

    with pytest.raises(ControlValidationError, match="unresolved control role 'tool'"):
        ControlPolicyFactory(plan).for_plugin("model")


@pytest.mark.parametrize("malformation", ("missing-services", "missing-observe", "control-not-mapping"))
def test_policy_rejects_malformed_effective_access(malformation: str) -> None:
    plugin = plugin_contract(
        identity="plugin://example/model",
        bindings={"robot": "robots.franka"},
        control={"robot": ["arm"]},
    )
    if malformation == "missing-services":
        del plugin["access"]["services"]
    elif malformation == "missing-observe":
        del plugin["access"]["observe"]
    else:
        plugin["access"]["control"] = ["arm"]
    plan = policy_plan({"model": plugin}, ["model"])

    with pytest.raises(ControlValidationError, match=r"access(\.(observe|control)| must contain exactly)"):
        ControlPolicyFactory(plan).for_plugin("model")


def test_policy_rejects_priority_from_plugin_session() -> None:
    plan = policy_plan(
        {
            "teleop": plugin_contract(
                identity="plugin://example/teleop",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
                session={"priority": 10},
            )
        },
        ["teleop"],
    )

    with pytest.raises(ControlValidationError, match="unsupported fields: priority"):
        ControlPolicyFactory(plan).for_plugin("teleop")


def test_policy_factory_has_no_plugin_priority_entry_point() -> None:
    assert "priority" not in inspect.signature(ControlPolicyFactory).parameters


@pytest.mark.parametrize("field", ("entity", "entities", "robot", "robots", "priority", "unknown"))
def test_policy_rejects_obsolete_or_unknown_access_field(field: str) -> None:
    plan = policy_plan(
        {
            "teleop": plugin_contract(
                identity="plugin://example/teleop",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
                access_extra={field: "forbidden"},
            )
        },
        ["teleop"],
    )

    with pytest.raises(ControlValidationError, match=r"(obsolete access fields|unexpected:)"):
        ControlPolicyFactory(plan).for_plugin("teleop")


@pytest.mark.parametrize(
    "services",
    ("control", [1], ["control", "control"], ["artifact admin"], ["1artifact"], ["artifact..admin"]),
)
def test_policy_validates_access_services_even_though_session_policy_does_not_consume_them(services: object) -> None:
    plugin = plugin_contract(
        identity="plugin://example/model",
        bindings={"robot": "robots.franka"},
        control={"robot": ["arm"]},
    )
    plugin["access"]["services"] = services
    plan = policy_plan({"model": plugin}, ["model"])

    with pytest.raises(ControlValidationError, match=r"access\.services"):
        ControlPolicyFactory(plan).for_plugin("model")


@pytest.mark.parametrize(
    "field",
    ("entity", "entities", "robot", "robots", "priority", "precedence", "precedence_tier", "idle", "unknown"),
)
def test_policy_rejects_every_unknown_session_field(field: str) -> None:
    plan = policy_plan(
        {
            "teleop": plugin_contract(
                identity="plugin://example/teleop",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
                session={field: "forbidden"},
            )
        },
        ["teleop"],
    )

    with pytest.raises(ControlValidationError, match=rf"unsupported fields: {field}"):
        ControlPolicyFactory(plan).for_plugin("teleop")


@pytest.mark.parametrize(
    ("section", "value"),
    (
        ("freshness", {}),
        ("freshness", {"max_observation_age_sim_s": 0.2, "entity": "robot"}),
        ("lease", {"timeout_s": 2.0, "mode": "exclusive"}),
        ("heartbeat", {"timeout_s": 1.0, "priority": 10}),
        ("heartbeat", {"unknown": 1.0}),
    ),
)
def test_policy_rejects_unknown_or_missing_nested_session_field(section: str, value: dict) -> None:
    plan = policy_plan(
        {
            "model": plugin_contract(
                identity="plugin://example/model",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
                session={section: value},
            )
        },
        ["model"],
    )

    with pytest.raises(ControlValidationError, match=rf"session\.{section} must contain exactly"):
        ControlPolicyFactory(plan).for_plugin("model")


def test_policy_rejects_non_control_plugin() -> None:
    plan = policy_plan(
        {"record": plugin_contract(identity="plugin://fastsim/record", role="data_consumer")},
        [],
    )

    with pytest.raises(ControlValidationError, match=r"does not declare plugin\.control_producer"):
        ControlPolicyFactory(plan).for_plugin("record")


def test_policy_accepts_control_capable_interface_without_changing_primary_role() -> None:
    identity = "plugin://example/mcp"
    plan = policy_plan(
        {
            "mcp": plugin_contract(
                identity=identity,
                role="interface",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
                services=["control", "observations"],
            )
        },
        ["mcp"],
        control_capabilities={identity},
    )

    policy = ControlPolicyFactory(plan).for_plugin("mcp")

    assert policy.principal_id == "plugin:mcp"
    assert policy.source_id == "mcp"
    assert {str(resource) for resource in policy.allowed_resources} == {"robots.franka:arm"}


def test_policy_rejects_interface_control_scope_without_locked_capability() -> None:
    plan = policy_plan(
        {
            "mcp": plugin_contract(
                identity="plugin://example/mcp",
                role="interface",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
                services=["control"],
            )
        },
        ["mcp"],
    )

    with pytest.raises(ControlValidationError, match=r"does not declare plugin\.control_producer"):
        ControlPolicyFactory(plan).for_plugin("mcp")
