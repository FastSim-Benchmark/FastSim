from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace

import pytest

from fastsim.control.authority import ControlAuthorityDriver
from fastsim.control.contracts import (
    ActuatorResource,
    AppliedTrackCommand,
    AuthorityActuationPort,
    ChunkExecutionPolicy,
    ChunkResult,
    ChunkStartMode,
    ChunkStatus,
    ChunkTiming,
    CommandSpaceId,
    CompletionPolicy,
    ControlCapabilityProvider,
    ControlChunk,
    ControlFrame,
    ControllerId,
    ControlObservationRef,
    ControlTrack,
    InterpolationMode,
    LeaseStatus,
    ResourceCapability,
    ResourceGroupId,
    ResourceSet,
    SessionPolicy,
    TerminalPolicy,
    TrackResult,
    WorldDependencyStamp,
)
from fastsim.control.controllers import (
    ControllerDescriptor,
    ControllerRegistry,
    PassthroughController,
    default_passthrough_registry,
)
from fastsim.control.errors import (
    ControlQueueFullError,
    ControlRuntimeClosedError,
    ControlServiceError,
    ControlSessionError,
    ControlValidationError,
    UnsupportedControlError,
)
from fastsim.control.executor import ControlChunkExecutor, ControlChunkExecutorOptions
from fastsim.control.service import ControlService, ControlSession
from fastsim.control.spaces import CommandSpaceDefinition, CommandSpaceRegistry, FrameRequirement, UnitRule
from fastsim.control.tickets import ChunkTicket
from fastsim.runtime import (
    AuthorityParticipantExecutionError,
    BackendTick,
    EntityId,
    RecordingSequencer,
    RuntimeKernel,
    RuntimeOptions,
    RuntimeState,
)


class DeterministicBackend:
    def __init__(self, dt: float = 0.01) -> None:
        self.dt = dt
        self.tick = 0
        self.sim_time_s = 0.0

    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        del plan, seed
        return BackendTick(0, 0.0)

    def reset(self, *, seed: int) -> BackendTick:
        del seed
        self.tick = 0
        self.sim_time_s = 0.0
        return BackendTick(0, 0.0)

    def step(self) -> BackendTick:
        self.tick += 1
        self.sim_time_s = self.tick * self.dt
        return BackendTick(self.tick, self.sim_time_s)

    def read_observation(self, entity_id: str, provider_key: str) -> object:
        raise AssertionError(f"unexpected observation read {entity_id}:{provider_key}")

    def close(self) -> None:
        return None


class HostileNativeStepError(RuntimeError):
    def __init__(self, world: object) -> None:
        self.world = world
        super().__init__("race hostile step")


class GatedFailingBackend(DeterministicBackend):
    def __init__(self) -> None:
        super().__init__()
        self.fail_next_step = False
        self.step_entered = threading.Event()
        self.step_release = threading.Event()

    def step(self) -> BackendTick:
        if not self.fail_next_step:
            return super().step()
        self.step_entered.set()
        if not self.step_release.wait(2.0):
            raise TimeoutError("test did not release hostile native step")
        raise HostileNativeStepError(self)


class DependencyProvider:
    def __init__(self) -> None:
        self.failure: BaseException | None = None

    def current(self, *, generation: int, scopes: tuple[str, ...]) -> WorldDependencyStamp:
        if self.failure is not None:
            raise self.failure
        return WorldDependencyStamp(
            generation,
            "scene-static",
            "collision-static",
            tuple((scope, f"revision-{scope}") for scope in scopes),
        )


class StaticCapabilityProvider:
    def __init__(self, capability: ResourceCapability) -> None:
        self.capability = capability

    def resolve(self, resource: ActuatorResource) -> ResourceCapability:
        assert resource == self.capability.resource
        return self.capability


class MappingCapabilityProvider:
    def __init__(self, *capabilities: ResourceCapability) -> None:
        self.capabilities = {capability.resource: capability for capability in capabilities}

    def resolve(self, resource: ActuatorResource) -> ResourceCapability:
        return self.capabilities[resource]


class RecordingActuation(AuthorityActuationPort):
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


class PossiblyMutatingActuation(RecordingActuation):
    def apply_control(self, frame) -> None:
        super().apply_control(frame)
        raise RuntimeError("unknown failure after possible native mutation")


class BlockingAuthorityCommand:
    operation = "tests.block_authority"

    def __init__(self, entered: threading.Event, release: threading.Event) -> None:
        self.entered = entered
        self.release = release

    def execute(self, backend, context) -> None:
        del backend, context
        self.entered.set()
        if not self.release.wait(1.0):
            raise TimeoutError("test did not release authority command")


class FinishTicketsAuthorityCommand:
    operation = "tests.finish_control_tickets"

    def __init__(self, tickets: tuple[ChunkTicket, ...]) -> None:
        self.tickets = tickets
        self.executed_thread_id: int | None = None

    def execute(self, backend, context) -> None:
        del backend, context
        self.executed_thread_id = threading.get_ident()
        for ticket in self.tickets:
            assert ticket._finish(_successful_result(ticket))


class ControlHarness:
    def __init__(
        self,
        *,
        physics_hz: float = 100.0,
        options: ControlChunkExecutorOptions | None = None,
        capability_provider: ControlCapabilityProvider | None = None,
        controller_registry: ControllerRegistry | None = None,
        backend: DeterministicBackend | None = None,
        actuation: AuthorityActuationPort | None = None,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
        record_sequence_allocator: Callable[[], int] | None = None,
        start_paused: bool = False,
    ) -> None:
        self.backend = backend or DeterministicBackend(1.0 / physics_hz)
        self.dependency = DependencyProvider()
        self.actuation = actuation or RecordingActuation()
        runtime_holder: dict[str, RuntimeKernel] = {}
        self.executor = ControlChunkExecutor(
            "run-fault-tests",
            controller_registry=controller_registry or default_passthrough_registry(),
            dependency_provider=self.dependency,
            capability_provider=capability_provider,
            authority_submitter=lambda command, **kwargs: runtime_holder["runtime"].submit_authority(command, **kwargs),
            options=options,
            monotonic_ns=monotonic_ns,
        )
        self.driver = ControlAuthorityDriver(self.executor, self.actuation)
        self.runtime = RuntimeKernel(
            SimpleNamespace(runtime={"seed": 19, "physics_hz": physics_hz}),
            self.backend,
            run_id="run-fault-tests",
            options=RuntimeOptions(step_pacing_seconds=0.001, mailbox_batch_limit=1),
            authority_participants=(self.driver.participant_spec(),),
            record_sequence_allocator=record_sequence_allocator,
            observation_record_sequence_allocator=None,
            start_paused=start_paused,
        )
        runtime_holder["runtime"] = self.runtime
        self.executor.request_start().result(1.0)
        self.runtime.prepare(timeout=1.0)

    def close(self) -> None:
        if not self.executor.closed and self.runtime.state in {
            RuntimeState.READY,
            RuntimeState.RUNNING,
            RuntimeState.PAUSED,
        }:
            self.executor.request_close().result(1.0)
        if self.runtime.state is not RuntimeState.CLOSED:
            self.runtime.close(timeout=1.0)
        _wait_until(lambda: self.executor.closed)


def _wait_until(predicate, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.001)
    raise TimeoutError("condition did not become true before test deadline")


def _resource(entity: str, group: str = "arm") -> ActuatorResource:
    return ActuatorResource(EntityId(entity), ResourceGroupId(group))


def _policy(source: str, resource: ActuatorResource) -> SessionPolicy:
    return SessionPolicy(
        principal_id=f"plugin:{source}",
        source_id=source,
        allowed_resources=ResourceSet((resource,)),
        observation_channels=(),
        precedence_tier=0,
    )


def _chunk(
    *,
    session,
    context,
    resource: ActuatorResource,
    chunk_id: str,
    frames: tuple[ControlFrame, ...] | None = None,
    interpolation: InterpolationMode = InterpolationMode.ZERO_ORDER_HOLD,
    controller: ControllerId | str = "joint.passthrough@1",
    command_space: CommandSpaceId | str = "joint.position@1",
    timing: ChunkTiming | None = None,
) -> ControlChunk:
    return ControlChunk(
        run_id=session.run_id,
        chunk_id=chunk_id,
        session_id=session.session_id,
        generation=context.generation,
        dependency=context.dependency,
        observation=context.observation_ref,
        tracks=(
            ControlTrack(
                track_id="arm",
                resource=resource,
                controller=ControllerId(controller) if isinstance(controller, str) else controller,
                command_space=CommandSpaceId(command_space) if isinstance(command_space, str) else command_space,
                frames=frames or (ControlFrame(0.0, ("joint1",), (0.0,), ("rad",)),),
                interpolation=interpolation,
            ),
        ),
        timing=timing or ChunkTiming(),
    )


