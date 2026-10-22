from __future__ import annotations

import asyncio
import hashlib
import inspect
import time
from concurrent.futures import Future
from dataclasses import FrozenInstanceError, replace
from types import MappingProxyType

import numpy as np
import pytest

import fastsim.application.services as service_implementation
from fastsim.api import (
    SCENARIO_READ_SERVICE_ID,
    SCENE_COMMAND_SERVICE_KEY,
    CheckpointHandle,
    CheckpointRestoreResult,
    CheckpointService,
    ControlAuditService,
    ControlAxisDescriptor,
    ControlCommandSpaceDescriptor,
    ControlControllerExecutionDescriptor,
    EventPublishService,
    PublishedPluginEvent,
    RunInfoService,
    RunOutputPolicy,
    ScenarioReadError,
    ScenarioReadErrorCode,
    ScenarioReadService,
    ScenarioSection,
    SceneCommandResult,
    SceneCommandService,
    SceneCommandStatus,
    ScopedArtifactReadService,
    ScopedControlService,
    ScopedControlSession,
    ScopedObservationChannelSubscription,
    ScopedObservationService,
    ScopedObservationSubscription,
    VisualizationClearResult,
    VisualizationPublishResult,
    VisualizationService,
    points,
)
from fastsim.api.services import ScopedControlTargetService
from fastsim.application.output import RunOutputManager
from fastsim.application.services import ServiceBroker
from fastsim.control import (
    ActuatorResource,
    AppliedControlFrame,
    AppliedTrackCommand,
    ChunkAdmission,
    ControlAuditEnvelope,
    ControlAuditGap,
    ControlAuditHub,
    ControlAuditKind,
    ControlAuditOverloadPolicy,
    ControlChunk,
    ControlEvent,
    ControlEventKind,
    ControlFrame,
    ControlObservationRef,
    ControlOperationTicket,
    ControlProvenance,
    ControlService,
    ControlSubmission,
    ControlTrack,
    ResourceCapability,
    ResourceGroupId,
    WorldDependencyStamp,
    applied_frame_to_dict,
    default_passthrough_registry,
    describe_control_target,
)
from fastsim.control.service import ExecutorSessionHandle
from fastsim.control.tickets import ChunkTicket, ControlRequest
from fastsim.plan import ExecutionPlan, FrozenDict, ResolvedComponent, ScenarioPlan, content_digest, freeze, thaw
from fastsim.plugins import (
    PluginBinding,
    PluginContractError,
    PluginServiceAccessError,
    PluginServiceRevokedError,
    PluginServiceUnavailableError,
)
from fastsim.runtime import (
    BackendTick,
    EntityId,
    FluidAuditHub,
    FluidAuditService,
    FluidReplayService,
    ObservationChannelEnvelope,
    ObservationChannelGenerationBarrier,
    ObservationDescriptor,
    ObservationGenerationBarrier,
    ObservationKey,
    ObservationSnapshot,
    RuntimeKernel,
    RuntimeService,
    SubscriptionOverflowPolicy,
)


class _Backend:
    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        return BackendTick(0, 0.0)

    def reset(self, *, seed: int) -> BackendTick:
        return BackendTick(0, 0.0)

    def step(self) -> BackendTick:
        return BackendTick(1, 0.01)

    def read_observation(self, entity_id: str, provider_key: str) -> object:
        return np.asarray([0.0], dtype=np.float64)

    def close(self) -> None:
        return None


class _CompletionSink:
    def __init__(self) -> None:
        self.items: list[ChunkTicket] = []

    def publish(self, ticket: ChunkTicket) -> None:
        self.items.append(ticket)


def _operation_ticket(value):
    ticket = ControlOperationTicket()
    ticket._succeed(value)
    return ticket


