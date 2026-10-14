from __future__ import annotations

import asyncio
import inspect
import math
import threading
from collections.abc import Mapping
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import pytest

import fastsim.plan.immutable as immutable_module
from fastsim.assets import ResourceResolver
from fastsim.config import ComponentRegistry, ConfigCompiler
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
from fastsim.plugins import PLUGIN_API_VERSION, PluginServices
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


def configured_policy_plan(tmp_path: Path, *, use_preset: bool) -> ExecutionPlan:
    registry = ComponentRegistry()
    host_id = "plugin://example/configured-control"
    policy_id = "model-adapter://example/control-policy"
    preset_id = "model-preset://example/control-policy"

    def register(identity: str, kind: str, *, semantics: dict, defaults: dict | None = None) -> None:
        registry.register(
            {
                "schema": "fastsim-component/2" if kind == "plugin" else "fastsim-component/1",
                "id": identity,
                "version": "1.0.0",
                "kind": kind,
                "capabilities": ["plugin.control_producer"] if kind == "plugin" else [],
                "requires": [],
                "defaults": {} if defaults is None else defaults,
                "semantics": semantics,
                "config_schema": {},
                "variants": {"*": {}},
            },
            stable=True,
            source=str(tmp_path / f"{kind}.yaml"),
            provider="control-policy-test",
        )

    register(
        "robot://example/arm",
        "robot",
        semantics={
            "groups": {"arm": ["joint1"], "gripper": ["joint2"]},
            "joint_units": {"joint1": "rad", "joint2": "rad"},
            "joints": ["joint1", "joint2"],
            "links": ["base", "tool"],
        },
    )
    register(
        host_id,
        "plugin",
        defaults={"observations": {"channels": {"joints": "robot.joint_position"}, "mode": "explicit"}},
        semantics={
            "plugin": {
                "bindings": {
                    "allowed_entity_kinds": ["robot"],
                    "implicit": "scenario_aliases",
                    "mode": "dynamic",
                },
                "configuration": {"schema": "fastsim-plugin-configuration/1", "components": ["policy"]},
                "control": {"target_discovery": "bound_entities"},
                "observation_demand": {
                    "expansion": {"selector": "observations.mode", "values": {"explicit": "none"}},
                    "selectors": ["observations.channels.*"],
                },
                "role": "control_producer",
                "runtime": {
                    "api_version": PLUGIN_API_VERSION,
                    "distribution": "fastsim-configured-control",
                    "distribution_version": "1.0.0",
                    "entry_point": "configured.control",
                    "value": "fastsim_configured_control:create_factory",
                },
                "services": {"optional": ["observations"], "required": ["control", "control.targets"]},
            }
        },
    )
    register(
        policy_id,
        "config_component",
        semantics={
            "config_component": {
                "schema": "fastsim-config-component/1",
                "api_version": "fastsim-model-adapter/1",
                "capability_digest": f"sha256:{'1' * 64}",
                "runtime": {
                    "distribution": "fastsim-control-policy",
                    "distribution_version": "1.0.0",
                    "entry_point_group": "fastsim.config_components",
                    "entry_point_name": "control-policy",
                    "entry_point_value": "fastsim_control_policy:create_factory",
                },
            }
        },
    )
    register(
        preset_id,
        "config_preset",
        defaults={"policy": {"use": policy_id}},
        semantics={
            "config_preset": {
                "schema": "fastsim-config-preset/1",
                "host": {"identity": host_id, "version": "1.0.0"},
                "parameters": {},
            }
        },
    )
    compiler = ConfigCompiler(
        registry,
        ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache"),
    )
    return compiler.compile_mapping(
        {
            "schema": "fastsim/2",
            "name": "configured-control-policy",
            "backend": "isaaclab",
            "scenario": {"scene": {"robots": {"arm": {"use": "robot://example/arm"}}}},
            "control": {"default_robot": "arm", "precedence": ["model"]},
            "plugins": {
                "model": {
                    "use": host_id,
                    "bindings": {"robot": "arm"},
                    "access": {
                        "control": {"robot": ["arm"]},
                        "observe": ["robot.joint_position"],
                        "services": ["control", "control.targets", "observations"],
                    },
                    "session": {
                        "freshness": {"max_observation_age_sim_s": 0.4},
                        "lease": {"timeout_s": 4.0},
                        "heartbeat": {"timeout_s": 1.5},
                    },
                    "config": {"preset": preset_id} if use_preset else {"policy": {"use": policy_id}},
                }
            },
        }
    ).execution_plan