def _successful_result(ticket: ChunkTicket) -> ChunkResult:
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
        final_observation=ControlObservationRef(
            "run-fault-tests",
            ticket.generation,
            1,
            0.01,
            2,
            1,
            "fastsim-observation/1",
        ),
    )


def _resource_capability(
    resource: ActuatorResource,
    axis_units: dict[str, frozenset[str]],
    *,
    max_command_rate_hz: float = 100.0,
) -> ResourceCapability:
    return ResourceCapability(
        resource=resource,
        command_spaces=frozenset({CommandSpaceId("joint.position@1")}),
        controllers=frozenset({ControllerId("joint.passthrough@1")}),
        max_command_rate_hz=max_command_rate_hz,
        axis_units=({CommandSpaceId("joint.position@1"): axis_units} if axis_units else {}),
        ordered_axes=({CommandSpaceId("joint.position@1"): tuple(sorted(axis_units))} if axis_units else {}),
    )


def _capability(
    resource: ActuatorResource,
    axis_units: dict[str, frozenset[str]],
    *,
    max_command_rate_hz: float = 100.0,
) -> StaticCapabilityProvider:
    return StaticCapabilityProvider(
        _resource_capability(
            resource,
            axis_units,
            max_command_rate_hz=max_command_rate_hz,
        )
    )


def test_explicit_capability_axis_map_rejects_unknown_axis_before_actuation() -> None:
    resource = _resource("robots.axis-scoped")
    harness = ControlHarness(capability_provider=_capability(resource, {"joint1": frozenset({"rad"})}))
    try:
        session = ControlService(harness.executor).bind_session_factory(_policy("axis-scoped", resource)).open_session()
        submission = session.submit(
            _chunk(
                session=session,
                context=session.observe(timeout=1.0),
                resource=resource,
                chunk_id="unknown-axis",
                frames=(ControlFrame(0.0, ("bogus_joint",), (0.0,), ("rad",)),),
            )
        )

        with pytest.raises(UnsupportedControlError, match="does not declare axis 'bogus_joint'"):
            submission.wait_admitted(timeout=1.0)
        assert submission.wait_result(timeout=1.0).status is ChunkStatus.REJECTED
        harness.runtime.start(timeout=1.0)
        harness.runtime.pause(timeout=1.0)
        assert harness.actuation.frames == []
    finally:
        harness.close()


def test_admission_matches_joint_and_ee_target_axes_and_declared_frames() -> None:
    resource = _resource("robots.multi-space")
    joint_space = CommandSpaceId("joint.position@1")
    ee_space = CommandSpaceId("ee.pose@1")
    capability = ResourceCapability(
        resource=resource,
        command_spaces=frozenset({joint_space, ee_space}),
        controllers=frozenset(
            {
                ControllerId("joint.passthrough@1"),
                ControllerId("ee.passthrough@1"),
            }
        ),
        max_command_rate_hz=100.0,
        axis_units={joint_space: {"joint1": frozenset({"rad"})}},
        ordered_axes={joint_space: ("joint1",)},
        allowed_frames={ee_space: ("world",)},
        default_frames={ee_space: "world"},
    )
    harness = ControlHarness(capability_provider=StaticCapabilityProvider(capability))
    try:
        session = ControlService(harness.executor).bind_session_factory(_policy("multi-space", resource)).open_session()
        harness.runtime.start(timeout=1.0)
        harness.runtime.pause(timeout=1.0)
        context = session.observe(timeout=1.0)
        target_spaces = {
            command.command_space_id: command
            for command in harness.executor.describe_control_target(resource).command_spaces
        }
        assert target_spaces[ee_space].supports_linear is False

        def ee_chunk(
            chunk_id: str,
            frame: str | None,
            interpolation: InterpolationMode = InterpolationMode.ZERO_ORDER_HOLD,
        ) -> ControlChunk:
            return ControlChunk(
                run_id=session.run_id,
                chunk_id=chunk_id,
                session_id=session.session_id,
                generation=context.generation,
                dependency=context.dependency,
                observation=context.observation_ref,
                tracks=(
                    ControlTrack(
                        track_id="arm",
                        resource=resource,
                        controller=ControllerId("ee.passthrough@1"),
                        command_space=ee_space,
                        frames=(
                            ControlFrame(
                                0.0,
                                ("x", "y", "z", "qx", "qy", "qz", "qw"),
                                (0.4, 0.0, 0.3, 0.0, 0.0, 0.0, 1.0),
                                ("m", "m", "m", "dimensionless", "dimensionless", "dimensionless", "dimensionless"),
                                frame=frame,
                            ),
                        ),
                        interpolation=interpolation,
                    ),
                ),
            )

        accepted = session.submit(ee_chunk("ee-valid", "world"))
        accepted.wait_admitted(timeout=1.0)
        assert session.cancel("ee-valid", timeout=1.0).result(1.0)
        assert accepted.wait_result(timeout=1.0).status is ChunkStatus.CANCELLED

        rejected = session.submit(ee_chunk("ee-wrong-frame", "map"))
        with pytest.raises(UnsupportedControlError, match="outside the advertised frame set"):
            rejected.wait_admitted(timeout=1.0)
        assert rejected.wait_result(timeout=1.0).status is ChunkStatus.REJECTED

        linear = session.submit(ee_chunk("ee-linear", "world", InterpolationMode.LINEAR))
        with pytest.raises(ControlValidationError, match="does not support linear interpolation"):
            linear.wait_admitted(timeout=1.0)
        assert linear.wait_result(timeout=1.0).status is ChunkStatus.REJECTED

        defaulted = session.submit(ee_chunk("ee-default-frame", None))
        defaulted.wait_admitted(timeout=1.0)
        harness.runtime.single_step(timeout=1.0)
        assert defaulted.wait_result(timeout=1.0).status is ChunkStatus.SUCCEEDED
        assert harness.actuation.frames[-1].commands[0].frame == "world"
        session.close(timeout=1.0)
    finally:
        harness.close()


def test_frame_required_admission_rejects_provider_without_an_allowed_frame_set() -> None:
    resource = _resource("robots.frame-undeclared")
    space = CommandSpaceId("ee.pose@1")
    capability = ResourceCapability(
        resource=resource,
        command_spaces=frozenset({space}),
        controllers=frozenset({ControllerId("ee.passthrough@1")}),
        max_command_rate_hz=100.0,
    )
    harness = ControlHarness(capability_provider=StaticCapabilityProvider(capability))
    try:
        session = (
            ControlService(harness.executor).bind_session_factory(_policy("frame-undeclared", resource)).open_session()
        )
        context = session.observe(timeout=1.0)
        submission = session.submit(
            ControlChunk(
                run_id=session.run_id,
                chunk_id="frame-guessed-by-caller",
                session_id=session.session_id,
                generation=context.generation,
                dependency=context.dependency,
                observation=context.observation_ref,
                tracks=(
                    ControlTrack(
                        track_id="arm",
                        resource=resource,
                        controller=ControllerId("ee.passthrough@1"),
                        command_space=space,
                        frames=(
                            ControlFrame(
                                0.0,
                                ("x", "y", "z", "qx", "qy", "qz", "qw"),
                                (0.4, 0.0, 0.3, 0.0, 0.0, 0.0, 1.0),
                                (
                                    "m",
                                    "m",
                                    "m",
                                    "dimensionless",
                                    "dimensionless",
                                    "dimensionless",
                                    "dimensionless",
                                ),
                                frame="world",
                            ),
                        ),
                    ),
                ),
            )
        )

        with pytest.raises(UnsupportedControlError, match="requires an explicit allowed-frame declaration"):
            submission.wait_admitted(timeout=1.0)
        assert submission.wait_result(timeout=1.0).status is ChunkStatus.REJECTED
        assert harness.actuation.frames == []
    finally:
        harness.close()


def test_explicit_capability_axis_map_rejects_wrong_unit_at_admission() -> None:
    resource = _resource("robots.unit-scoped")
    harness = ControlHarness(capability_provider=_capability(resource, {"joint1": frozenset({"rad"})}))
    try:
        session = ControlService(harness.executor).bind_session_factory(_policy("unit-scoped", resource)).open_session()
        submission = session.submit(
            _chunk(
                session=session,
                context=session.observe(timeout=1.0),
                resource=resource,
                chunk_id="wrong-unit",
                frames=(ControlFrame(0.0, ("joint1",), (0.0,), ("m",)),),
            )
        )

        with pytest.raises(UnsupportedControlError, match="axis 'joint1' does not support unit 'm'"):
            submission.wait_admitted(timeout=1.0)
        assert submission.wait_result(timeout=1.0).status is ChunkStatus.REJECTED
        harness.runtime.start(timeout=1.0)
        harness.runtime.pause(timeout=1.0)
        assert harness.actuation.frames == []
    finally:
        harness.close()