class _Executor:
    def __init__(self, *, run_id: str = "run-1") -> None:
        self._run_id = run_id
        self._completion_sink = _CompletionSink()
        self.open_future: Future | None = None
        self.close_future: Future | None = None
        self.close_calls = 0
        self.open_policies = []
        self.reclaimed_handles: list[ExecutorSessionHandle] = []
        self.handle = ExecutorSessionHandle("session-1", run_id, 1, "driver", object())
        self.controllers = default_passthrough_registry()

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def completion_sink(self) -> _CompletionSink:
        return self._completion_sink

    @property
    def resources(self):
        return (ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm")),)

    def request_start(self):
        return ControlRequest.completed(None)

    def describe_control_target(self, resource):
        return describe_control_target(
            ResourceCapability(
                resource=resource,
                command_spaces=frozenset({"joint.position@1"}),
                controllers=frozenset({"joint.passthrough@1"}),
                max_command_rate_hz=100.0,
                axis_units={"joint.position@1": {"joint1": frozenset({"rad"})}},
                ordered_axes={"joint.position@1": ("joint1",)},
            ),
            self.controllers,
        )

    def request_open_session(self, policy):
        self.open_policies.append(policy)
        if self.open_future is not None:
            return ControlRequest(self.open_future)
        handle = self.handle
        if policy.source_id != handle.source_id:
            handle = ExecutorSessionHandle(
                f"session-{len(self.open_policies) + 1}",
                self._run_id,
                len(self.open_policies) + 1,
                policy.source_id,
                object(),
            )
        return ControlRequest.completed(_operation_ticket(handle))

    def reclaim_abandoned_session(self, handle):
        self.reclaimed_handles.append(handle)

    def request_submit(self, handle, chunk, ticket):
        del ticket
        admission = ChunkAdmission(chunk.chunk_id, handle.session_id, 1, 0, chunk.generation, 100)
        return ControlRequest.completed(_operation_ticket(admission))

    def request_cancel(self, handle, chunk_id):
        del handle, chunk_id
        return ControlRequest.completed(_operation_ticket(True))

    def request_heartbeat(self, handle):
        del handle
        return ControlRequest.completed(_operation_ticket(None))

    def request_close_session(self, handle):
        del handle
        self.close_calls += 1
        if self.close_future is not None:
            return ControlRequest(self.close_future)
        return ControlRequest.completed(_operation_ticket(None))

    def request_context(self, handle):
        del handle
        raise NotImplementedError

    def request_query(self, handle, chunk_id):
        del handle, chunk_id
        raise NotImplementedError

    def request_close(self):
        return ControlRequest.completed(None)


class _Provider:
    def __init__(self, key: str, value: float) -> None:
        self._descriptor = ObservationDescriptor(
            key=ObservationKey(key),
            entity_id=EntityId("robot"),
            schema="fastsim.test@1",
            shape=(1,),
            dtype="float64",
            frame="world",
        )
        self._value = value

    @property
    def descriptor(self) -> ObservationDescriptor:
        return self._descriptor

    def sample(self, context) -> object:
        del context
        return np.asarray([self._value], dtype=np.float64)


def _plugin(
    identity: str,
    *,
    role: str = "extension",
    bindings: dict | None = None,
    control: dict | None = None,
    observe: list[str] | None = None,
    services: list[str] | None = None,
    artifacts: dict | None = None,
    config: dict | None = None,
    scenario_inputs: dict[str, str] | None = None,
) -> dict:
    selected_control = {} if control is None else control
    selected_observe = [] if observe is None else observe
    selected_services = [] if services is None else services
    selected_config = {} if config is None else config
    if artifacts and config is None:
        selected_config = {
            "artifacts": {
                artifact_id: {"uri": record["requested_uri"]} for artifact_id, record in sorted(artifacts.items())
            }
        }
    requirements = {
        "artifacts": {} if artifacts is None else artifacts,
        "control_groups": selected_control,
        "observation_channels": selected_observe,
        "services": selected_services,
    }
    if scenario_inputs is not None:
        requirements["scenario_inputs"] = scenario_inputs
    return {
        "component": {
            "identity": identity,
            "manifest_sha256": "a" * 64,
            "variant": "*",
            "version": "1.0.0",
        },
        "role": role,
        "requirements": requirements,
        "bindings": {} if bindings is None else bindings,
        "access": {
            "control": selected_control,
            "observe": selected_observe,
            "services": selected_services,
        },
        "session": {},
        "config": selected_config,
    }


def _plan(plugins: dict[str, dict], *, precedence: list[str] | None = None) -> ExecutionPlan:
    control_capable = {
        str(plugin["component"]["identity"]) for plugin in plugins.values() if plugin["access"]["control"]
    }
    components = tuple(
        ResolvedComponent(
            requested=str(plugin["component"]["identity"]),
            identity=str(plugin["component"]["identity"]),
            version=str(plugin["component"]["version"]),
            kind="plugin",
            manifest_sha256=str(plugin["component"]["manifest_sha256"]),
            manifest_source="<service-broker-test>",
            variant=str(plugin["component"]["variant"]),
            capabilities=(("plugin.control_producer",) if plugin["component"]["identity"] in control_capable else ()),
            requires=(),
            semantics=freeze(
                {
                    "plugin": {
                        "artifacts": {
                            artifact_id: {
                                "format": record["format"],
                                "required": True,
                                "uri": f"artifacts.{artifact_id}.uri",
                            }
                            for artifact_id, record in sorted(plugin["requirements"]["artifacts"].items())
                        },
                        **(
                            {"scenario_inputs": plugin["requirements"]["scenario_inputs"]}
                            if "scenario_inputs" in plugin["requirements"]
                            else {}
                        ),
                    }
                }
            ),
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
        name="broker-test",
        backend="oracle",
        runtime=freeze({"physics_hz": 100.0, "seed": 7}),
        scenario=scenario,
        entities=freeze({}),
        control=freeze({"default_robot": None, "precedence": [] if precedence is None else precedence}),
        plugins=freeze(plugins),
        components=components,
        provenance=freeze({}),
        authoring_sha256="b" * 64,
        effective_sha256="c" * 64,
        digest="d" * 64,
    )


def _roots(plan: ExecutionPlan) -> tuple[RuntimeKernel, RuntimeService, ControlService, _Executor]:
    kernel = RuntimeKernel(plan, _Backend(), run_id="run-1")
    runtime = RuntimeService(kernel)
    executor = _Executor()
    control = ControlService(executor)
    return kernel, runtime, control, executor


def _broker(plan: ExecutionPlan, **options) -> tuple[ServiceBroker, RuntimeKernel, _Executor]:
    kernel, runtime, control, executor = _roots(plan)
    return ServiceBroker(plan, runtime, control, **options), kernel, executor


def _chunk() -> ControlChunk:
    return ControlChunk(
        run_id="run-1",
        chunk_id="chunk-1",
        session_id="session-1",
        generation=1,
        dependency=WorldDependencyStamp(1, "scene-a", "collision-a"),
        observation=ControlObservationRef("run-1", 1, 0, 0.0, 1, 1, "fastsim-observation/1"),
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


def test_grant_matrix_uses_final_scope_and_explicit_services() -> None:
    plan = _plan(
        {
            "driver": _plugin(
                "plugin://example/driver",
                role="interface",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
                observe=["robot.joint_position"],
                services=["control", "control.targets", "observations", "run.info", "event.publish"],
            ),
            "reader": _plugin(
                "plugin://example/reader",
                observe=["robot.joint_position"],
                services=["run.info"],
            ),
            "publisher": _plugin("plugin://example/publisher", services=["event.publish"]),
            "empty": _plugin("plugin://example/empty"),
        },
        precedence=["driver"],
    )
    broker, _, _ = _broker(plan)

    driver = broker.grant(PluginBinding.from_plan(plan, "driver"))
    reader = broker.grant(PluginBinding.from_plan(plan, "reader"))
    publisher = broker.grant(PluginBinding.from_plan(plan, "publisher"))
    empty = broker.grant(PluginBinding.from_plan(plan, "empty"))

    assert tuple(driver) == (
        "control",
        "control.targets",
        "observations",
        "run.info",
        "event.publish",
    )
    assert tuple(reader) == ("observations", "run.info")
    assert tuple(publisher) == ("event.publish",)
    assert tuple(empty) == ()
    assert isinstance(driver.require("control"), ScopedControlService)
    assert isinstance(driver.require("control.targets"), ScopedControlTargetService)
    assert isinstance(driver.require("observations"), ScopedObservationService)
    assert isinstance(driver.require("run.info"), RunInfoService)
    assert isinstance(driver.require("event.publish"), EventPublishService)


def test_direct_application_policy_tolerates_the_observe_submit_tick_race(monkeypatch) -> None:
    monkeypatch.setattr(
        service_implementation,
        "application_planning_service_grants",
        lambda provider, token, **identity: {
            "scene.query": object(),
            "frame.query": object(),
            "scene.geometry": object(),
        },
    )
    broker, _, executor = _broker(_plan({}))
    grant = broker.grant_application()
    assert grant.control is not None

    async def exercise() -> None:
        session = await grant.control.open_session()
        await session.close()

    asyncio.run(exercise())
    policy = executor.open_policies[-1]
    assert policy.source_id == "application"
    assert policy.max_observation_age_sim_s == pytest.approx(0.25)
    # Direct Application operations are already bounded and cancelled by the
    # public API.  Their physical trajectory duration is measured in
    # simulation time and must not be truncated by a fixed wall-clock lease
    # when a rendered backend runs below realtime.
    assert policy.lease_timeout_wall_s is None
    assert policy.heartbeat_timeout_wall_s == pytest.approx(1.0)


def test_plugin_scene_command_grant_exposes_attach_and_detach() -> None:
    plugin = _plugin("plugin://example/mission", services=[SCENE_COMMAND_SERVICE_KEY])
    plan = _plan({"mission": plugin})

    def execute(command, deadline):
        del deadline
        return SceneCommandResult(
            command.command_id,
            command.entity_id,
            command.kind,
            SceneCommandStatus.APPLIED,
            "run-1",
            1,
            1,
            0,
            0.0,
            attachment_id=command.attachment_id,
        )

    broker, _kernel, _executor = _broker(plan, scene_command=SceneCommandService(execute))
    services = broker.grant(PluginBinding.from_plan(plan, "mission"))
    assert tuple(services) == (SCENE_COMMAND_SERVICE_KEY,)
    scene = services.require(SCENE_COMMAND_SERVICE_KEY)
    attached = scene.attach(
        "objects.cup",
        parent_entity_id="robots.franka",
        parent_link_name="panda_hand",
        attachment_id="held-cup",
    )
    detached = scene.detach("objects.cup", "held-cup")
    assert attached.attachment_id == detached.attachment_id == "held-cup"


def test_plugin_visualization_grant_is_explicit_and_revocable() -> None:
    plugin = _plugin("plugin://example/visualizer", role="interface", services=["visualization"])
    plan = _plan({"visualizer": plugin})

    def publish(primitives, event_id, expected_generation, deadline):
        del event_id, expected_generation, deadline
        return VisualizationPublishResult("run-1", 1, 0, 0.0, len(primitives), 0, len(primitives))

    def clear(layer, group, primitive_id, expected_generation, deadline):
        del layer, group, primitive_id, expected_generation, deadline
        return VisualizationClearResult("run-1", 1, 0, 0.0, 1)

    broker, _kernel, _executor = _broker(plan, visualization=VisualizationService(publish, clear))
    services = broker.grant(PluginBinding.from_plan(plan, "visualizer"))
    visualization = services.require("visualization")
    result = visualization.publish((points("origin", ((0.0, 0.0, 0.0),)),))
    assert result.accepted_count == 1
    asyncio.run(broker.revoke("visualizer"))
    with pytest.raises(PluginServiceRevokedError):
        visualization.clear()


def test_plugin_checkpoint_grant_has_the_simple_async_api_and_is_revocable(tmp_path) -> None:
    plugin = _plugin("plugin://example/mission", services=["checkpoint"])
    plan = _plan({"mission": plugin})
    handle = CheckpointHandle(
        checkpoint_id="before-pick",
        run_id="run-1",
        plan_digest="d" * 64,
        provider_id="provider",
        world_id="world",
        source_generation=1,
        source_tick=4,
        source_sim_time_s=0.04,
        capture_record_sequence=8,
    )
    calls: list[object] = []

    async def create() -> CheckpointHandle:
        calls.append("create")
        return handle

    async def restore(received: CheckpointHandle) -> CheckpointRestoreResult:
        calls.append(("restore", received))
        return CheckpointRestoreResult(received.checkpoint_id, 1, 9, 0.09, 10)

    async def save(received: CheckpointHandle, path):
        calls.append(("save", received, path))
        return path.resolve()

    async def load(path):
        calls.append(("load", path))
        return handle

    broker, _kernel, _executor = _broker(
        plan,
        checkpoint=CheckpointService(create, restore, save, load),
    )
    services = broker.grant(PluginBinding.from_plan(plan, "mission"))
    checkpoint = services.require("checkpoint")
    path = tmp_path / "before-pick.fsc"
    assert asyncio.run(checkpoint.create()) == handle
    assert asyncio.run(checkpoint.restore(handle)).checkpoint_id == "before-pick"
    assert asyncio.run(checkpoint.save(handle, path)) == path.resolve()
    assert asyncio.run(checkpoint.load(path)) == handle
    assert [call if isinstance(call, str) else call[0] for call in calls] == ["create", "restore", "save", "load"]
    asyncio.run(broker.revoke("mission"))
    with pytest.raises(PluginServiceRevokedError):
        asyncio.run(checkpoint.create())


def test_application_applied_frame_grant_is_lazy_filtered_bounded_and_revoked(monkeypatch) -> None:
    class RevocablePlanningRead:
        async def _revoke(self, deadline: float) -> None:
            del deadline

    monkeypatch.setattr(
        service_implementation,
        "application_planning_service_grants",
        lambda provider, token, **identity: {
            "scene.query": RevocablePlanningRead(),
            "frame.query": RevocablePlanningRead(),
            "scene.geometry": RevocablePlanningRead(),
        },
    )

    class AuditProbeExecutor(_Executor):
        def __init__(self) -> None:
            super().__init__()
            self.hub = ControlAuditHub()
            self.audit_accesses = 0

        @property
        def audit_hub(self) -> ControlAuditHub:
            self.audit_accesses += 1
            return self.hub

    plan = _plan({})
    kernel = RuntimeKernel(plan, _Backend(), run_id="run-1")
    executor = AuditProbeExecutor()
    runtime = RuntimeService(kernel)
    broker = ServiceBroker(plan, runtime, ControlService(executor))
    grant = broker.grant_application()

    assert grant.applied_frames is not None
    assert executor.audit_accesses == 0
    subscription = grant.applied_frames.subscribe(1, 4096, ControlAuditOverloadPolicy.DROP_OLDEST)
    assert executor.audit_accesses == 1
    assert executor.hub.subscriber_count == 1

    event = ControlEvent(
        sequence=1,
        kind=ControlEventKind.SESSION_HEARTBEAT,
        generation=1,
        sim_tick=1,
        sim_time_s=0.01,
        received_monotonic_ns=1,
        session_id="session-audit",
    )
    assert executor.hub.publish_event(event) is None
    assert subscription.queued_items == 0

    frame = AppliedControlFrame(
        chunk_id="chunk-audit",
        session_id="session-audit",
        generation=1,
        apply_tick=2,
        apply_sim_time_s=0.02,
        elapsed_s=0.01,
        commands=(
            AppliedTrackCommand(
                track_id="arm",
                resource=ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm")),
                controller="joint.passthrough@1",
                command_space="joint.position@1",
                axes=("joint1",),
                values=(0.25,),
                units=("rad",),
                frame=None,
            ),
        ),
    )
    executor.hub.publish_applied_frame(frame)
    envelope = subscription.get(0)
    assert isinstance(envelope, ControlAuditEnvelope)
    assert envelope.kind is ControlAuditKind.APPLIED_FRAME
    assert applied_frame_to_dict(envelope.payload)["commands"][0]["values"] == [0.25]

    async def revoke() -> None:
        await broker.revoke_application("application test cleanup")
        assert subscription.closed
        assert executor.hub.subscriber_count == 0
        await broker.close()

    asyncio.run(revoke())
    runtime.close()


def test_application_revocation_synchronously_fences_live_session_writers_before_cleanup_completes() -> None:
    async def scenario() -> None:
        broker, kernel, executor = _broker(_plan({}), application_enabled=True)
        kernel.prepare(1.0)
        grant = broker.grant_application()
        assert grant.control is not None
        session = await grant.control.open_session()
        executor.close_future = Future()

        revoke = asyncio.create_task(
            broker.revoke_application(
                "terminal semantic cut",
                deadline=time.monotonic() + 1.0,
            )
        )
        for _ in range(100):
            record = broker._application_record
            assert record is not None
            if not record.token.active:
                break
            await asyncio.sleep(0)
        assert not record.token.active
        assert not revoke.done()

        with pytest.raises(PluginServiceRevokedError):
            await session.heartbeat()
        with pytest.raises(PluginServiceRevokedError):
            await session.submit(
                replace(
                    _chunk(),
                    chunk_id="racing-application-submit",
                    session_id=session.session_id,
                )
            )
        with pytest.raises(PluginServiceRevokedError):
            await grant.control.open_session()

        executor.close_future.set_result(_operation_ticket(None))
        await revoke
        await broker.close("application revocation test cleanup")
        kernel.close(1.0)

    asyncio.run(scenario())


def test_artifact_read_is_explicit_exact_isolated_verified_and_revocable(tmp_path) -> None:
    first_path = tmp_path / "first.onnx"
    second_path = tmp_path / "second.onnx"
    first_path.write_bytes(b"first-model")
    second_path.write_bytes(b"second-model")

    def record(path, payload: bytes) -> dict:
        return {
            "cache_hit": False,
            "format": "onnx",
            "local_path": str(path),
            "requested_uri": f"file://{path}",
            "resolved_uri": f"file://{path}",
            "sha256": hashlib.sha256(payload).hexdigest(),
        }

    plan = _plan(
        {
            "first": _plugin(
                "plugin://example/first",
                artifacts={"policy": record(first_path, b"first-model")},
                services=["artifact.read"],
            ),
            "second": _plugin(
                "plugin://example/second",
                artifacts={"policy": record(second_path, b"second-model")},
                services=["artifact.read"],
            ),
            "restricted": _plugin(
                "plugin://example/restricted",
                artifacts={"policy": record(first_path, b"first-model")},
            ),
            "empty": _plugin("plugin://example/empty"),
        }
    )
    broker, _, _ = _broker(plan)
    first_binding = PluginBinding.from_plan(plan, "first")
    serialized_binding = repr(
        {
            "config": first_binding.config,
            "requirements": first_binding.requirements,
        }
    )
    assert str(first_path) not in serialized_binding
    assert "resolved_uri" not in serialized_binding
    assert "local_path" not in serialized_binding

    first = broker.grant(first_binding)
    second = broker.grant(PluginBinding.from_plan(plan, "second"))
    restricted = broker.grant(PluginBinding.from_plan(plan, "restricted"))
    empty = broker.grant(PluginBinding.from_plan(plan, "empty"))

    assert tuple(first) == ("artifact.read",)
    assert tuple(second) == ("artifact.read",)
    assert tuple(restricted) == ()
    assert tuple(empty) == ()
    first_reader = first.require("artifact.read")
    second_reader = second.require("artifact.read")
    assert isinstance(first_reader, ScopedArtifactReadService)
    assert [item.artifact_id for item in first_reader.descriptors] == ["policy"]
    assert not hasattr(first_reader.descriptors[0], "local_path")
    assert not hasattr(first_reader.descriptors[0], "resolved_uri")

    async def exercise() -> None:
        resolved = await first_reader.resolve("policy")
        assert resolved.sha256 == hashlib.sha256(b"first-model").hexdigest()
        assert resolved.local_path == str(first_path)
        with pytest.raises(PluginServiceAccessError, match="outside the exact grant"):
            await first_reader.resolve("other")
        await broker.revoke("first", "artifact owner stopped")
        with pytest.raises(PluginServiceRevokedError, match="artifact owner stopped"):
            _ = first_reader.descriptors
        assert (await second_reader.resolve("policy")).local_path == str(second_path)

    asyncio.run(exercise())


def test_fluid_record_replay_services_have_exact_roles_and_are_revocable() -> None:
    plan = _plan(
        {
            "record": _plugin(
                "plugin://example/fluid-data",
                role="data_consumer",
                services=["fluid.audit"],
            ),
            "replay": _plugin(
                "plugin://example/fluid-control",
                role="control_producer",
                services=["fluid.replay"],
            ),
            "wrong-record": _plugin(
                "plugin://example/wrong-fluid-record",
                role="control_producer",
                services=["fluid.audit"],
            ),
            "wrong-replay": _plugin(
                "plugin://example/wrong-fluid-replay",
                role="data_consumer",
                services=["fluid.replay"],
            ),
        }
    )
    hub = FluidAuditHub("run-1")
    audit = FluidAuditService(hub.subscribe, lambda: hub.subscriber_count, lambda: hub.last_sequence)
    loaded: list[tuple] = []
    replay = FluidReplayService(loaded.append, lambda: bool(loaded))
    broker, _, _ = _broker(plan, fluid_audit=audit, fluid_replay=replay)

    record_services = broker.grant(PluginBinding.from_plan(plan, "record"))
    replay_services = broker.grant(PluginBinding.from_plan(plan, "replay"))
    subscription = record_services.require("fluid.audit").subscribe(capacity=1)
    assert hub.subscriber_count == 1
    replay_services.require("fluid.replay").load(())
    assert loaded == [()]
    with pytest.raises(PluginServiceAccessError, match=r"cannot receive: fluid.audit"):
        broker.grant(PluginBinding.from_plan(plan, "wrong-record"))
    with pytest.raises(PluginServiceAccessError, match=r"cannot receive: fluid.replay"):
        broker.grant(PluginBinding.from_plan(plan, "wrong-replay"))

    asyncio.run(broker.revoke("record"))
    assert subscription.closed
    asyncio.run(broker.revoke("replay"))
    with pytest.raises(PluginServiceRevokedError):
        replay_services.require("fluid.replay").load(())


@pytest.mark.parametrize(
    "plugin",
    (
        _plugin("plugin://example/empty-control", control={"robot": []}, services=["control"]),
        _plugin("plugin://example/no-targets", services=["control.targets"]),
        _plugin("plugin://example/no-control", services=["control"]),
        _plugin("plugin://example/no-observe", services=["observations"]),
        _plugin("plugin://example/no-artifacts", services=["artifact.read"]),
        _plugin("plugin://example/unknown", services=["artifact.admin"]),
    ),
)
def test_explicit_service_keys_never_expand_empty_scope(plugin: dict) -> None:
    plan = _plan({"subject": plugin}, precedence=["subject"])
    broker, _, _ = _broker(plan)
    with pytest.raises(PluginServiceAccessError):
        broker.grant(PluginBinding.from_plan(plan, "subject"))


def test_grant_rejects_noncanonical_binding_and_duplicate_instance() -> None:
    plan = _plan({"reader": _plugin("plugin://example/reader", services=["run.info"], config={"x": 1})})
    broker, _, _ = _broker(plan)
    binding = PluginBinding.from_plan(plan, "reader")
    forged = replace(binding, config=freeze({"x": 2}))
    with pytest.raises(PluginServiceAccessError, match="exactly match"):
        broker.grant(forged)
    broker.grant(binding)
    with pytest.raises(PluginServiceAccessError, match="already exists"):
        broker.grant(binding)


def test_control_targets_reject_a_forged_entity_binding_before_discovery() -> None:
    plan = _plan(
        {
            "driver": _plugin(
                "plugin://example/driver",
                bindings={"robot": "robots.authorized"},
                control={"robot": ["arm"]},
                services=["control.targets"],
            )
        },
        precedence=["driver"],
    )
    broker, _, _ = _broker(plan)
    binding = PluginBinding.from_plan(plan, "driver")
    forged = replace(binding, bindings=freeze({"robot": "robots.secret"}))

    with pytest.raises(PluginServiceAccessError, match="exactly match"):
        broker.grant(forged)

    targets = broker.grant(binding).require("control.targets")
    assert targets.descriptors[0].entity_id == "robots.authorized"


@pytest.mark.parametrize("scope", ("observe", "services"))
def test_broker_defensively_rejects_access_beyond_locked_requirements(scope: str) -> None:
    plugin = _plugin(
        "plugin://example/reader",
        observe=["sensor.allowed"],
        services=["run.info"],
    )
    if scope == "observe":
        plugin["requirements"]["observation_channels"] = []
    else:
        plugin["requirements"]["services"] = []
    plan = _plan({"reader": plugin})
    broker, _, _ = _broker(plan)
    with pytest.raises(PluginServiceAccessError, match="exceeds"):
        broker.grant(PluginBinding.from_plan(plan, "reader"))


def test_control_grant_accepts_interface_role_and_preserves_admission_split() -> None:
    plan = _plan(
        {
            "driver": _plugin(
                "plugin://example/driver",
                role="interface",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
            )
        },
        precedence=["driver"],
    )
    broker, _, executor = _broker(plan)
    catalog = broker.grant(PluginBinding.from_plan(plan, "driver"))
    service = catalog.require("control")
    assert tuple(catalog) == ("control",)
    with pytest.raises(PluginContractError, match=r"control\.targets.*unavailable"):
        catalog.require("control.targets")

    async def exercise() -> None:
        session = await service.open_session()
        assert isinstance(session, ScopedControlSession)
        assert not hasattr(session, "generation")
        submission = await session.submit(_chunk())
        assert isinstance(submission, ControlSubmission)
        assert submission.wait_admitted(0.1).chunk_id == "chunk-1"
        heartbeat = await session.heartbeat(0.1)
        assert heartbeat.result(0.1) is None
        cancelled = await session.cancel("chunk-1", 0.1)
        assert cancelled.result(0.1) is True
        await session.close(0.1)
        assert session.closed

    asyncio.run(exercise())
    assert executor.close_calls == 1


def test_control_targets_are_exact_immutable_canonical_and_backend_neutral() -> None:
    plan = _plan(
        {
            "driver": _plugin(
                "plugin://example/driver",
                role="interface",
                bindings={
                    "vehicle": "vehicles.delivery_car",
                    "appliance": "articulations.microwave",
                },
                control={"vehicle": ["steering", "drive"], "appliance": ["door"]},
                services=["control.targets"],
            )
        },
        precedence=["driver"],
    )
    broker, _, _ = _broker(plan)
    targets = broker.grant(PluginBinding.from_plan(plan, "driver")).require("control.targets")

    assert isinstance(targets, ScopedControlTargetService)
    assert targets.service_id == "fastsim.control.targets@1"
    assert [(item.binding_role, item.entity_id, item.resource_group) for item in targets.descriptors] == [
        ("appliance", "articulations.microwave", "door"),
        ("vehicle", "vehicles.delivery_car", "drive"),
        ("vehicle", "vehicles.delivery_car", "steering"),
    ]
    descriptor = targets.get("appliance", "door")
    assert descriptor.controller_ids == ("joint.passthrough@1",)
    assert tuple(item.controller_id for item in descriptor.controller_executions) == descriptor.controller_ids
    execution = descriptor.controller_executions[0]
    assert execution.terminal_policies == ("controller_default", "hold", "zero")
    assert execution.supports_convergence is False
    with pytest.raises(FrozenInstanceError):
        execution.supports_convergence = True  # type: ignore[misc]
    with pytest.raises(ValueError, match="canonical order"):
        ControlControllerExecutionDescriptor(
            controller_id="joint.invalid-order@1",
            terminal_policies=("zero", "hold"),
            supports_convergence=False,
        )
    with pytest.raises(ValueError, match="exactly consistent"):
        replace(descriptor, controller_ids=("joint.other@1",))
    assert descriptor.command_space_ids == ("joint.position@1",)
    assert descriptor.max_command_rate_hz == pytest.approx(100.0)
    assert [(axis.name, axis.units) for axis in descriptor.command_spaces[0].axes] == [("joint1", ("rad",))]
    assert descriptor.command_spaces[0].unit_rule == "per_axis"
    assert descriptor.command_spaces[0].supports_linear is True
    assert not hasattr(descriptor.command_spaces[0], "terminal_policies")
    assert not hasattr(descriptor.command_spaces[0], "supports_convergence")
    assert descriptor.command_spaces[0].frame_requirement == "forbidden"
    assert descriptor.command_spaces[0].allowed_frames == ()
    assert descriptor.command_spaces[0].default_frame is None

    forbidden = {
        "authority",
        "backend",
        "binding",
        "config",
        "native_handle",
        "plan",
        "provider",
        "runtime",
        "world",
    }
    assert forbidden.isdisjoint(name.casefold() for name in dir(targets) if not name.startswith("_"))
    assert forbidden.isdisjoint(name.casefold() for name in dir(execution) if not name.startswith("_"))
    with pytest.raises(PluginServiceAccessError, match="outside the exact grant"):
        targets.get("vehicle", "arm")

    asyncio.run(broker.revoke("driver", "targets revoked"))
    with pytest.raises(PluginServiceRevokedError, match="targets revoked"):
        _ = targets.descriptors
    with pytest.raises(PluginServiceRevokedError, match="targets revoked"):
        targets.get("appliance", "door")


def test_public_command_space_descriptor_mirrors_frame_capability_invariants() -> None:
    axis = ControlAxisDescriptor(name="value", units=("dimensionless",))

    def descriptor(
        frame_requirement: str,
        allowed_frames: tuple[str, ...] | None,
        default_frame: str | None = None,
    ) -> ControlCommandSpaceDescriptor:
        return ControlCommandSpaceDescriptor(
            command_space_id="tool.value@1",
            controller_ids=("tool.passthrough@1",),
            axes=(axis,),
            frame_requirement=frame_requirement,
            allowed_frames=allowed_frames,
            default_frame=default_frame,
            required_semantics={},
            unit_rule="exact",
            supports_linear=True,
        )

    with pytest.raises(ValueError, match=r"frame-capable.*explicit allowed-frame tuple"):
        descriptor("required", None)
    with pytest.raises(ValueError, match=r"frame-required.*at least one allowed frame"):
        descriptor("required", ())
    with pytest.raises(ValueError, match=r"frame-capable.*explicit allowed-frame tuple"):
        descriptor("optional", None)

    optional_frameless = descriptor("optional", ())
    required = descriptor("required", ("tool.frame", "world"), "tool.frame")
    forbidden = descriptor("forbidden", ())
    assert optional_frameless.allowed_frames == ()
    assert required.allowed_frames == ("tool.frame", "world")
    assert required.default_frame == "tool.frame"
    assert forbidden.allowed_frames == ()


def test_observations_filter_every_read_and_preserve_generation_barriers() -> None:
    plan = _plan(
        {
            "reader": _plugin(
                "plugin://example/reader",
                observe=["sensor.allowed"],
            )
        }
    )
    broker, kernel, _ = _broker(plan)
    kernel.observations.register(_Provider("sensor.allowed", 1.0))
    kernel.observations.register(_Provider("sensor.secret", 2.0))
    service = broker.grant(PluginBinding.from_plan(plan, "reader")).require("observations")
    subscription = service.subscribe(capacity=8)
    assert isinstance(subscription, ScopedObservationSubscription)
    kernel.observations.begin_generation(1)
    first = kernel.observations.collect(tick=0, sim_time_seconds=0.0, generation=1, read=lambda *_: None).snapshot

    assert service.channels == ("sensor.allowed",)
    assert [item.key.value for item in service.descriptors] == ["sensor.allowed"]
    assert tuple(service.latest_snapshot().values) == ("sensor.allowed",)
    assert tuple(service.snapshot(0, generation=1).values) == ("sensor.allowed",)
    assert float(service.latest("sensor.allowed").value[0]) == 1.0
    with pytest.raises(PluginServiceAccessError, match="outside the exact grant"):
        service.latest("sensor.secret")
    streamed = subscription.get(0.1)
    assert isinstance(streamed, ObservationSnapshot)
    assert tuple(streamed.values) == ("sensor.allowed",)
    assert streamed.sequence == first.sequence

    kernel.observations.begin_generation(2)
    kernel.observations.collect(tick=0, sim_time_seconds=0.0, generation=2, read=lambda *_: None)
    barrier = subscription.get(0.1)
    second = subscription.get(0.1)
    assert isinstance(barrier, ObservationGenerationBarrier)
    assert (barrier.previous_generation, barrier.generation) == (1, 2)
    assert isinstance(second, ObservationSnapshot)
    assert tuple(second.values) == ("sensor.allowed",)
    subscription.close()


def test_observation_get_async_does_not_block_application_loop() -> None:
    plan = _plan({"reader": _plugin("plugin://example/reader", observe=["sensor.allowed"])})
    broker, kernel, _ = _broker(plan)
    kernel.observations.register(_Provider("sensor.allowed", 1.0))
    service = broker.grant(PluginBinding.from_plan(plan, "reader")).require("observations")
    subscription = service.subscribe()
    kernel.observations.begin_generation(1)

    async def exercise() -> None:
        waiter = asyncio.create_task(subscription.get_async(0.5))
        await asyncio.sleep(0.01)
        kernel.observations.collect(tick=0, sim_time_seconds=0.0, generation=1, read=lambda *_: None)
        result = await waiter
        assert isinstance(result, ObservationSnapshot)
        assert tuple(result.values) == ("sensor.allowed",)

    asyncio.run(exercise())


def test_scoped_channel_subscription_filters_before_delivery_and_preserves_reset_barrier() -> None:
    plan = _plan({"reader": _plugin("plugin://example/reader", observe=["sensor.allowed"])})
    broker, kernel, _ = _broker(plan)
    kernel.observations.register(_Provider("sensor.allowed", 1.0))
    kernel.observations.register(_Provider("sensor.secret", 2.0))
    service = broker.grant(PluginBinding.from_plan(plan, "reader")).require("observations")
    subscription = service.subscribe_channels(capacity=8)

    assert isinstance(subscription, ScopedObservationChannelSubscription)
    kernel.observations.begin_generation(1)
    kernel.observations.collect(tick=0, sim_time_seconds=0.0, generation=1, read=lambda *_: None)
    first = subscription.get(0.1)
    assert isinstance(first, ObservationChannelEnvelope)
    assert first.sample.key.value == "sensor.allowed"

    kernel.observations.begin_generation(2)
    kernel.observations.collect(tick=0, sim_time_seconds=0.0, generation=2, read=lambda *_: None)
    barrier = subscription.get(0.1)
    second = subscription.get(0.1)
    assert isinstance(barrier, ObservationChannelGenerationBarrier)
    assert (barrier.previous_generation, barrier.generation) == (1, 2)
    assert isinstance(second, ObservationChannelEnvelope)
    assert second.sample.key.value == "sensor.allowed"
    subscription.close()


def test_scoped_channel_subscription_rejects_string_overflow_fail_closed() -> None:
    plan = _plan({"reader": _plugin("plugin://example/reader", observe=["sensor.allowed"])})
    broker, kernel, _ = _broker(plan)
    kernel.observations.register(_Provider("sensor.allowed", 1.0))
    service = broker.grant(PluginBinding.from_plan(plan, "reader")).require("observations")

    with pytest.raises(TypeError, match="must be SubscriptionOverflowPolicy"):
        service.subscribe_channels(overflow="drop_oldest")  # type: ignore[arg-type]


def test_record_and_evaluation_coexist_without_evaluation_bandwidth_entering_record_queue() -> None:
    evaluation_channels = [f"camera.evaluation.{index}" for index in range(32)]
    record = _plugin(
        "plugin://example/record",
        role="data_consumer",
        observe=["sensor.selected"],
        services=["observations"],
    )
    record["requirements"]["observation_demand"] = ["sensor.selected"]
    record["requirements"]["recording_sources"] = ["observations"]
    evaluation = _plugin(
        "plugin://example/evaluation",
        role="data_consumer",
        observe=evaluation_channels,
        services=["observations"],
    )
    evaluation["requirements"]["observation_demand"] = evaluation_channels
    plan = _plan({"evaluation": evaluation, "record": record})
    broker, kernel, _ = _broker(plan)
    for index, channel in enumerate(evaluation_channels):
        kernel.observations.register(_Provider(channel, float(index)))
    kernel.observations.register(_Provider("sensor.selected", 99.0))
    record_service = broker.grant(PluginBinding.from_plan(plan, "record")).require("observations")
    evaluation_service = broker.grant(PluginBinding.from_plan(plan, "evaluation")).require("observations")
    record_subscription = record_service.subscribe_channels(
        capacity=1,
        overflow=SubscriptionOverflowPolicy.DISCONNECT,
    )
    evaluation_subscription = evaluation_service.subscribe_channels(capacity=64)
    kernel.observations.begin_generation(1)

    for tick in range(10):
        kernel.observations.collect(
            tick=tick,
            sim_time_seconds=tick / 60.0,
            generation=1,
            read=lambda *_: None,
        )
        item = record_subscription.get(0.1)
        assert isinstance(item, ObservationChannelEnvelope)
        assert item.sample.key.value == "sensor.selected"
        assert item.channel_sequence == (tick + 1) * 33
        assert record_subscription.dropped == 0
        assert not record_subscription.closed
        evaluation_items = [evaluation_subscription.get(0.1) for _ in evaluation_channels]
        assert [entry.sample.key.value for entry in evaluation_items] == evaluation_channels
        assert evaluation_subscription.dropped == 0

    record_subscription.close()
    evaluation_subscription.close()


def test_run_info_is_minimal_and_event_publish_is_bounded_namespaced_and_frozen() -> None:
    plan = _plan(
        {
            "publisher": _plugin(
                "plugin://example/publisher",
                services=["run.info", "event.publish"],
                config={"private_token": "must-not-leak"},
            )
        }
    )
    broker, _, _ = _broker(plan, event_history_capacity=2)
    services = broker.grant(PluginBinding.from_plan(plan, "publisher"))
    info = services.require("run.info").get()
    assert (info.run_id, info.plan_digest, info.name, info.backend) == (
        "run-1",
        "d" * 64,
        "broker-test",
        "oracle",
    )
    assert not hasattr(info, "plan")
    assert "private_token" not in repr(info)

    publisher = services.require("event.publish")
    mutable = {"nested": [1, {"value": "before"}], "run_id": "spoof", "instance": "spoof"}
    first = publisher.publish("action.started", mutable)
    mutable["nested"][1]["value"] = "after"
    second = publisher.publish("action.finished", {"ok": True})
    third = publisher.publish("action.result", {"score": 1.0})

    assert first.run_id == "run-1" and first.instance == "publisher"
    assert first.qualified_topic == "plugin/publisher/action.started"
    assert first.sequence == 1 and second.sequence == 2 and third.sequence == 3
    assert first.payload["nested"][1]["value"] == "before"
    assert type(first.payload) is type(MappingProxyType({}))
    assert [event.sequence for event in broker.events] == [2, 3]
    with pytest.raises((TypeError, ValueError)):
        publisher.publish("bad topic", {})
    with pytest.raises((TypeError, ValueError)):
        publisher.publish("bad.payload", {"value": float("nan")})
    with pytest.raises((TypeError, ValueError)):
        publisher.publish("bad.payload", {"value": object()})


@pytest.mark.parametrize(
    ("topic", "payload"),
    (
        ("bad topic", MappingProxyType({})),
        ("valid.topic", MappingProxyType({"value": float("inf")})),
        ("valid.topic", MappingProxyType({"value": 1 << 4097})),
    ),
)
def test_public_published_event_constructor_defends_portability(topic: str, payload) -> None:
    with pytest.raises((TypeError, ValueError)):
        PublishedPluginEvent(
            run_id="run-1",
            plan_digest="d" * 64,
            instance="publisher",
            topic=topic,
            sequence=1,
            published_monotonic_ns=1,
            payload=payload,
        )


def test_public_published_event_copies_mapping_proxy_backing_storage() -> None:
    nested = {"value": "before"}
    backing = {"nested": MappingProxyType(nested)}
    event = PublishedPluginEvent(
        run_id="run-1",
        plan_digest="d" * 64,
        instance="publisher",
        topic="valid.topic",
        sequence=1,
        published_monotonic_ns=1,
        payload=MappingProxyType(backing),
    )

    nested["value"] = "after"
    backing["extra"] = True
    assert dict(event.payload) == {"nested": MappingProxyType({"value": "before"})}


def test_revoke_closes_subscriptions_and_all_new_calls_raise_revoked() -> None:
    plan = _plan(
        {
            "reader": _plugin(
                "plugin://example/reader",
                observe=["sensor.allowed"],
                services=["run.info", "event.publish"],
            )
        }
    )
    broker, kernel, _ = _broker(plan)
    kernel.observations.register(_Provider("sensor.allowed", 1.0))
    services = broker.grant(PluginBinding.from_plan(plan, "reader"))
    observations = services.require("observations")
    subscription = observations.subscribe()
    run_info = services.require("run.info")
    publisher = services.require("event.publish")

    asyncio.run(broker.revoke("reader", "test teardown"))
    assert subscription.closed
    for invoke in (
        lambda: observations.latest_snapshot(),
        lambda: observations.latest("not-granted"),
        lambda: subscription.get(0.0),
        run_info.get,
        lambda: publisher.publish("after.revoke", {}),
    ):
        with pytest.raises(PluginServiceRevokedError, match="test teardown"):
            invoke()
    subscription.close()
    subscription.close()
    asyncio.run(broker.revoke("reader", "ignored repeated reason"))


def test_revoke_interrupts_pending_async_observation_wait_with_revoked_error() -> None:
    plan = _plan({"reader": _plugin("plugin://example/reader", observe=["sensor.allowed"])})
    broker, _, _ = _broker(plan)
    observations = broker.grant(PluginBinding.from_plan(plan, "reader")).require("observations")
    subscription = observations.subscribe()

    async def exercise() -> None:
        waiting = asyncio.create_task(subscription.get_async())
        await asyncio.sleep(0.01)
        await broker.revoke("reader", "subscription revoked")
        with pytest.raises(PluginServiceRevokedError, match="subscription revoked"):
            await asyncio.wait_for(waiting, 0.5)

    asyncio.run(exercise())


def test_revoke_closes_open_control_session_exactly_once() -> None:
    plan = _plan(
        {
            "driver": _plugin(
                "plugin://example/driver",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
            )
        },
        precedence=["driver"],
    )
    broker, _, executor = _broker(plan)
    service = broker.grant(PluginBinding.from_plan(plan, "driver")).require("control")

    async def exercise() -> None:
        session = await service.open_session()
        await broker.revoke("driver", "plugin stopped")
        assert session.closed
        await session.close()
        await session.close()
        with pytest.raises(PluginServiceRevokedError):
            await session.heartbeat()
        with pytest.raises(PluginServiceRevokedError):
            await service.open_session()
        await broker.revoke("driver", "second call")

    asyncio.run(exercise())
    assert executor.close_calls == 1


def test_revoke_cancels_pending_open_and_reclaims_late_handle() -> None:
    plan = _plan(
        {
            "driver": _plugin(
                "plugin://example/driver",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
            )
        },
        precedence=["driver"],
    )
    broker, _, executor = _broker(plan)
    executor.open_future = Future()
    service = broker.grant(PluginBinding.from_plan(plan, "driver")).require("control")

    async def exercise() -> None:
        opening = asyncio.create_task(service.open_session())
        await asyncio.sleep(0)
        await broker.revoke("driver", "pending open revoked")
        with pytest.raises(PluginServiceRevokedError, match="pending open revoked"):
            await opening
        assert not executor.open_future.cancelled()
        executor.open_future.set_result(_operation_ticket(executor.handle))
        for _ in range(20):
            if executor.reclaimed_handles:
                break
            await asyncio.sleep(0)

    asyncio.run(exercise())
    assert executor.reclaimed_handles == [executor.handle]


def test_cancelling_revoke_caller_does_not_cancel_underlying_cleanup() -> None:
    plan = _plan(
        {
            "driver": _plugin(
                "plugin://example/driver",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
            )
        },
        precedence=["driver"],
    )
    broker, _, executor = _broker(plan, revoke_timeout_seconds=1.0)
    service = broker.grant(PluginBinding.from_plan(plan, "driver")).require("control")

    async def exercise() -> None:
        session = await service.open_session()
        executor.close_future = Future()
        caller = asyncio.create_task(broker.revoke("driver", "caller cancelled"))
        while executor.close_calls == 0:
            await asyncio.sleep(0)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert not executor.close_future.cancelled()
        executor.close_future.set_result(_operation_ticket(None))
        await broker.revoke("driver", "idempotent join")
        assert session.closed
        with pytest.raises(PluginServiceRevokedError):
            await service.open_session()

    asyncio.run(exercise())
    assert executor.close_calls == 1


def test_concurrent_single_instance_revoke_has_one_cleanup_owner() -> None:
    plan = _plan(
        {
            "driver": _plugin(
                "plugin://example/driver",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
            )
        },
        precedence=["driver"],
    )
    broker, _, executor = _broker(plan)
    service = broker.grant(PluginBinding.from_plan(plan, "driver")).require("control")

    async def exercise() -> None:
        await service.open_session()
        await asyncio.gather(*(broker.revoke("driver", f"caller-{index}") for index in range(32)))

    asyncio.run(exercise())
    assert executor.close_calls == 1


def test_cancelling_revoke_all_caller_does_not_cancel_reverse_cleanup_chain() -> None:
    plan = _plan(
        {
            "first": _plugin(
                "plugin://example/first",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
            ),
            "second": _plugin(
                "plugin://example/second",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
            ),
        },
        precedence=["first", "second"],
    )
    broker, _, executor = _broker(plan, revoke_timeout_seconds=1.0)
    first = broker.grant(PluginBinding.from_plan(plan, "first")).require("control")
    second = broker.grant(PluginBinding.from_plan(plan, "second")).require("control")

    async def exercise() -> None:
        await first.open_session()
        await second.open_session()
        executor.close_future = Future()
        caller = asyncio.create_task(broker.revoke_all("caller cancelled"))
        while executor.close_calls == 0:
            await asyncio.sleep(0)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        executor.close_future.set_result(_operation_ticket(None))
        await broker.revoke_all("join terminal cleanup")
        for service in (first, second):
            with pytest.raises(PluginServiceRevokedError):
                await service.open_session()

    asyncio.run(exercise())
    assert executor.close_calls == 2


def test_revoke_is_wall_bounded_even_when_control_close_never_completes() -> None:
    plan = _plan(
        {
            "driver": _plugin(
                "plugin://example/driver",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
            )
        },
        precedence=["driver"],
    )
    broker, _, executor = _broker(plan, revoke_timeout_seconds=0.02)
    service = broker.grant(PluginBinding.from_plan(plan, "driver")).require("control")

    async def exercise() -> float:
        await service.open_session()
        executor.close_future = Future()
        started = time.monotonic()
        with pytest.raises(ExceptionGroup):
            await broker.revoke("driver", "bounded cleanup")
        elapsed = time.monotonic() - started
        with pytest.raises(PluginServiceRevokedError):
            await service.open_session()
        return elapsed

    assert asyncio.run(exercise()) < 0.25
    assert executor.close_calls == 1


def test_revoke_all_is_idempotent_and_isolates_instances() -> None:
    plan = _plan(
        {
            "first": _plugin("plugin://example/first", services=["event.publish"]),
            "second": _plugin("plugin://example/second", services=["event.publish"]),
        }
    )
    broker, _, _ = _broker(plan)
    first = broker.grant(PluginBinding.from_plan(plan, "first")).require("event.publish")
    second = broker.grant(PluginBinding.from_plan(plan, "second")).require("event.publish")
    first.publish("before", {})
    second.publish("before", {})

    asyncio.run(broker.revoke("first", "first only"))
    with pytest.raises(PluginServiceRevokedError):
        first.publish("after", {})
    assert second.publish("still.active", {}).instance == "second"
    asyncio.run(broker.revoke_all("shutdown"))
    asyncio.run(broker.revoke_all("repeated"))
    with pytest.raises(PluginServiceRevokedError):
        second.publish("after", {})


def test_revoke_all_uses_strict_reverse_instance_and_resource_order(monkeypatch) -> None:
    plan = _plan(
        {
            "first": _plugin(
                "plugin://example/first",
                observe=["sensor.allowed"],
                services=["run.info", "event.publish"],
            ),
            "second": _plugin(
                "plugin://example/second",
                observe=["sensor.allowed"],
                services=["run.info", "event.publish"],
            ),
        }
    )
    broker, _, _ = _broker(plan)
    broker.grant(PluginBinding.from_plan(plan, "first"))
    broker.grant(PluginBinding.from_plan(plan, "second"))
    trace: list[str] = []

    event_revoke = service_implementation._EventPublishGrant._revoke
    info_revoke = service_implementation._RunInfoGrant._revoke
    observation_revoke = service_implementation._ObservationGrant._revoke

    async def traced_event(self, deadline):
        trace.append(f"event:{self._instance}")
        await event_revoke(self, deadline)

    async def traced_info(self, deadline):
        trace.append(f"info:{self._instance}")
        await info_revoke(self, deadline)

    async def traced_observation(self, deadline):
        trace.append(f"observations:{self._instance}")
        await observation_revoke(self, deadline)

    monkeypatch.setattr(service_implementation._EventPublishGrant, "_revoke", traced_event)
    monkeypatch.setattr(service_implementation._RunInfoGrant, "_revoke", traced_info)
    monkeypatch.setattr(service_implementation._ObservationGrant, "_revoke", traced_observation)

    asyncio.run(broker.revoke_all("ordered shutdown"))
    assert trace == [
        "event:second",
        "info:second",
        "observations:second",
        "event:first",
        "info:first",
        "observations:first",
    ]


def test_cleanup_failure_does_not_skip_remaining_resources_and_grant_is_terminal(monkeypatch) -> None:
    plan = _plan(
        {
            "subject": _plugin(
                "plugin://example/subject",
                observe=["sensor.allowed"],
                services=["run.info", "event.publish"],
            )
        }
    )
    broker, _, _ = _broker(plan)
    services = broker.grant(PluginBinding.from_plan(plan, "subject"))
    trace: list[str] = []
    info_revoke = service_implementation._RunInfoGrant._revoke
    observation_revoke = service_implementation._ObservationGrant._revoke

    async def failing_event(self, deadline):
        del self, deadline
        trace.append("event")
        raise RuntimeError("cleanup failed")

    async def traced_info(self, deadline):
        trace.append("info")
        await info_revoke(self, deadline)

    async def traced_observation(self, deadline):
        trace.append("observations")
        await observation_revoke(self, deadline)

    monkeypatch.setattr(service_implementation._EventPublishGrant, "_revoke", failing_event)
    monkeypatch.setattr(service_implementation._RunInfoGrant, "_revoke", traced_info)
    monkeypatch.setattr(service_implementation._ObservationGrant, "_revoke", traced_observation)

    with pytest.raises(ExceptionGroup, match="revocation failed"):
        asyncio.run(broker.revoke("subject", "failure containment"))
    assert trace == ["event", "info", "observations"]
    with pytest.raises(ExceptionGroup, match="revocation failed"):
        asyncio.run(broker.revoke("subject", "idempotent terminal join"))
    assert trace == ["event", "info", "observations"]
    for invoke in (
        services.require("run.info").get,
        lambda: services.require("event.publish").publish("after", {}),
        services.require("observations").latest_snapshot,
    ):
        with pytest.raises(PluginServiceRevokedError, match="failure containment"):
            invoke()


def test_public_catalog_has_no_privileged_escape_hatch() -> None:
    plan = _plan(
        {
            "reader": _plugin(
                "plugin://example/reader",
                observe=["sensor.allowed"],
                services=["run.info", "event.publish"],
            )
        }
    )
    broker, _, _ = _broker(plan)
    catalog = broker.grant(PluginBinding.from_plan(plan, "reader"))
    forbidden = {
        "backend",
        "binding",
        "config",
        "control_service",
        "kernel",
        "native_handle",
        "plan",
        "runtime",
        "world",
        "world_state",
    }
    for service_name in catalog:
        service = catalog.require(service_name)
        assert forbidden.isdisjoint(name.casefold() for name in dir(service) if not name.startswith("_"))
    assert tuple(inspect.signature(catalog.require("event.publish").publish).parameters) == ("topic", "payload")


def _with_scenario(
    plan: ExecutionPlan,
    *,
    behavior: dict | None,
    evaluation: dict | None = None,
) -> ExecutionPlan:
    scene = freeze({"robots": {"droid": {"id": "robots.droid", "kind": "robot"}}})
    frozen_behavior = freeze(behavior) if behavior is not None else None
    frozen_evaluation = freeze(evaluation) if evaluation is not None else None
    assert isinstance(scene, FrozenDict)
    assert frozen_behavior is None or isinstance(frozen_behavior, FrozenDict)
    assert frozen_evaluation is None or isinstance(frozen_evaluation, FrozenDict)
    scenario = ScenarioPlan(
        schema="fastsim-scenario-plan/1",
        source=FrozenDict({"authoring_path": "scenario", "kind": "inline"}),
        scene=scene,
        behavior=frozen_behavior,
        evaluation=frozen_evaluation,
        digest=content_digest(
            {
                "behavior": behavior,
                "evaluation": evaluation,
                "scene": {"robots": {"droid": {"id": "robots.droid", "kind": "robot"}}},
                "schema": "fastsim-scenario-plan/1",
            }
        ),
    )
    return replace(plan, scenario=scenario)


def test_scenario_read_is_exact_immutable_section_scoped_and_revocable() -> None:
    inputs = {"scene": "required", "behavior": "optional", "evaluation": "none"}
    plan = _with_scenario(
        _plan(
            {
                "rulebased": _plugin(
                    "plugin://example/rulebased",
                    services=["scenario.read"],
                    scenario_inputs=inputs,
                )
            }
        ),
        behavior={"actions": [{"action": "pick", "target": "cube"}]},
    )
    broker, _, _ = _broker(plan)
    catalog = broker.grant(PluginBinding.from_plan(plan, "rulebased"))

    assert tuple(catalog) == ("scenario.read",)
    service = catalog.require("scenario.read")
    assert isinstance(service, ScenarioReadService)
    assert service.service_id == SCENARIO_READ_SERVICE_ID == "fastsim.scenario.read@1"
    assert service.available_sections == (ScenarioSection.SCENE, ScenarioSection.BEHAVIOR)
    identity = service.identity()
    assert identity.schema == "fastsim-scenario-projection/1"
    assert identity.run_id == "run-1"
    assert identity.plan_digest == plan.digest
    assert identity.scenario_digest == plan.scenario.digest
    assert identity.source_kind == "inline"
    assert identity.selected_component is None

    scene = service.get("scene")
    behavior = service.get(ScenarioSection.BEHAVIOR)
    assert scene == plan.scenario.scene
    assert behavior == plan.scenario.behavior
    with pytest.raises(TypeError):
        scene["objects"] = {}  # type: ignore[index]
    with pytest.raises(ScenarioReadError) as denied:
        service.get("evaluation")
    assert denied.value.code == "SCENARIO_SECTION_DENIED"
    assert denied.value.service_id == "fastsim.scenario.read@1"
    assert denied.value.run_id == "run-1"

    asyncio.run(broker.revoke("rulebased", "reference plugin stopped"))
    for invoke in (service.identity, lambda: service.get("scene"), lambda: service.available_sections):
        with pytest.raises(ScenarioReadError) as revoked:
            invoke()
        assert revoked.value.code == ScenarioReadErrorCode.SERVICE_REVOKED.value
        assert revoked.value.run_id == "run-1"
        assert "reference plugin stopped" in revoked.value.message


def test_authorized_optional_absence_returns_none_but_none_mode_is_denied() -> None:
    inputs = {"scene": "required", "behavior": "optional", "evaluation": "none"}
    plan = _with_scenario(
        _plan(
            {
                "consumer": _plugin(
                    "plugin://example/optional-consumer",
                    services=["scenario.read"],
                    scenario_inputs=inputs,
                )
            }
        ),
        behavior=None,
    )
    broker, _, _ = _broker(plan)
    service = broker.grant(PluginBinding.from_plan(plan, "consumer")).require("scenario.read")

    assert service.available_sections == (ScenarioSection.SCENE,)
    assert service.get("behavior") is None
    with pytest.raises(ScenarioReadError) as denied:
        service.get("evaluation")
    assert denied.value.code == "SCENARIO_SECTION_DENIED"
    with pytest.raises(ScenarioReadError) as unknown:
        service.get("mission")
    assert unknown.value.code == "SCENARIO_SECTION_DENIED"


def test_scenario_identity_projects_exact_referenced_component_without_backend_details() -> None:
    inputs = {"scene": "required", "behavior": "none", "evaluation": "none"}
    plan = _with_scenario(
        _plan(
            {
                "consumer": _plugin(
                    "plugin://example/referenced-scenario-reader",
                    services=["scenario.read"],
                    scenario_inputs=inputs,
                )
            }
        ),
        behavior=None,
    )
    scenario_component = ResolvedComponent(
        requested="scenario://home/heat-food@^1.2",
        identity="scenario://home/heat-food",
        version="1.2.3",
        kind="scenario",
        manifest_sha256="e" * 64,
        manifest_source="<scenario-service-test>",
        variant="*",
        capabilities=(),
        requires=(),
        semantics=FrozenDict(),
        defaults=FrozenDict(),
        config_schema=FrozenDict(),
        resources=(),
    )
    source = freeze(
        {
            "kind": "component",
            "identity": scenario_component.identity,
            "requested": scenario_component.requested,
            "version": scenario_component.version,
            "variant": scenario_component.variant,
            "manifest_sha256": scenario_component.manifest_sha256,
        }
    )
    assert isinstance(source, FrozenDict)
    plan = replace(
        plan,
        scenario=replace(plan.scenario, source=source),
        components=tuple((*plan.components, scenario_component)),
    )
    broker, _, _ = _broker(plan)

    identity = broker.grant(PluginBinding.from_plan(plan, "consumer")).require("scenario.read").identity()
    assert identity.source_kind == "component"
    assert identity.selected_component is not None
    assert identity.selected_component.identity == "scenario://home/heat-food"
    assert identity.selected_component.requested == "scenario://home/heat-food@^1.2"
    assert identity.selected_component.version == "1.2.3"
    assert identity.selected_component.manifest_sha256 == "e" * 64
    assert {"backend", "manifest_source", "native_handle", "provider"}.isdisjoint(
        name for name in dir(identity.selected_component) if not name.startswith("_")
    )


def test_referenced_scenario_source_must_join_an_exact_locked_component() -> None:
    inputs = {"scene": "required", "behavior": "none", "evaluation": "none"}
    plan = _with_scenario(
        _plan(
            {
                "consumer": _plugin(
                    "plugin://example/forged-scenario-source-reader",
                    services=["scenario.read"],
                    scenario_inputs=inputs,
                )
            }
        ),
        behavior=None,
    )
    source = freeze(
        {
            "kind": "component",
            "identity": "scenario://home/forged",
            "requested": "scenario://home/forged@1.0.0",
            "version": "1.0.0",
            "variant": "*",
            "manifest_sha256": "f" * 64,
        }
    )
    assert isinstance(source, FrozenDict)
    plan = replace(plan, scenario=replace(plan.scenario, source=source))
    broker, _, _ = _broker(plan)

    with pytest.raises(PluginServiceAccessError, match="does not join an exact Scenario component release"):
        broker.grant(PluginBinding.from_plan(plan, "consumer"))


def test_referenced_scenario_source_requested_selector_must_match_locked_component() -> None:
    inputs = {"scene": "required", "behavior": "none", "evaluation": "none"}
    plan = _with_scenario(
        _plan(
            {
                "consumer": _plugin(
                    "plugin://example/forged-scenario-selector-reader",
                    services=["scenario.read"],
                    scenario_inputs=inputs,
                )
            }
        ),
        behavior=None,
    )
    scenario_component = ResolvedComponent(
        requested="scenario://home/heat-food@1.2.3",
        identity="scenario://home/heat-food",
        version="1.2.3",
        kind="scenario",
        manifest_sha256="e" * 64,
        manifest_source="<scenario-service-test>",
        variant="*",
        capabilities=(),
        requires=(),
        semantics=FrozenDict(),
        defaults=FrozenDict(),
        config_schema=FrozenDict(),
        resources=(),
    )
    source = freeze(
        {
            "kind": "component",
            "identity": scenario_component.identity,
            "requested": "scenario://home/heat-food@99.0.0",
            "version": scenario_component.version,
            "variant": scenario_component.variant,
            "manifest_sha256": scenario_component.manifest_sha256,
        }
    )
    assert isinstance(source, FrozenDict)
    plan = replace(
        plan,
        scenario=replace(plan.scenario, source=source),
        components=tuple((*plan.components, scenario_component)),
    )
    broker, _, _ = _broker(plan)

    with pytest.raises(PluginServiceAccessError, match="does not join an exact Scenario component release"):
        broker.grant(PluginBinding.from_plan(plan, "consumer"))


def test_optional_declaration_can_have_no_service_grant_and_all_none_is_provider_free() -> None:
    optional = {"scene": "none", "behavior": "optional", "evaluation": "none"}
    explicit_none = {"scene": "none", "behavior": "none", "evaluation": "none"}
    plan = _plan(
        {
            "optional_denied": _plugin(
                "plugin://example/optional-denied",
                scenario_inputs=optional,
            ),
            "explicit_none": _plugin(
                "plugin://example/explicit-none",
                scenario_inputs=explicit_none,
            ),
            "omitted": _plugin("plugin://example/omitted"),
        }
    )
    broker, _, _ = _broker(plan)

    for instance in ("optional_denied", "explicit_none", "omitted"):
        catalog = broker.grant(PluginBinding.from_plan(plan, instance))
        assert tuple(catalog) == ()
        with pytest.raises(PluginServiceUnavailableError) as denied:
            catalog.require("scenario.read")
        assert isinstance(denied.value, PluginContractError)
        assert denied.value.code == "SERVICE_ACCESS_DENIED"
        assert denied.value.service_id == "fastsim.scenario.read@1"
        assert denied.value.run_id is None
        assert denied.value.generation is None


def test_scenario_grant_rejects_requirement_tamper_against_locked_manifest() -> None:
    inputs = {"scene": "required", "behavior": "none", "evaluation": "none"}
    plugin = _plugin(
        "plugin://example/tamper-target",
        services=["scenario.read"],
        scenario_inputs=inputs,
    )
    plan = _plan({"subject": plugin})
    tampered_plugins = thaw(plan.plugins)
    tampered_plugins["subject"]["requirements"]["scenario_inputs"] = {
        "scene": "none",
        "behavior": "optional",
        "evaluation": "none",
    }
    plan = replace(plan, plugins=freeze(tampered_plugins))
    broker, _, _ = _broker(plan)

    with pytest.raises(PluginServiceAccessError, match="differ from the exact locked Plugin Manifest"):
        broker.grant(PluginBinding.from_plan(plan, "subject"))


def test_required_scenario_input_rejects_runtime_access_tamper() -> None:
    inputs = {"scene": "required", "behavior": "none", "evaluation": "none"}
    plugin = _plugin(
        "plugin://example/required-access-tamper",
        services=["scenario.read"],
        scenario_inputs=inputs,
    )
    plan = _plan({"subject": plugin})
    tampered_plugins = thaw(plan.plugins)
    tampered_plugins["subject"]["access"]["services"] = []
    plan = replace(plan, plugins=freeze(tampered_plugins))
    broker, _, _ = _broker(plan)

    with pytest.raises(PluginServiceAccessError, match="required Scenario inputs cannot be granted"):
        broker.grant(PluginBinding.from_plan(plan, "subject"))


def test_present_null_scenario_inputs_in_locked_manifest_is_rejected() -> None:
    plugin = _plugin("plugin://example/null-scenario-inputs")
    plan = _plan({"subject": plugin})
    component = plan.components[0]
    malformed = replace(component, semantics=freeze({"plugin": {"scenario_inputs": None}}))
    plan = replace(plan, components=(malformed,))
    broker, _, _ = _broker(plan)

    with pytest.raises(PluginServiceAccessError, match="declaration is malformed"):
        broker.grant(PluginBinding.from_plan(plan, "subject"))


def test_scenario_inputs_must_join_a_plugin_kind_component() -> None:
    plugin = _plugin("plugin://example/wrong-kind-scenario-reader")
    plan = _plan({"subject": plugin})
    wrong_kind = replace(plan.components[0], kind="object")
    plan = replace(plan, components=(wrong_kind,))
    broker, _, _ = _broker(plan)

    with pytest.raises(PluginServiceAccessError, match="does not join an exact locked component release"):
        broker.grant(PluginBinding.from_plan(plan, "subject"))


def test_scenario_provider_is_not_allocated_when_no_plugin_demands_it(monkeypatch) -> None:
    allocations = 0
    original = service_implementation._ScenarioReadGrant

    class CountingGrant(original):
        def __init__(self, *args, **kwargs):
            nonlocal allocations
            allocations += 1
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(service_implementation, "_ScenarioReadGrant", CountingGrant)
    plan = _plan(
        {
            "omitted": _plugin("plugin://example/provider-free-omitted"),
            "all_none": _plugin(
                "plugin://example/provider-free-all-none",
                scenario_inputs={"scene": "none", "behavior": "none", "evaluation": "none"},
            ),
        }
    )
    broker, _, _ = _broker(plan)

    assert tuple(broker.grant(PluginBinding.from_plan(plan, "omitted"))) == ()
    assert tuple(broker.grant(PluginBinding.from_plan(plan, "all_none"))) == ()
    assert allocations == 0
    assert broker.events == ()


def test_requesting_scenario_service_without_any_declared_input_fails_closed() -> None:
    plugin = _plugin("plugin://example/forged-reader", services=["scenario.read"])
    plan = _plan({"subject": plugin})
    broker, _, _ = _broker(plan)

    with pytest.raises(PluginServiceAccessError, match="cannot create an empty Scenario-section grant"):
        broker.grant(PluginBinding.from_plan(plan, "subject"))


def test_run_output_is_data_consumer_only_and_requires_injected_policy(tmp_path) -> None:
    record_plan = _plan(
        {
            "record": _plugin(
                "plugin://example/record",
                role="data_consumer",
                services=["run.output"],
            )
        }
    )
    binding = PluginBinding.from_plan(record_plan, "record")
    broker, _, _ = _broker(record_plan)
    with pytest.raises(PluginServiceAccessError, match="trusted deployment output policy"):
        broker.grant(binding)

    policy = RunOutputPolicy(tmp_path)
    manager = RunOutputManager(policy, run_id="run-1", run_name="broker-test")
    broker, _, _ = _broker(record_plan, output_manager=manager)
    assert broker.grant(binding).require("run.output").service_id == "fastsim.run.output@1"
    asyncio.run(broker.close())
    manager.close()
    policy.close()

    interface_plan = _plan(
        {
            "web": _plugin(
                "plugin://example/web",
                role="interface",
                services=["run.output"],
            )
        }
    )
    policy = RunOutputPolicy(tmp_path)
    manager = RunOutputManager(policy, run_id="run-1", run_name="broker-test")
    broker, _, _ = _broker(interface_plan, output_manager=manager)
    with pytest.raises(PluginServiceAccessError, match="only to data_consumer"):
        broker.grant(PluginBinding.from_plan(interface_plan, "web"))
    asyncio.run(broker.close())
    manager.close()
    policy.close()


def test_control_audit_is_scoped_to_consumer_and_interface_and_revoked() -> None:
    plan = _plan(
        {
            "record": _plugin(
                "plugin://example/record-audit",
                role="data_consumer",
                services=["control.audit"],
            ),
            "web": _plugin(
                "plugin://example/web-audit",
                role="interface",
                services=["control.audit"],
            ),
            "producer": _plugin(
                "plugin://example/producer-audit",
                role="control_producer",
                services=["control.audit"],
            ),
        }
    )

    class AuditExecutor(_Executor):
        def __init__(self) -> None:
            super().__init__()
            self.hub = ControlAuditHub(record_sequence_allocator=iter(range(1, 20)).__next__)
            self.audit_accesses = 0

        @property
        def audit_hub(self) -> ControlAuditHub:
            self.audit_accesses += 1
            return self.hub

    kernel = RuntimeKernel(plan, _Backend(), run_id="run-1")
    executor = AuditExecutor()
    runtime = RuntimeService(kernel)
    broker = ServiceBroker(plan, runtime, ControlService(executor))
    record_services = broker.grant(PluginBinding.from_plan(plan, "record"))
    web_services = broker.grant(PluginBinding.from_plan(plan, "web"))
    record_audit = record_services.require("control.audit")
    web_audit = web_services.require("control.audit")
    assert isinstance(record_audit, ControlAuditService)
    assert isinstance(web_audit, ControlAuditService)
    assert executor.audit_accesses == 2

    record_subscription = record_audit.subscribe(1, 4096, ControlAuditOverloadPolicy.DROP_OLDEST)
    web_subscription = web_audit.subscribe(2, 4096)
    first = ControlEvent(
        sequence=1,
        kind=ControlEventKind.SESSION_HEARTBEAT,
        generation=1,
        sim_tick=1,
        sim_time_s=0.01,
        received_monotonic_ns=1,
        session_id="session-audit",
    )
    second = replace(first, sequence=2, sim_tick=2, sim_time_s=0.02, received_monotonic_ns=2)
    executor.hub.publish_event(first)
    executor.hub.publish_event(second)

    record_gap = record_subscription.get(0)
    record_survivor = record_subscription.get(0)
    web_first = web_subscription.get(0)
    web_second = web_subscription.get(0)
    assert isinstance(record_gap, ControlAuditGap)
    assert isinstance(record_survivor, ControlAuditEnvelope)
    assert isinstance(web_first, ControlAuditEnvelope)
    assert isinstance(web_second, ControlAuditEnvelope)
    assert record_gap.first_record_sequence == web_first.record_sequence == 1
    assert record_survivor.record_sequence == web_second.record_sequence == 2

    with pytest.raises(PluginServiceAccessError, match=r"cannot receive: control\.audit"):
        broker.grant(PluginBinding.from_plan(plan, "producer"))

    async def revoke() -> None:
        await broker.revoke("record")
        assert record_subscription.closed
        with pytest.raises(PluginServiceRevokedError):
            record_subscription.get(0)
        assert executor.hub.subscriber_count == 1
        await broker.revoke("web")
        assert web_subscription.closed
        assert executor.hub.subscriber_count == 0

    asyncio.run(revoke())
    asyncio.run(broker.close())
    runtime.close()


def test_control_audit_root_is_never_touched_without_service_demand() -> None:
    plan = _plan({"empty": _plugin("plugin://example/no-audit")})

    class AuditProbeExecutor(_Executor):
        def __init__(self) -> None:
            super().__init__()
            self.audit_accesses = 0

        @property
        def audit_hub(self) -> ControlAuditHub:
            self.audit_accesses += 1
            return ControlAuditHub()

    kernel = RuntimeKernel(plan, _Backend(), run_id="run-1")
    executor = AuditProbeExecutor()
    runtime = RuntimeService(kernel)
    broker = ServiceBroker(plan, runtime, ControlService(executor))
    assert tuple(broker.grant(PluginBinding.from_plan(plan, "empty"))) == ()
    assert executor.audit_accesses == 0
    asyncio.run(broker.close())
    runtime.close()


@pytest.mark.parametrize("supported", [True, False])
def test_render_visibility_crosses_revocable_plugin_service_grant(supported: bool) -> None:
    from fastsim.runtime import RecordedRenderStateEnvelope, RenderStateApplyService, RigidRenderState

    calls = []

    async def apply_async(frame, timeout, **options):
        calls.append((frame, timeout, options))
        return "applied-receipt"

    root = RenderStateApplyService(
        lambda *_args, **_kwargs: None, apply_async,
        supports_render_visibility=lambda: supported,
    )
    plan = _plan({"replay": _plugin("plugin://example/replay", role="control_producer", services=["render.state.apply"])})
    broker, _, _ = _broker(plan, render_state_apply=root)
    grant = broker.grant(PluginBinding.from_plan(plan, "replay")).require("render.state.apply")
    # Replay probes this exact plugin-facing object during preparation.
    assert getattr(grant, "supports_render_visibility", False) is supported
    rigid = RigidRenderState("objects.box", (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0))
    frame = RecordedRenderStateEnvelope(1, None, "source", 1, 0, 0.0, (), (rigid,), (), 1)
    overrides = ({"entity_id": "environment", "relative_prim_path": "ceilings",
                  "expected_visibility": "invisible", "visibility": "inherited"},)

    async def exercise():
        if supported:
            assert await grant.load_async(frame, visibility_overrides=overrides) == "applied-receipt"
            assert calls[-1][2]["visibility_overrides"] == overrides
            with pytest.raises(ValueError, match="strict"):
                await grant.load_async(frame, structural_compatibility=True, visibility_overrides=overrides)
        else:
            with pytest.raises(RuntimeError, match="does not support"):
                await grant.load_async(frame, visibility_overrides=overrides)
            assert not calls
        await grant.load_async(frame)
        assert "visibility_overrides" not in calls[-1][2]
        await broker.revoke("replay")
        with pytest.raises(PluginServiceRevokedError):
            _ = grant.supports_render_visibility
        with pytest.raises(PluginServiceRevokedError):
            await grant.load_async(frame, visibility_overrides=overrides)

    asyncio.run(exercise())