def policy_configuration_join() -> FrozenDict:
    metadata = FrozenDict(
        {
            "identity": "model-adapter://example/control-policy",
            "version": "1.0.0",
            "variant": "*",
            "manifest_sha256": "d" * 64,
        }
    )
    return FrozenDict(
        {
            "schema": "fastsim-plugin-configuration-lock/1",
            "preset": None,
            "components": FrozenDict({"policy": metadata}),
        }
    )


def inject_policy_configuration(plan: ExecutionPlan, configuration: object) -> ExecutionPlan:
    raw = dict(plan.plugins["model"])
    raw["configuration"] = configuration
    return replace(plan, plugins=FrozenDict({"model": FrozenDict(raw)}))


def configuration_policy_baseline() -> ExecutionPlan:
    return policy_plan(
        {
            "model": plugin_contract(
                identity="plugin://example/model",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
            )
        },
        ["model"],
    )


@pytest.mark.parametrize("use_preset", (False, True), ids=("direct-component", "preset"))
def test_policy_accepts_compiler_configuration_join_without_changing_authority(
    tmp_path: Path, use_preset: bool
) -> None:
    plan = configured_policy_plan(tmp_path, use_preset=use_preset)
    plugin = plan.plugins["model"]
    configuration = plugin["configuration"]
    assert type(configuration) is FrozenDict
    assert configuration["schema"] == "fastsim-plugin-configuration-lock/1"
    assert (configuration["preset"] is not None) is use_preset
    original_join = content_digest(configuration)
    raw = dict(plugin)
    del raw["configuration"]
    legacy = replace(plan, plugins=FrozenDict({"model": FrozenDict(raw)}))
    assert set(legacy.plugins["model"]) == {
        "access",
        "bindings",
        "component",
        "config",
        "requirements",
        "role",
        "session",
    }

    legacy_policy = ControlPolicyFactory(legacy).for_plugin("model")
    policy = ControlPolicyFactory(plan).for_plugin("model")

    assert policy == legacy_policy
    assert plugin["requirements"]["control_groups"]["robot"] == ("arm", "gripper")
    assert {str(resource) for resource in policy.allowed_resources} == {"robots.arm:arm"}
    assert policy.observation_channels == ("robot.joint_position",)
    assert policy.precedence_tier == policy.priority == 0
    assert policy.max_observation_age_sim_s == 0.4
    assert policy.lease_timeout_wall_s == 4.0
    assert policy.heartbeat_timeout_wall_s == 1.5
    assert not hasattr(policy, "configuration")
    assert content_digest(configuration) == original_join
    assert plan.plugins["model"]["configuration"] is configuration


@pytest.mark.parametrize("with_configuration", (False, True), ids=("legacy", "configuration"))
def test_policy_rejects_unknown_compiled_contract_sibling(with_configuration: bool) -> None:
    plan = configuration_policy_baseline()
    if with_configuration:
        plan = inject_policy_configuration(plan, policy_configuration_join())
    raw = dict(plan.plugins["model"])
    raw["unknown"] = "forbidden"
    malformed = replace(plan, plugins=FrozenDict({"model": FrozenDict(raw)}))

    with pytest.raises(ControlValidationError, match="unexpected: unknown"):
        ControlPolicyFactory(malformed).for_plugin("model")


@pytest.mark.parametrize("missing", ("access", "bindings", "component", "config", "requirements", "role", "session"))
def test_policy_configuration_join_does_not_replace_required_contract_field(missing: str) -> None:
    plan = inject_policy_configuration(configuration_policy_baseline(), policy_configuration_join())
    raw = dict(plan.plugins["model"])
    del raw[missing]
    malformed = replace(plan, plugins=FrozenDict({"model": FrozenDict(raw)}))

    with pytest.raises(ControlValidationError, match=rf"missing: .*{missing}"):
        ControlPolicyFactory(malformed).for_plugin("model")