def test_uniform_unit_descriptor_normalization_and_executor_admission_are_consistent() -> None:
    resource = _resource("robots.uniform-contract")
    space = CommandSpaceId("test.uniform_position@1")
    controller = ControllerId("test.uniform_passthrough@1")
    registry = ControllerRegistry(
        CommandSpaceRegistry(
            (
                CommandSpaceDefinition(
                    space,
                    FrameRequirement.FORBIDDEN,
                    allowed_uniform_units=frozenset({"m", "rad"}),
                ),
            )
        ),
        (
            PassthroughController(
                ControllerDescriptor(
                    controller,
                    frozenset({space}),
                    frozenset(TerminalPolicy),
                )
            ),
        ),
    )
    registry.seal()
    capability = ResourceCapability(
        resource=resource,
        command_spaces=frozenset({space}),
        controllers=frozenset({controller}),
        max_command_rate_hz=100.0,
        axis_units={
            space: {
                "axis_a": frozenset({"m", "rad"}),
                "axis_b": frozenset({"m", "rad"}),
            }
        },
        ordered_axes={space: ("axis_a", "axis_b")},
    )
    harness = ControlHarness(
        capability_provider=StaticCapabilityProvider(capability),
        controller_registry=registry,
    )
    try:
        descriptor = harness.executor.describe_control_target(resource).command_spaces[0]
        assert descriptor.unit_rule is UnitRule.UNIFORM
        assert [axis.units for axis in descriptor.axes] == [("m", "rad"), ("m", "rad")]

        session = (
            ControlService(harness.executor).bind_session_factory(_policy("uniform-contract", resource)).open_session()
        )
        context = session.observe(timeout=1.0)
        legal = session.submit(
            _chunk(
                session=session,
                context=context,
                resource=resource,
                chunk_id="uniform-legal",
                frames=(ControlFrame(0.0, ("axis_a", "axis_b"), (0.0, 0.0), ("rad", "rad")),),
                controller=controller,
                command_space=space,
            )
        )
        legal.wait_admitted(timeout=1.0)
        assert session.cancel("uniform-legal", timeout=1.0).result(1.0)
        assert legal.wait_result(timeout=1.0).status is ChunkStatus.CANCELLED

        mixed = session.submit(
            _chunk(
                session=session,
                context=context,
                resource=resource,
                chunk_id="uniform-mixed",
                frames=(ControlFrame(0.0, ("axis_a", "axis_b"), (0.0, 0.0), ("m", "rad")),),
                controller=controller,
                command_space=space,
            )
        )
        with pytest.raises(ControlValidationError, match="requires one uniform unit"):
            mixed.wait_admitted(timeout=1.0)
        assert mixed.wait_result(timeout=1.0).status is ChunkStatus.REJECTED
        assert harness.actuation.frames == []
    finally:
        harness.close()


def test_controller_execution_descriptor_matches_terminal_and_convergence_admission() -> None:
    resource = _resource("robots.execution-contract")
    space = CommandSpaceId("joint.position@1")
    nonconverging_id = ControllerId("joint.a-zero-only@1")
    converging_id = ControllerId("joint.z-zero-converging@1")
    registry = ControllerRegistry(
        CommandSpaceRegistry.with_builtins(),
        (
            PassthroughController(
                ControllerDescriptor(
                    nonconverging_id,
                    frozenset({space}),
                    frozenset({TerminalPolicy.ZERO}),
                    supports_convergence=False,
                )
            ),
            PassthroughController(
                ControllerDescriptor(
                    converging_id,
                    frozenset({space}),
                    frozenset({TerminalPolicy.ZERO}),
                    supports_convergence=True,
                )
            ),
        ),
    )
    registry.seal()
    capability = ResourceCapability(
        resource=resource,
        command_spaces=frozenset({space}),
        controllers=frozenset({nonconverging_id, converging_id}),
        max_command_rate_hz=100.0,
        axis_units={space: {"joint1": frozenset({"rad"})}},
        ordered_axes={space: ("joint1",)},
    )
    harness = ControlHarness(
        capability_provider=StaticCapabilityProvider(capability),
        controller_registry=registry,
    )
    try:
        target = harness.executor.describe_control_target(resource)
        assert target.controller_ids == (nonconverging_id, converging_id)
        assert tuple(item.controller_id for item in target.controller_executions) == target.controller_ids
        assert [item.terminal_policies for item in target.controller_executions] == [
            (TerminalPolicy.ZERO,),
            (TerminalPolicy.ZERO,),
        ]
        assert [item.supports_convergence for item in target.controller_executions] == [False, True]

        session = (
            ControlService(harness.executor)
            .bind_session_factory(_policy("execution-contract", resource))
            .open_session()
        )
        context = session.observe(timeout=1.0)

        default_hold = session.submit(
            _chunk(
                session=session,
                context=context,
                resource=resource,
                chunk_id="default-hold-rejected",
                controller=nonconverging_id,
            )
        )
        with pytest.raises(UnsupportedControlError, match="does not support terminal policy hold"):
            default_hold.wait_admitted(timeout=1.0)
        assert default_hold.wait_result(timeout=1.0).status is ChunkStatus.REJECTED

        zero_chunk = replace(
            _chunk(
                session=session,
                context=context,
                resource=resource,
                chunk_id="explicit-zero-accepted",
                controller=nonconverging_id,
            ),
            execution=ChunkExecutionPolicy(terminal=TerminalPolicy.ZERO),
        )
        zero_submission = session.submit(zero_chunk)
        zero_submission.wait_admitted(timeout=1.0)
        assert session.cancel(zero_chunk.chunk_id, timeout=1.0).result(1.0)
        assert zero_submission.wait_result(timeout=1.0).status is ChunkStatus.CANCELLED

        no_convergence = replace(
            zero_chunk,
            chunk_id="controller-done-rejected",
            execution=ChunkExecutionPolicy(
                completion=CompletionPolicy.CONTROLLER_DONE,
                terminal=TerminalPolicy.ZERO,
            ),
        )
        no_convergence_submission = session.submit(no_convergence)
        with pytest.raises(UnsupportedControlError, match="does not support controller_done completion"):
            no_convergence_submission.wait_admitted(timeout=1.0)
        assert no_convergence_submission.wait_result(timeout=1.0).status is ChunkStatus.REJECTED

        converging = replace(
            no_convergence,
            chunk_id="controller-done-accepted",
            tracks=(replace(no_convergence.tracks[0], controller=converging_id),),
        )
        converging_submission = session.submit(converging)
        converging_submission.wait_admitted(timeout=1.0)
        assert session.cancel(converging.chunk_id, timeout=1.0).result(1.0)
        assert converging_submission.wait_result(timeout=1.0).status is ChunkStatus.CANCELLED
        assert harness.actuation.frames == []
    finally:
        harness.close()


def test_dynamic_command_space_without_axis_contract_fails_closed() -> None:
    resource = _resource("robots.axis-unconstrained")
    harness = ControlHarness(capability_provider=_capability(resource, {}))
    try:
        session = (
            ControlService(harness.executor)
            .bind_session_factory(_policy("axis-unconstrained", resource))
            .open_session()
        )
        submission = session.submit(
            _chunk(
                session=session,
                context=session.observe(timeout=1.0),
                resource=resource,
                chunk_id="unconstrained-axis",
                frames=(ControlFrame(0.0, ("bogus_joint",), (0.25,), ("rad",)),),
            )
        )

        with pytest.raises(UnsupportedControlError, match="does not declare axes"):
            submission.wait_admitted(timeout=1.0)
        assert submission.wait_result(timeout=1.0).status is ChunkStatus.REJECTED
        assert harness.actuation.frames == []
    finally:
        harness.close()


def test_resource_capability_maximum_rate_is_enforced_at_admission() -> None:
    resource = _resource("robots.rate-scoped")
    harness = ControlHarness(
        capability_provider=_capability(
            resource,
            {"joint1": frozenset({"rad"})},
            max_command_rate_hz=50.0,
        )
    )
    try:
        session = ControlService(harness.executor).bind_session_factory(_policy("rate-scoped", resource)).open_session()
        submission = session.submit(
            _chunk(
                session=session,
                context=session.observe(timeout=1.0),
                resource=resource,
                chunk_id="too-fast-for-resource",
                frames=(
                    ControlFrame(0.0, ("joint1",), (0.0,), ("rad",)),
                    ControlFrame(0.01, ("joint1",), (0.1,), ("rad",)),
                ),
            )
        )

        with pytest.raises(UnsupportedControlError, match="50 Hz maximum rate"):
            submission.wait_admitted(timeout=1.0)
        assert submission.wait_result(timeout=1.0).status is ChunkStatus.REJECTED
        assert harness.actuation.frames == []
    finally:
        harness.close()


def test_30hz_capability_rejects_authored_60hz_knots_at_admission() -> None:
    resource = _resource("robots.authored-rate")
    harness = ControlHarness(
        physics_hz=60.0,
        capability_provider=_capability(
            resource,
            {"joint1": frozenset({"rad"})},
            max_command_rate_hz=30.0,
        ),
    )
    try:
        session = (
            ControlService(harness.executor).bind_session_factory(_policy("authored-rate", resource)).open_session()
        )
        submission = session.submit(
            _chunk(
                session=session,
                context=session.observe(timeout=1.0),
                resource=resource,
                chunk_id="authored-60hz-rejected",
                frames=(
                    ControlFrame(0.0, ("joint1",), (0.0,), ("rad",)),
                    ControlFrame(1.0 / 60.0, ("joint1",), (1.0,), ("rad",)),
                ),
                interpolation=InterpolationMode.LINEAR,
            )
        )

        with pytest.raises(UnsupportedControlError, match="30 Hz maximum rate"):
            submission.wait_admitted(timeout=1.0)
        assert submission.wait_result(timeout=1.0).status is ChunkStatus.REJECTED
        assert harness.actuation.frames == []
    finally:
        harness.close()


def test_consecutive_single_frame_chunks_wait_for_resource_rate_boundary() -> None:
    resource = _resource("robots.cross-chunk-rate")
    harness = ControlHarness(
        capability_provider=_capability(
            resource,
            {"joint1": frozenset({"rad"})},
            max_command_rate_hz=50.0,
        )
    )
    try:
        session = ControlService(harness.executor).bind_session_factory(_policy("cross-rate", resource)).open_session()
        harness.runtime.start(timeout=1.0)
        harness.runtime.pause(timeout=1.0)
        first = session.submit(
            _chunk(
                session=session,
                context=session.observe(timeout=1.0),
                resource=resource,
                chunk_id="rate-first",
            )
        )
        first.wait_admitted(timeout=1.0)
        harness.runtime.single_step(timeout=1.0)
        first_result = first.wait_result(timeout=1.0)
        assert first_result.status is ChunkStatus.SUCCEEDED
        assert len(harness.actuation.frames) == 1

        second = session.submit(
            _chunk(
                session=session,
                context=session.observe(timeout=1.0),
                resource=resource,
                chunk_id="rate-second",
            )
        )
        second.wait_admitted(timeout=1.0)
        waiters = harness.executor.arbitration_snapshot.waiters
        assert len(waiters) == 1
        assert waiters[0].waiting_reason == "waiting_for_command_rate_boundary"

        harness.runtime.single_step(timeout=1.0)
        assert not second.execution.done
        assert len(harness.actuation.frames) == 1

        harness.runtime.single_step(timeout=1.0)
        second_result = second.wait_result(timeout=1.0)
        assert second_result.status is ChunkStatus.SUCCEEDED
        assert second_result.started_tick == first_result.finished_tick + 2
        assert len(harness.actuation.frames) == 2

        reset = harness.runtime.reset(timeout=1.0)
        after_reset = session.submit(
            _chunk(
                session=session,
                context=session.observe(timeout=1.0),
                resource=resource,
                chunk_id="rate-after-generation-reset",
            )
        )
        after_reset.wait_admitted(timeout=1.0)
        harness.runtime.single_step(timeout=1.0)
        after_reset_result = after_reset.wait_result(timeout=1.0)
        assert after_reset_result.status is ChunkStatus.SUCCEEDED
        assert after_reset_result.final_observation is not None
        assert after_reset_result.final_observation.generation == reset.generation
        assert len(harness.actuation.frames) == 3
    finally:
        harness.close()


def test_absolute_start_is_not_retimed_to_a_later_command_rate_boundary() -> None:
    resource = _resource("robots.absolute-rate")
    harness = ControlHarness(
        physics_hz=60.0,
        capability_provider=_capability(
            resource,
            {"joint1": frozenset({"rad"})},
            max_command_rate_hz=30.0,
        ),
    )
    try:
        session = (
            ControlService(harness.executor).bind_session_factory(_policy("absolute-rate", resource)).open_session()
        )
        harness.runtime.start(timeout=1.0)
        harness.runtime.pause(timeout=1.0)
        first = session.submit(
            _chunk(
                session=session,
                context=session.observe(timeout=1.0),
                resource=resource,
                chunk_id="absolute-rate-first",
            )
        )
        first.wait_admitted(timeout=1.0)
        harness.runtime.single_step(timeout=1.0)
        first_result = first.wait_result(timeout=1.0)

        absolute_context = session.observe(timeout=1.0)
        absolute = session.submit(
            _chunk(
                session=session,
                context=absolute_context,
                resource=resource,
                chunk_id="absolute-rate-too-soon",
                timing=ChunkTiming(
                    start_mode=ChunkStartMode.ABSOLUTE_SIM_TIME,
                    start_sim_time_s=absolute_context.observation_ref.sim_time_s + 1.0 / 60.0,
                ),
            )
        )
        absolute.wait_admitted(timeout=1.0)
        harness.runtime.single_step(timeout=1.0)
        absolute_result = absolute.wait_result(timeout=1.0)

        assert absolute_result.status is ChunkStatus.FAILED
        assert absolute_result.reason_code == "control.command_rate_exceeded"
        assert absolute_result.started_tick == first_result.finished_tick + 1
        assert len(harness.actuation.frames) == 1
    finally:
        harness.close()


def test_command_rate_wait_does_not_extend_a_chunk_past_its_deadline() -> None:
    resource = _resource("robots.rate-deadline")
    harness = ControlHarness(
        physics_hz=60.0,
        capability_provider=_capability(
            resource,
            {"joint1": frozenset({"rad"})},
            max_command_rate_hz=30.0,
        ),
    )
    try:
        session = (
            ControlService(harness.executor).bind_session_factory(_policy("rate-deadline", resource)).open_session()
        )
        harness.runtime.start(timeout=1.0)
        harness.runtime.pause(timeout=1.0)
        first = session.submit(
            _chunk(
                session=session,
                context=session.observe(timeout=1.0),
                resource=resource,
                chunk_id="rate-deadline-first",
            )
        )
        first.wait_admitted(timeout=1.0)
        harness.runtime.single_step(timeout=1.0)
        first.wait_result(timeout=1.0)

        expiring_context = session.observe(timeout=1.0)
        expiring = session.submit(
            _chunk(
                session=session,
                context=expiring_context,
                resource=resource,
                chunk_id="rate-deadline-expiring",
                timing=ChunkTiming(valid_until_sim_time_s=expiring_context.observation_ref.sim_time_s + 1.0 / 60.0),
            )
        )
        expiring.wait_admitted(timeout=1.0)
        harness.runtime.single_step(timeout=1.0)
        assert not expiring.execution.done
        assert len(harness.actuation.frames) == 1

        harness.runtime.single_step(timeout=1.0)
        expiring_result = expiring.wait_result(timeout=1.0)
        assert expiring_result.status is ChunkStatus.EXPIRED
        assert expiring_result.reason_code == "control.simulation_deadline_expired"
        assert len(harness.actuation.frames) == 1
    finally:
        harness.close()


def test_same_tick_commands_for_one_resource_are_rate_checked_as_one_batch() -> None:
    resource = _resource("robots.same-tick-batch")
    executor = ControlChunkExecutor(
        "same-tick-rate-test",
        controller_registry=default_passthrough_registry(),
        dependency_provider=DependencyProvider(),
    )
    executor._last_command_sim_time_s[resource] = 1.0
    command = AppliedTrackCommand(
        track_id="first",
        resource=resource,
        controller=ControllerId("joint.passthrough@1"),
        command_space=CommandSpaceId("joint.position@1"),
        axes=("joint1",),
        values=(0.0,),
        units=("rad",),
        frame=None,
    )
    state = SimpleNamespace(command_rate_hz={resource: 50.0})

    executor._enforce_command_rate_locked(
        state,  # type: ignore[arg-type]
        (command, replace(command, track_id="second")),
        1.02,
    )

    assert executor._last_command_sim_time_s[resource] == pytest.approx(1.0)


def test_chunk_ids_are_scoped_by_session_for_query_and_cancel() -> None:
    harness = ControlHarness()
    try:
        first_resource = _resource("robots.first")
        second_resource = _resource("robots.second")
        root = ControlService(harness.executor)
        first = root.bind_session_factory(_policy("first", first_resource)).open_session()
        second = root.bind_session_factory(_policy("second", second_resource)).open_session()

        first_submission = first.submit(
            _chunk(
                session=first,
                context=first.observe(timeout=1.0),
                resource=first_resource,
                chunk_id="shared-id",
            )
        )
        second_submission = second.submit(
            _chunk(
                session=second,
                context=second.observe(timeout=1.0),
                resource=second_resource,
                chunk_id="shared-id",
            )
        )
        first_submission.wait_admitted(timeout=1.0)
        second_submission.wait_admitted(timeout=1.0)

        assert first.query("shared-id", timeout=1.0) is first_submission.execution
        assert second.query("shared-id", timeout=1.0) is second_submission.execution
        assert first.cancel("shared-id", timeout=1.0).result(1.0) is True
        assert first_submission.wait_result(timeout=1.0).status is ChunkStatus.CANCELLED
        assert not second_submission.execution.done
        assert second.query("shared-id", timeout=1.0) is second_submission.execution

        assert second.cancel("shared-id", timeout=1.0).result(1.0) is True
        assert second_submission.wait_result(timeout=1.0).status is ChunkStatus.CANCELLED
        assert harness.runtime.state is RuntimeState.READY
    finally:
        harness.close()