def invalid_policy_configuration_shapes():
    join = dict(policy_configuration_join())
    metadata = join["components"]["policy"]
    cases = [
        pytest.param(None, id="none"),
        pytest.param((), id="tuple"),
        pytest.param(join, id="mutable-root"),
        pytest.param(FrozenDict({**join, "unknown": True}), id="unknown-root-field"),
        pytest.param(FrozenDict({**join, "schema": "fastsim-plugin-configuration-lock/2"}), id="unsupported-schema"),
        pytest.param(FrozenDict({**join, "schema": 1}), id="schema-type"),
        pytest.param(FrozenDict({**join, "components": FrozenDict()}), id="empty-components"),
        pytest.param(FrozenDict({**join, "components": ()}), id="components-type"),
        pytest.param(FrozenDict({**join, "components": {"policy": metadata}}), id="mutable-components"),
        pytest.param(FrozenDict({**join, "preset": ()}), id="preset-type"),
    ]
    for missing in ("schema", "preset", "components"):
        cases.append(
            pytest.param(
                FrozenDict({key: value for key, value in join.items() if key != missing}), id=f"missing-{missing}"
            )
        )
    for path in (
        "",
        ".policy",
        "policy.",
        "policy..nested",
        "policy.0",
        "policy/x",
        "preset",
        "preset.policy",
        "params.policy",
    ):
        cases.append(
            pytest.param(FrozenDict({**join, "components": FrozenDict({path: metadata})}), id=f"invalid-path-{path}")
        )
    cases.append(
        pytest.param(
            FrozenDict({**join, "components": FrozenDict({"policy": metadata, "policy.nested": metadata})}),
            id="overlapping-paths",
        )
    )
    for location in ("preset", "component"):
        invalid_metadata = [
            ("extra-field", FrozenDict({**metadata, "priority": 10})),
            ("mutable", dict(metadata)),
            ("wrong-type", ()),
            ("invalid-identity", FrozenDict({**metadata, "identity": "not-a-component"})),
            ("identity-type", FrozenDict({**metadata, "identity": 1})),
            ("invalid-version", FrozenDict({**metadata, "version": "latest"})),
            ("version-type", FrozenDict({**metadata, "version": 1})),
            ("empty-variant", FrozenDict({**metadata, "variant": ""})),
            ("variant-type", FrozenDict({**metadata, "variant": 1})),
            ("short-sha", FrozenDict({**metadata, "manifest_sha256": "d" * 63})),
            ("uppercase-sha", FrozenDict({**metadata, "manifest_sha256": "D" * 64})),
            ("nonhex-sha", FrozenDict({**metadata, "manifest_sha256": "g" * 64})),
            ("prefixed-sha", FrozenDict({**metadata, "manifest_sha256": f"sha256:{'d' * 64}"})),
            ("sha-type", FrozenDict({**metadata, "manifest_sha256": 1})),
        ]
        invalid_metadata.extend(
            (f"missing-{missing}", FrozenDict({key: value for key, value in metadata.items() if key != missing}))
            for missing in ("identity", "version", "variant", "manifest_sha256")
        )
        for name, candidate in invalid_metadata:
            invalid = (
                {**join, "preset": candidate}
                if location == "preset"
                else {**join, "components": FrozenDict({"policy": candidate})}
            )
            cases.append(pytest.param(FrozenDict(invalid), id=f"{location}-{name}"))
    return cases


@pytest.mark.parametrize("configuration", invalid_policy_configuration_shapes())
def test_policy_rejects_invalid_configuration_join_shape(configuration: object) -> None:
    malformed = inject_policy_configuration(configuration_policy_baseline(), configuration)

    with pytest.raises(ControlValidationError, match="configuration"):
        ControlPolicyFactory(malformed).for_plugin("model")


@pytest.mark.parametrize("malformation", ("subclass", "mutable-list", "mutable-dict", "split", "duplicate", "unsorted"))
@pytest.mark.parametrize("location", ("root", "components", "metadata", "preset"))
def test_policy_rejects_noncanonical_configuration_join(malformation: str, location: str) -> None:
    join = dict(policy_configuration_join())
    metadata = join["components"]["policy"]
    value = join if location == "root" else dict(join["components"] if location == "components" else metadata)
    if location == "components":
        value["other"] = metadata
    if malformation == "subclass":

        class ConfigurationFrozenDict(FrozenDict):
            pass

        candidate = ConfigurationFrozenDict(value)
    elif malformation in {"mutable-list", "mutable-dict"}:
        field = "schema" if location == "root" else "policy" if location == "components" else "identity"
        candidate = FrozenDict({**value, field: [] if malformation == "mutable-list" else {"mutable": True}})
    else:
        candidate = FrozenDict(value)
        if malformation == "split":
            if location == "root":
                alternate = {**value, "preset": metadata}
            elif location == "components":
                alternate = {**value, "policy": FrozenDict({**metadata, "version": "1.0.1"})}
            else:
                alternate = {**value, "version": "1.0.1"}
            object.__setattr__(candidate, "_mapping", MappingProxyType(alternate))
        else:
            items = object.__getattribute__(candidate, "_items")
            items = (items[0], *items) if malformation == "duplicate" else tuple(reversed(items))
            object.__setattr__(candidate, "_items", items)
    if location == "root":
        configuration = candidate
    elif location == "components":
        configuration = FrozenDict({**join, "components": candidate})
    elif location == "metadata":
        configuration = FrozenDict({**join, "components": FrozenDict({"policy": candidate})})
    else:
        configuration = FrozenDict({**join, "preset": candidate})
    malformed = inject_policy_configuration(configuration_policy_baseline(), configuration)

    with pytest.raises(ControlValidationError, match="configuration"):
        ControlPolicyFactory(malformed).for_plugin("model")