def test_accumulate_linear_interpolation_applies_each_tick_and_counts_only_authored_knots() -> None:
    harness = ControlHarness()
    try:
        resource = _resource("robots.interpolated")
        session = ControlService(harness.executor).bind_session_factory(_policy("model", resource)).open_session()
        submission = session.submit(
            _chunk(
                session=session,
                context=session.observe(timeout=1.0),
                resource=resource,
                chunk_id="linear-30hz-on-100hz",
                frames=(
                    ControlFrame(0.0, ("joint1",), (0.0,), ("rad",)),
                    ControlFrame(1.0 / 30.0, ("joint1",), (1.0,), ("rad",)),
                ),
                interpolation=InterpolationMode.LINEAR,
            )
        )
        submission.wait_admitted(timeout=1.0)
        harness.runtime.start(timeout=1.0)
        result = submission.wait_result(timeout=1.0)
        harness.runtime.pause(timeout=1.0)

        assert [frame.apply_tick for frame in harness.actuation.frames] == list(
            range(harness.actuation.frames[0].apply_tick, harness.actuation.frames[0].apply_tick + 5)
        )
        assert [frame.commands[0].values[0] for frame in harness.actuation.frames] == pytest.approx(
            [0.0, 0.3, 0.6, 0.9, 1.0]
        )
        assert result.status is ChunkStatus.SUCCEEDED
        assert result.applied_batches == 5
        assert result.applied_frames == 2
        assert result.track_results[0].applied_batches == 5
        assert result.track_results[0].applied_frames == 2
        assert result.track_results[0].final_frame_index == 1
        assert submission.execution.progress.applied_batches == 5
        assert submission.execution.progress.applied_frames == 2
        assert set(harness.actuation.thread_ids) == {harness.runtime.authority_thread_id}
    finally:
        harness.close()


def test_linear_interpolation_at_physics_rate_does_not_consume_authored_command_rate() -> None:
    resource = _resource("robots.interpolated-rate")
    harness = ControlHarness(
        physics_hz=60.0,
        options=ControlChunkExecutorOptions(rate_policy="exact"),
        capability_provider=_capability(
            resource,
            {"joint1": frozenset({"rad"})},
            max_command_rate_hz=30.0,
        ),
    )
    try:
        session = ControlService(harness.executor).bind_session_factory(_policy("linear-rate", resource)).open_session()
        harness.runtime.start(timeout=1.0)
        harness.runtime.pause(timeout=1.0)
        submission = session.submit(
            _chunk(
                session=session,
                context=session.observe(timeout=1.0),
                resource=resource,
                chunk_id="linear-30hz-on-60hz",
                frames=(
                    ControlFrame(0.0, ("joint1",), (0.0,), ("rad",)),
                    ControlFrame(1.0 / 30.0, ("joint1",), (1.0,), ("rad",)),
                ),
                interpolation=InterpolationMode.LINEAR,
            )
        )
        submission.wait_admitted(timeout=1.0)
        for _ in range(3):
            harness.runtime.single_step(timeout=1.0)
        result = submission.wait_result(timeout=1.0)

        assert result.status is ChunkStatus.SUCCEEDED
        first_apply_tick = harness.actuation.frames[0].apply_tick
        assert [frame.apply_tick for frame in harness.actuation.frames] == [
            first_apply_tick,
            first_apply_tick + 1,
            first_apply_tick + 2,
        ]
        assert [frame.commands[0].values[0] for frame in harness.actuation.frames] == pytest.approx([0.0, 0.5, 1.0])
        assert result.applied_batches == 3
        assert result.applied_frames == 2
        assert result.track_results[0].applied_batches == 3
        assert result.track_results[0].applied_frames == 2

        consecutive = session.submit(
            _chunk(
                session=session,
                context=session.observe(timeout=1.0),
                resource=resource,
                chunk_id="single-frame-after-linear-knot",
            )
        )
        consecutive.wait_admitted(timeout=1.0)
        waiters = harness.executor.arbitration_snapshot.waiters
        assert len(waiters) == 1
        assert waiters[0].waiting_reason == "waiting_for_command_rate_boundary"

        harness.runtime.single_step(timeout=1.0)
        assert not consecutive.execution.done
        assert len(harness.actuation.frames) == 3

        harness.runtime.single_step(timeout=1.0)
        consecutive_result = consecutive.wait_result(timeout=1.0)
        assert consecutive_result.status is ChunkStatus.SUCCEEDED
        assert consecutive_result.started_tick == result.finished_tick + 2
        assert len(harness.actuation.frames) == 4
        assert harness.actuation.frames[-1].apply_tick == harness.actuation.frames[-2].apply_tick + 2
    finally:
        harness.close()


def test_rate_boundary_wait_delays_self_preemption_until_the_first_knot_is_legal() -> None:
    resource = _resource("robots.rate-gated-preemption")
    harness = ControlHarness(
        physics_hz=60.0,
        capability_provider=_capability(
            resource,
            {"joint1": frozenset({"rad"})},
            max_command_rate_hz=30.0,
        ),
    )
    try:
        session = (
            ControlService(harness.executor).bind_session_factory(_policy("rate-preempt", resource)).open_session()
        )
        harness.runtime.start(timeout=1.0)
        harness.runtime.pause(timeout=1.0)
        incumbent = session.submit(
            _chunk(
                session=session,
                context=session.observe(timeout=1.0),
                resource=resource,
                chunk_id="rate-preempt-incumbent",
                frames=(
                    ControlFrame(0.0, ("joint1",), (0.0,), ("rad",)),
                    ControlFrame(1.0 / 30.0, ("joint1",), (2.0,), ("rad",)),
                    ControlFrame(2.0 / 30.0, ("joint1",), (4.0,), ("rad",)),
                ),
                interpolation=InterpolationMode.LINEAR,
            )
        )
        incumbent.wait_admitted(timeout=1.0)
        harness.runtime.single_step(timeout=1.0)

        challenger = session.submit(
            _chunk(
                session=session,
                context=session.observe(timeout=1.0),
                resource=resource,
                chunk_id="rate-preempt-challenger",
                frames=(ControlFrame(0.0, ("joint1",), (9.0,), ("rad",)),),
            )
        )
        challenger.wait_admitted(timeout=1.0)
        waiters = harness.executor.arbitration_snapshot.waiters
        assert len(waiters) == 1
        assert waiters[0].waiting_reason == "waiting_for_command_rate_boundary"

        harness.runtime.single_step(timeout=1.0)
        assert not incumbent.execution.done
        assert not challenger.execution.done
        assert [frame.commands[0].values[0] for frame in harness.actuation.frames] == pytest.approx([0.0, 1.0])

        harness.runtime.single_step(timeout=1.0)
        incumbent_result = incumbent.wait_result(timeout=1.0)
        challenger_result = challenger.wait_result(timeout=1.0)
        assert incumbent_result.status is ChunkStatus.PREEMPTED
        assert challenger_result.status is ChunkStatus.SUCCEEDED
        assert challenger_result.started_tick == incumbent_result.started_tick + 2
        assert [frame.commands[0].values[0] for frame in harness.actuation.frames] == pytest.approx([0.0, 1.0, 9.0])
    finally:
        harness.close()


def test_command_rate_boundaries_are_independent_between_resources() -> None:
    first_resource = _resource("robots.rate-independent-first")
    second_resource = _resource("robots.rate-independent-second")
    harness = ControlHarness(
        physics_hz=60.0,
        capability_provider=MappingCapabilityProvider(
            _resource_capability(
                first_resource,
                {"joint1": frozenset({"rad"})},
                max_command_rate_hz=30.0,
            ),
            _resource_capability(
                second_resource,
                {"joint1": frozenset({"rad"})},
                max_command_rate_hz=30.0,
            ),
        ),
    )
    try:
        service = ControlService(harness.executor)
        first_session = service.bind_session_factory(_policy("rate-first", first_resource)).open_session()
        second_session = service.bind_session_factory(_policy("rate-second", second_resource)).open_session()
        harness.runtime.start(timeout=1.0)
        harness.runtime.pause(timeout=1.0)

        first = first_session.submit(
            _chunk(
                session=first_session,
                context=first_session.observe(timeout=1.0),
                resource=first_resource,
                chunk_id="independent-first",
            )
        )
        first.wait_admitted(timeout=1.0)
        harness.runtime.single_step(timeout=1.0)
        first_result = first.wait_result(timeout=1.0)

        second = second_session.submit(
            _chunk(
                session=second_session,
                context=second_session.observe(timeout=1.0),
                resource=second_resource,
                chunk_id="independent-second",
            )
        )
        second.wait_admitted(timeout=1.0)
        harness.runtime.single_step(timeout=1.0)
        second_result = second.wait_result(timeout=1.0)

        assert first_result.status is ChunkStatus.SUCCEEDED
        assert second_result.status is ChunkStatus.SUCCEEDED
        assert second_result.started_tick == first_result.finished_tick + 1
        assert [frame.apply_tick for frame in harness.actuation.frames] == [
            first_result.finished_tick,
            second_result.finished_tick,
        ]
    finally:
        harness.close()


def test_expected_scope_closed_and_capacity_rejections_do_not_fail_runtime() -> None:
    harness = ControlHarness(options=ControlChunkExecutorOptions(session_capacity=1))
    try:
        allowed = _resource("robots.allowed")
        policy = _policy("bounded", allowed)
        open_outcome = harness.executor.request_open_session(policy).result(1.0)
        handle = open_outcome.result(1.0)

        capacity_outcome = harness.executor.request_open_session(_policy("second", allowed)).result(1.0)
        with pytest.raises(ControlQueueFullError, match="session capacity"):
            capacity_outcome.result(1.0)
        assert capacity_outcome.done
        assert harness.runtime.state is RuntimeState.READY

        context = harness.executor.request_context(handle).result(1.0)
        denied = _resource("robots.denied")
        chunk = ControlChunk(
            run_id=handle.run_id,
            chunk_id="outside-scope",
            session_id=handle.session_id,
            generation=context.generation,
            dependency=context.dependency,
            observation=context.observation_ref,
            tracks=(
                ControlTrack(
                    track_id="denied",
                    resource=denied,
                    controller=ControllerId("joint.passthrough@1"),
                    command_space=CommandSpaceId("joint.position@1"),
                    frames=(ControlFrame(0.0, ("joint1",), (0.0,), ("rad",)),),
                ),
            ),
        )
        execution = ChunkTicket(
            chunk_id=chunk.chunk_id,
            session_id=chunk.session_id,
            generation=chunk.generation,
            planned_frames=chunk.planned_frame_count,
            completion_sink=harness.executor,
        )
        scope_outcome = harness.executor.request_submit(handle, chunk, execution).result(1.0)
        with pytest.raises(ControlSessionError, match="outside session scope"):
            scope_outcome.result(1.0)
        assert scope_outcome.done
        assert execution.result(1.0).status is ChunkStatus.REJECTED
        assert harness.runtime.state is RuntimeState.READY

        close_outcome = harness.executor.request_close_session(handle).result(1.0)
        close_outcome.result(1.0)
        closed_outcome = harness.executor.request_heartbeat(handle).result(1.0)
        with pytest.raises(ControlSessionError, match="closed"):
            closed_outcome.result(1.0)
        assert closed_outcome.done
        assert harness.runtime.state is RuntimeState.READY
        assert harness.runtime.failure is None
    finally:
        harness.close()


def test_closed_session_churn_is_reclaimed_without_losing_live_terminal_tickets() -> None:
    harness = ControlHarness(
        options=ControlChunkExecutorOptions(
            session_capacity=2,
            retained_ticket_capacity=8,
        )
    )
    try:
        primary_resource = _resource("robots.primary")
        root = ControlService(harness.executor)
        primary = root.bind_session_factory(_policy("primary", primary_resource)).open_session()
        submission = primary.submit(
            _chunk(
                session=primary,
                context=primary.observe(timeout=1.0),
                resource=primary_resource,
                chunk_id="retained-terminal",
            )
        )
        submission.wait_admitted(timeout=1.0)
        harness.runtime.start(timeout=1.0)
        terminal = submission.wait_result(timeout=1.0)
        harness.runtime.pause(timeout=1.0)
        assert terminal.status is ChunkStatus.SUCCEEDED

        for index in range(1_000):
            alternate = root.bind_session_factory(
                _policy(f"alternate-{index}", _resource(f"robots.alternate-{index}"))
            ).open_session()
            alternate.close(timeout=1.0)

        final = root.bind_session_factory(_policy("final", _resource("robots.final"))).open_session()

        # Session reclamation must not couple to terminal-ticket retention for
        # another live session, and session identities must never be reused.
        assert primary.query("retained-terminal", timeout=1.0) is submission.execution
        assert primary.query("retained-terminal", timeout=1.0).result(0.0) is terminal
        assert primary.session_id == "session-00000001"
        assert final.session_id == "session-00001002"
        with harness.executor._state_lock:
            assert set(harness.executor._sessions) == {primary.session_id, final.session_id}
            assert len(harness.executor._sessions) <= harness.executor._options.session_capacity

        final.close(timeout=1.0)
        primary.close(timeout=1.0)
        assert harness.runtime.state is RuntimeState.PAUSED
        assert harness.runtime.failure is None
    finally:
        harness.close()


def test_unexpected_authority_bug_fails_runtime_and_closes_executor_and_tickets() -> None:
    harness = ControlHarness()
    try:
        resource = _resource("robots.fatal")
        session = ControlService(harness.executor).bind_session_factory(_policy("fatal", resource)).open_session()
        context = session.observe(timeout=1.0)
        harness.dependency.failure = AssertionError("injected dependency-provider invariant failure")
        submission = session.submit(
            _chunk(
                session=session,
                context=context,
                resource=resource,
                chunk_id="fatal-submit",
            )
        )

        with pytest.raises(ControlServiceError, match="injected dependency-provider") as captured:
            submission.wait_admitted(timeout=1.0)
        assert [(cause.error_type, cause.message) for cause in captured.value.failure.chain] == [
            (
                "RuntimeCommandError",
                "runtime operation 'control.submit_chunk' failed: injected dependency-provider invariant failure",
            ),
            ("AssertionError", "injected dependency-provider invariant failure"),
        ]
        assert captured.value.__cause__ is None
        assert captured.value.__context__ is None
        runtime_snapshot = harness.runtime.wait_until_terminated(timeout=1.0)
        assert runtime_snapshot.state is RuntimeState.FAILED
        assert isinstance(harness.runtime.failure, AssertionError)
        result = submission.wait_result(timeout=1.0)
        assert result.status is ChunkStatus.FAILED
        assert result.reason_code == "control.runtime_closed"

        coordination_thread_id = harness.executor.coordination_thread_id
        assert coordination_thread_id is not None
        _wait_until(lambda: harness.executor.closed)
        _wait_until(
            lambda: (
                not any(
                    thread.ident == coordination_thread_id and thread.is_alive() for thread in threading.enumerate()
                )
            )
        )
        assert not harness.runtime.authority_thread_alive
    finally:
        harness.close()


def test_unknown_precommit_actuation_failure_settles_chunk_and_allows_runtime_close() -> None:
    actuation = PossiblyMutatingActuation()
    harness = ControlHarness(actuation=actuation)
    try:
        resource = _resource("robots.possibly-mutated")
        factory = ControlService(harness.executor).bind_session_factory(_policy("possibly-mutated", resource))
        session = factory.open_session()
        submission = session.submit(
            _chunk(
                session=session,
                context=session.observe(timeout=1.0),
                resource=resource,
                chunk_id="unknown-precommit-failure",
            )
        )
        submission.wait_admitted(timeout=1.0)

        harness.runtime.start(timeout=1.0)
        failed = harness.runtime.wait_until_terminated(timeout=1.0)
        assert failed.state is RuntimeState.FAILED
        assert isinstance(harness.runtime.failure, AuthorityParticipantExecutionError)
        assert str(harness.runtime.failure) == (
            "authority participant 'fastsim.control' failed during before_physics: "
            "unknown failure after possible native mutation"
        )
        assert isinstance(harness.runtime.failure.__cause__, RuntimeError)

        result = submission.wait_result(timeout=1.0)
        assert result.status is ChunkStatus.FAILED
        assert result.reason_code == "control.runtime_failed"
        assert result.started_tick == 1
        assert result.finished_tick == 1
        assert result.applied_batches == 0
        assert result.applied_frames == 0
        assert len(actuation.frames) == 1
        assert harness.executor.active_chunk_count == 0
        assert harness.executor.lease_count == 0

        closed = harness.runtime.close(timeout=1.0)
        assert closed.state is RuntimeState.CLOSED
        _wait_until(lambda: harness.executor.closed)
        assert not harness.runtime.authority_thread_alive
    finally:
        harness.close()