@pytest.mark.parametrize("backing_kind", ("dict-subclass", "custom-mapping", "collision-key"))
@pytest.mark.parametrize("location", ("root", "components", "metadata", "preset"))
def test_policy_configuration_join_rejects_hostile_proxy_without_callbacks(backing_kind: str, location: str) -> None:
    callbacks: list[str] = []
    join = dict(policy_configuration_join())
    metadata = join["components"]["policy"]
    values = join if location == "root" else dict(join["components"] if location == "components" else metadata)
    candidate = FrozenDict(values)

    class CallbackDict(dict):
        def __len__(self) -> int:
            callbacks.append("dict.__len__")
            return super().__len__()

        def __getitem__(self, key):
            callbacks.append("dict.__getitem__")
            return super().__getitem__(key)

    class CallbackMapping(Mapping):
        def __len__(self) -> int:
            callbacks.append("mapping.__len__")
            return len(values)

        def __iter__(self):
            callbacks.append("mapping.__iter__")
            return iter(values)

        def __getitem__(self, key):
            callbacks.append("mapping.__getitem__")
            return values[key]

    target_key = "schema" if location == "root" else "policy" if location == "components" else "identity"

    class CollisionKey:
        def __hash__(self) -> int:
            callbacks.append("key.__hash__")
            return hash(target_key)

        def __eq__(self, other: object) -> bool:
            callbacks.append("key.__eq__")
            return type(other) is str and other == target_key

    if backing_kind == "dict-subclass":
        backing = CallbackDict(values)
    elif backing_kind == "custom-mapping":
        backing = CallbackMapping()
    else:
        backing = {key: item for key, item in values.items() if key != target_key}
        backing[CollisionKey()] = values[target_key]
    object.__setattr__(candidate, "_mapping", MappingProxyType(backing))
    if location == "root":
        configuration = candidate
    elif location == "components":
        configuration = FrozenDict({**join, "components": candidate})
    elif location == "metadata":
        configuration = FrozenDict({**join, "components": FrozenDict({"policy": candidate})})
    else:
        configuration = FrozenDict({**join, "preset": candidate})
    malformed = inject_policy_configuration(configuration_policy_baseline(), configuration)
    callbacks.clear()

    try:
        with pytest.raises(ControlValidationError, match="configuration"):
            ControlPolicyFactory(malformed).for_plugin("model")
    finally:
        assert callbacks == []


@pytest.mark.parametrize(
    ("budget", "limit"),
    (
        ("MAX_PORTABLE_KEY_BYTES", 64),
        ("MAX_PORTABLE_STRING_BYTES", 64),
        ("MAX_PORTABLE_AGGREGATE_TEXT_BYTES", 300),
    ),
    ids=("component-path-key", "metadata-string", "aggregate-text-occurrences"),
)
def test_policy_configuration_join_obeys_portable_text_budgets(
    monkeypatch: pytest.MonkeyPatch, budget: str, limit: int
) -> None:
    join = dict(policy_configuration_join())
    metadata = join["components"]["policy"]
    if budget == "MAX_PORTABLE_KEY_BYTES":
        join["components"] = FrozenDict({"p" * 65: metadata})
    elif budget == "MAX_PORTABLE_STRING_BYTES":
        join["components"] = FrozenDict({"policy": FrozenDict({**metadata, "variant": "v" * 65})})
    else:
        metadata = FrozenDict({**metadata, "variant": "v" * 128})
        join["components"] = FrozenDict({"left": metadata, "right": metadata})
    configuration = FrozenDict(join)
    baseline = configuration_policy_baseline()
    plan = inject_policy_configuration(baseline, configuration)
    expected_policy = ControlPolicyFactory(baseline).for_plugin("model")
    assert ControlPolicyFactory(plan).for_plugin("model") == expected_policy
    original_items = object.__getattribute__(configuration, "_items")
    original_components = configuration["components"]
    monkeypatch.setattr(immutable_module, budget, limit)

    assert ControlPolicyFactory(baseline).for_plugin("model") == expected_policy
    with pytest.raises(ControlValidationError, match="configuration"):
        ControlPolicyFactory(plan).for_plugin("model")

    assert plan.plugins["model"]["configuration"] is configuration
    assert object.__getattribute__(configuration, "_items") is original_items
    assert configuration["components"] is original_components


def test_policy_configuration_join_does_not_grant_locked_control_capability() -> None:
    plan = inject_policy_configuration(configuration_policy_baseline(), policy_configuration_join())
    malformed = replace(plan, components=tuple(replace(component, capabilities=()) for component in plan.components))

    with pytest.raises(ControlValidationError, match=r"does not declare plugin\.control_producer"):
        ControlPolicyFactory(malformed).for_plugin("model")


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