def test_public_control_failure_race_cannot_expose_hostile_native_world() -> None:
    backend = GatedFailingBackend()
    harness = ControlHarness(backend=backend)
    step_errors: list[BaseException] = []
    state_lock_acquired = False
    stepper: threading.Thread | None = None
    try:
        resource = _resource("robots.failure-race")
        bound = ControlService(harness.executor).bind_session_factory(_policy("failure-race", resource))
        session = bound.open_session()
        context = session.observe(timeout=1.0)
        harness.runtime.start(timeout=1.0)
        harness.runtime.pause(timeout=1.0)
        backend.fail_next_step = True

        def fail_native_step() -> None:
            try:
                harness.runtime.single_step(timeout=2.0)
            except BaseException as error:
                step_errors.append(error)

        stepper = threading.Thread(target=fail_native_step, name="tests-hostile-native-step")
        stepper.start()
        assert backend.step_entered.wait(1.0)

        harness.executor._state_lock.acquire()
        state_lock_acquired = True
        backend.step_release.set()
        _wait_until(lambda: harness.runtime.state is RuntimeState.FAILED)

        submission = session.submit(
            _chunk(
                session=session,
                context=context,
                resource=resource,
                chunk_id="submit-during-runtime-failure",
            )
        )
        with pytest.raises(ControlServiceError, match="runtime is failed") as captured:
            submission.wait_admitted(timeout=1.0)
        failure = captured.value
        assert failure.__cause__ is None
        assert failure.__context__ is None
        assert [cause.error_type for cause in failure.failure.chain] == [
            "RuntimeFailedError",
            "HostileNativeStepError",
        ]
        assert failure.failure.chain[-1].message == "race hostile step"
        assert all(not hasattr(cause, "world") for cause in failure.failure.chain)
        assert not hasattr(failure.failure, "world")
        harness.executor._state_lock.release()
        state_lock_acquired = False
        stepper.join(2.0)
        assert not stepper.is_alive()
        assert len(step_errors) == 1
        result = submission.wait_result(timeout=1.0)
        assert result.status is ChunkStatus.REJECTED
        assert result.reason_code == "control.authority_submission_failed"
        assert result.diagnostics == {
            "error_type": "RuntimeFailedError",
            "message": "runtime is failed",
        }
    finally:
        if state_lock_acquired:
            harness.executor._state_lock.release()
        backend.step_release.set()
        if stepper is not None:
            stepper.join(2.0)
        harness.close()
        assert not harness.runtime.authority_thread_alive


def test_cancelled_open_is_reclaimed_after_caller_event_loop_exits() -> None:
    harness = ControlHarness()
    coordinator_release = threading.Event()
    try:
        submit_authority = harness.executor._submitter
        assert submit_authority is not None
        reclaim_attempts: list[int] = []

        def fail_first_reclaim(command, **kwargs):
            if command.operation == "control.reclaim_abandoned_session":
                reclaim_attempts.append(len(reclaim_attempts) + 1)
                if len(reclaim_attempts) == 1:
                    raise RuntimeError("transient abandoned-session submission failure")
            return submit_authority(command, **kwargs)

        harness.executor._submitter = fail_first_reclaim
        coordinator_entered = threading.Event()

        def block_coordination() -> None:
            coordinator_entered.set()
            if not coordinator_release.wait(1.0):
                raise TimeoutError("test did not release coordination loop")

        blocker = harness.executor._enqueue("tests.block_coordination", block_coordination)
        assert coordinator_entered.wait(1.0)
        resource = _resource("robots.abandoned-open")
        bound = ControlService(harness.executor).bind_session_factory(_policy("abandoned-open", resource))

        async def cancel_and_exit_loop() -> None:
            waiter = asyncio.create_task(bound.open_session_async())
            await asyncio.sleep(0)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter

        asyncio.run(cancel_and_exit_loop())
        assert harness.executor.live_session_count == 0
        coordinator_release.set()
        blocker.result(1.0)
        _wait_until(
            lambda: (
                harness.executor.live_session_count == 0
                and harness.executor.pending_abandoned_session_count == 0
                and len(reclaim_attempts) == 2
                and sum(event.kind.value == "session_opened" for event in harness.executor.events) == 1
                and sum(event.kind.value == "session_closed" for event in harness.executor.events) == 1
            )
        )
    finally:
        coordinator_release.set()
        harness.close()


def test_runtime_close_fails_pending_authority_watches_and_execution_ticket() -> None:
    harness = ControlHarness()
    close_errors: list[BaseException] = []
    release = threading.Event()
    try:
        resource = _resource("robots.pending")
        session = ControlService(harness.executor).bind_session_factory(_policy("pending", resource)).open_session()
        context = session.observe(timeout=1.0)

        entered = threading.Event()
        blocking_ticket = harness.runtime.submit_authority(BlockingAuthorityCommand(entered, release))
        assert entered.wait(1.0)

        submission = session.submit(
            _chunk(
                session=session,
                context=context,
                resource=resource,
                chunk_id="pending-during-close",
            )
        )
        admission_outcome = submission.admission.result(1.0)
        heartbeat_outcome = session.heartbeat(timeout=1.0)
        assert not admission_outcome.done
        assert not heartbeat_outcome.done

        def close_runtime() -> None:
            try:
                harness.runtime.close(timeout=1.0)
            except BaseException as error:
                close_errors.append(error)

        closer = threading.Thread(target=close_runtime, name="tests-runtime-closer")
        closer.start()
        _wait_until(lambda: harness.runtime.terminal_operation == "close")
        release.set()
        closer.join(1.0)
        assert not closer.is_alive()
        assert close_errors == []
        blocking_ticket.result(1.0)

        with pytest.raises((ControlRuntimeClosedError, ControlServiceError)):
            admission_outcome.result(1.0)
        with pytest.raises((ControlRuntimeClosedError, ControlServiceError)):
            heartbeat_outcome.result(1.0)
        result = submission.wait_result(timeout=1.0)
        assert result.status is ChunkStatus.FAILED
        assert result.reason_code == "control.runtime_closed"
        _wait_until(lambda: harness.executor.closed)
        assert harness.runtime.state is RuntimeState.CLOSED
        assert not harness.runtime.authority_thread_alive
    finally:
        release.set()
        harness.close()


def test_completion_queue_saturation_dispatches_once_without_blocking_authority() -> None:
    harness = ControlHarness(
        options=ControlChunkExecutorOptions(
            chunk_capacity=1,
            completion_capacity=1,
            retained_ticket_capacity=8,
            lease_history_capacity=8,
        )
    )
    release_first_callback = threading.Event()
    try:
        callback_started = threading.Event()
        callback_lock = threading.Lock()
        callback_ids: list[str] = []
        callback_thread_ids: list[int] = []

        def record_callback(ticket: ChunkTicket) -> None:
            with callback_lock:
                callback_ids.append(ticket.chunk_id)
                callback_thread_ids.append(threading.get_ident())

        first = ChunkTicket(
            chunk_id="callback-0",
            session_id="session-callbacks",
            generation=1,
            planned_frames=1,
            completion_sink=harness.executor,
        )

        def blocking_callback(ticket: ChunkTicket) -> None:
            record_callback(ticket)
            callback_started.set()
            if not release_first_callback.wait(1.0):
                raise TimeoutError("test did not release completion callback")

        first.add_done_callback(blocking_callback)
        assert first._finish(_successful_result(first))
        assert callback_started.wait(1.0)

        overflow_tickets = tuple(
            ChunkTicket(
                chunk_id=f"callback-{index}",
                session_id="session-callbacks",
                generation=1,
                planned_frames=1,
                completion_sink=harness.executor,
            )
            for index in range(1, 9)
        )
        for ticket in overflow_tickets:
            ticket.add_done_callback(record_callback)

        finish_command = FinishTicketsAuthorityCommand(overflow_tickets)
        authority_ticket = harness.runtime.submit_authority(finish_command)
        authority_ticket.result(0.5)
        assert not release_first_callback.is_set()
        assert finish_command.executed_thread_id == harness.runtime.authority_thread_id
        assert harness.runtime.state is RuntimeState.READY

        release_first_callback.set()
        _wait_until(lambda: len(callback_ids) == 9)
        assert sorted(callback_ids) == [f"callback-{index}" for index in range(9)]
        assert len(set(callback_ids)) == 9
        assert set(callback_thread_ids) == {harness.executor.coordination_thread_id}
        assert set(callback_thread_ids) != {harness.runtime.authority_thread_id}
    finally:
        release_first_callback.set()
        harness.close()


def test_reset_reclaims_active_lease_and_session_continues_in_new_generation() -> None:
    harness = ControlHarness()
    try:
        resource = _resource("articulations.long_lived", "hinge")
        session = ControlService(harness.executor).bind_session_factory(_policy("lifecycle", resource)).open_session()
        first_context = session.observe(timeout=1.0)
        old_submission = session.submit(
            _chunk(
                session=session,
                context=first_context,
                resource=resource,
                chunk_id="before-reset",
                frames=(
                    ControlFrame(0.0, ("hinge",), (0.0,), ("rad",)),
                    ControlFrame(10.0, ("hinge",), (1.0,), ("rad",)),
                ),
            )
        )
        old_submission.wait_admitted(timeout=1.0)
        harness.runtime.start(timeout=1.0)
        _wait_until(lambda: harness.executor.active_chunk_count == 1)
        harness.runtime.pause(timeout=1.0)

        granted = harness.executor.leases
        assert len(granted) == 1
        assert granted[0].status is LeaseStatus.GRANTED
        assert granted[0].generation == first_context.generation
        old_lease_id = granted[0].lease_id

        reset_snapshot = harness.runtime.reset(timeout=1.0)
        assert reset_snapshot.state is RuntimeState.PAUSED
        assert reset_snapshot.generation == first_context.generation + 1
        old_result = old_submission.wait_result(timeout=1.0)
        assert old_result.status is ChunkStatus.GENERATION_CHANGED
        assert old_result.reason_code == "control.generation_changed"
        assert harness.executor.active_chunk_count == 0
        assert harness.executor.lease_count == 0
        reclaimed = {lease.lease_id: lease for lease in harness.executor.leases}[old_lease_id]
        assert reclaimed.status is LeaseStatus.RECLAIMED
        assert reclaimed.ended_tick is not None

        new_context = session.observe(timeout=1.0)
        assert new_context.generation == reset_snapshot.generation
        new_submission = session.submit(
            _chunk(
                session=session,
                context=new_context,
                resource=resource,
                chunk_id="after-reset",
            )
        )
        new_submission.wait_admitted(timeout=1.0)
        harness.runtime.single_step(timeout=1.0)
        new_result = new_submission.wait_result(timeout=1.0)
        assert new_result.status is ChunkStatus.SUCCEEDED
        assert new_result.final_observation is not None
        assert new_result.final_observation.generation == reset_snapshot.generation
        assert harness.executor.lease_count == 0
        terminal_leases = {lease.chunk_id: lease for lease in harness.executor.leases}
        assert terminal_leases["before-reset"].status is LeaseStatus.RECLAIMED
        assert terminal_leases["after-reset"].status is LeaseStatus.RELEASED
        assert terminal_leases["before-reset"].event_sequence < terminal_leases["after-reset"].event_sequence
    finally:
        harness.close()


class LivenessClock:
    def __init__(self) -> None:
        self.now_ns = 1_000_000_000

    def __call__(self) -> int:
        return self.now_ns


def _liveness_events(harness: ControlHarness):
    return [
        event for event in harness.runtime.event_history
        if event.details.get("operation") == "control.expire_liveness"
    ]


def _poll_liveness(harness: ControlHarness, count: int = 1) -> None:
    for _ in range(count):
        harness.executor._enqueue("tests.poll_liveness", harness.executor._submit_liveness_scan).result(1.0)
        ticket = harness.executor._liveness_ticket
        if ticket is not None:
            ticket.result(1.0)


def _assert_expired_session_cleanup(harness: ControlHarness, handle) -> None:
    # Expiry is proved by the public audit event; a close request alone could
    # initiate fresh cleanup and hide a missing deadline action.
    assert any(
        event.kind.value == "session_closed"
        and event.session_id == handle.session_id
        and event.details.get("reason") == "heartbeat_expired"
        for event in harness.executor.events
    )
    cleanup = harness.executor.request_close_session(handle).result(1.0)
    assert cleanup.result(1.0) is None
    assert cleanup.done


@pytest.mark.parametrize("session_kind", ["none", "unlimited", "future_heartbeat", "lease_without_chunk"])
def test_liveness_poll_without_due_work_has_no_runtime_records(session_kind: str) -> None:
    clock = LivenessClock()
    sequencer = RecordingSequencer()
    harness = ControlHarness(monotonic_ns=clock, record_sequence_allocator=sequencer.allocate)
    try:
        if session_kind != "none":
            policy = _policy("idle-poll", _resource("robots.idle"))
            if session_kind == "future_heartbeat":
                policy = replace(policy, heartbeat_timeout_wall_s=10.0)
            elif session_kind == "lease_without_chunk":
                policy = replace(policy, lease_timeout_wall_s=0.1)
            harness.executor.request_open_session(policy).result(1.0).result(1.0)
        for _ in range(100):
            clock.now_ns += 10_000_000
            _poll_liveness(harness)
        assert _liveness_events(harness) == []
        assert harness.runtime.snapshot.tick == 0
        sequences = [event.record_sequence for event in harness.runtime.event_history]
        assert sequences == list(range(1, sequencer.last_sequence + 1))
    finally:
        harness.close()


@pytest.mark.parametrize("paused", [False, True])
def test_liveness_heartbeat_renewal_and_expiry_without_physics(paused: bool) -> None:
    clock = LivenessClock()
    harness = ControlHarness(monotonic_ns=clock, start_paused=paused)
    try:
        if paused:
            harness.runtime.start(1.0)
        policy = replace(_policy("heartbeat", _resource("robots.heartbeat")), heartbeat_timeout_wall_s=1.0)
        handle = harness.executor.request_open_session(policy).result(1.0).result(1.0)
        clock.now_ns += 500_000_000
        harness.executor.request_heartbeat(handle).result(1.0).result(1.0)
        clock.now_ns += 500_000_000  # Original deadline; renewal moved it forward.
        _poll_liveness(harness, 20)
        assert ControlSession(harness.executor, handle).observe(1.0).generation == 1
        assert _liveness_events(harness) == []
        clock.now_ns += 500_000_000  # Renewed deadline is inclusive.
        _poll_liveness(harness)
        _assert_expired_session_cleanup(harness, handle)
        assert [event.kind.value for event in _liveness_events(harness)] == [
            "command_accepted", "command_started", "command_terminated",
        ]
        _poll_liveness(harness, 100)
        assert len(_liveness_events(harness)) == 3
        assert harness.runtime.snapshot.tick == 0
        assert harness.runtime.state is (RuntimeState.PAUSED if paused else RuntimeState.READY)
        assert harness.runtime.failure is None
    finally:
        harness.close()


def test_liveness_lease_expires_at_wall_deadline_while_paused_and_drains_once() -> None:
    clock = LivenessClock()
    harness = ControlHarness(monotonic_ns=clock, start_paused=True)
    try:
        harness.runtime.start(1.0)
        resource = _resource("robots.leased")
        policy = replace(_policy("leased", resource), lease_timeout_wall_s=1.0)
        session = ControlService(harness.executor).bind_session_factory(policy).open_session()
        submission = session.submit(_chunk(
            session=session, context=session.observe(1.0), resource=resource, chunk_id="leased-long",
            frames=(ControlFrame(0.0, ("joint1",), (0.0,), ("rad",)),
                    ControlFrame(100.0, ("joint1",), (1.0,), ("rad",))),
        ))
        submission.wait_admitted(1.0)
        harness.runtime.single_step(1.0)
        assert harness.runtime.state is RuntimeState.PAUSED
        assert harness.executor.lease_count == 1
        tick = harness.runtime.snapshot.tick
        clock.now_ns += 999_999_999
        _poll_liveness(harness, 20)
        assert _liveness_events(harness) == []
        clock.now_ns += 1
        _poll_liveness(harness)
        result = submission.wait_result(1.0)
        assert result.status is ChunkStatus.EXPIRED
        assert result.reason_code == "control.lease_expired"
        assert harness.executor.lease_count == 0
        assert len(harness.actuation.terminals) == 1
        _poll_liveness(harness, 100)
        assert len(_liveness_events(harness)) == 3
        assert harness.runtime.snapshot.tick == tick
        assert harness.runtime.failure is None
    finally:
        harness.close()


def test_liveness_pending_scan_is_deduplicated_and_rechecks_heartbeat_on_authority() -> None:
    clock = LivenessClock()
    harness = ControlHarness(monotonic_ns=clock)
    entered = threading.Event()
    release = threading.Event()
    try:
        policy = replace(_policy("renew-race", _resource("robots.renew")), heartbeat_timeout_wall_s=1.0)
        handle = harness.executor.request_open_session(policy).result(1.0).result(1.0)
        clock.now_ns += 500_000_000
        blocker = harness.runtime.submit_authority(BlockingAuthorityCommand(entered, release))
        assert entered.wait(1.0)
        # The renewal is accepted before the expiry scan, but neither can run yet.
        renewal = harness.executor.request_heartbeat(handle).result(1.0)
        clock.now_ns += 500_000_000
        for _ in range(25):
            harness.executor._enqueue("tests.poll_liveness", harness.executor._submit_liveness_scan).result(1.0)
        assert [event.kind.value for event in _liveness_events(harness)] == ["command_accepted"]
        release.set()
        blocker.result(1.0)
        renewal.result(1.0)
        harness.executor._liveness_ticket.result(1.0)
        assert ControlSession(harness.executor, handle).observe(1.0).generation == 1
        assert len(_liveness_events(harness)) == 3
        # The old deadline is no longer actionable after the in-flight renewal.
        _poll_liveness(harness, 25)
        assert len(_liveness_events(harness)) == 3
        clock.now_ns += 1_000_000_000
        _poll_liveness(harness)
        _assert_expired_session_cleanup(harness, handle)
        assert len(_liveness_events(harness)) == 6
        assert harness.runtime.failure is None
    finally:
        release.set()
        harness.close()
