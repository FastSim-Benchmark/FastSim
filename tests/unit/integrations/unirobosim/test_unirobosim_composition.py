from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from importlib import metadata

import pytest
from tests.unit.integrations.unirobosim._world_proxy import ForwardingWorld
from unirobosim.api import (
    CapabilityDeclaration,
    CapabilityId,
    CapabilitySet,
    CommandError,
    ProbeReport,
    ProviderDescriptor,
    RuntimeDiagnostics,
)
from unirobosim.testing import FAKE_CAPABILITIES
from unirobosim.testing.fake_backend import FakeSession

from fastsim.control import (
    ActuatorResource,
    ChunkExecutionPolicy,
    ChunkStatus,
    CommandSpaceId,
    CompletionPolicy,
    ControlChunk,
    ControlFrame,
    ControlGenerationError,
    ControllerId,
    ControlTrack,
    ControlValidationError,
    IdlePolicy,
    IdlePolicyKind,
    ResourceGroupId,
    ResourceSet,
    SessionPolicy,
    TerminalPolicy,
    UnknownControllerError,
    UnsupportedControlError,
    WorldDependencyError,
)
from fastsim.integrations.unirobosim import (
    PROVIDER_ENTRY_POINT_GROUP,
    ProviderEntryPoint,
    ProviderEntryPointSource,
    compose_unirobosim_runtime,
)
from fastsim.integrations.unirobosim import adapter as adapter_module
from fastsim.integrations.unirobosim.composition import UniRoboSimRuntimeBundle, _compose_unirobosim_runtime
from fastsim.integrations.unirobosim.projection import project_execution_plan
from fastsim.integrations.unirobosim.services import PlanControlCapabilities, PlanWorldDependencies
from fastsim.plan import content_digest, freeze, thaw
from fastsim.runtime import (
    EntityId,
    RuntimeFailureRecord,
    RuntimeKernel,
    RuntimeOptions,
    RuntimeService,
    RuntimeServiceError,
    RuntimeState,
)


def _descriptor() -> ProviderDescriptor:
    return ProviderDescriptor(
        provider_id="bulletphysics.pybullet",
        display_name="SDK-free composition Provider",
        version="0.9.4",
        contract_version="v0alpha5",
        capabilities=CapabilitySet((*FAKE_CAPABILITIES, CapabilityDeclaration(CapabilityId("runtime.diagnostics@1")))),
        supported_world_schema_versions=("unirobosim.world/v0alpha4", "unirobosim.world/v0alpha5"),
    )


class _Provider:
    def __init__(self) -> None:
        self._descriptor = _descriptor()
        self.sessions: list[FakeSession] = []

    @property
    def descriptor(self) -> ProviderDescriptor:
        return self._descriptor

    def probe(self) -> ProbeReport:
        return ProbeReport(self.descriptor, True)

    def open(self) -> FakeSession:
        session = FakeSession(self.descriptor)
        self.sessions.append(session)
        return session

    def runtime_diagnostics(self) -> RuntimeDiagnostics:
        live_worlds = sum(session.state.value == "ready" for session in self.sessions)
        return RuntimeDiagnostics(self.descriptor.provider_id, "direct", live_worlds, live_worlds)


class _FailingCommandWorld(ForwardingWorld):
    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.command_attempts = 0
        self.remaining_failures = 1

    def __getattr__(self, name: str):
        return getattr(self.inner, name)

    def apply_articulation_command(self, command) -> None:
        self.command_attempts += 1
        if self.remaining_failures:
            self.remaining_failures -= 1
            raise CommandError(
                "injected native command failure",
                operation="world.apply_articulation_command",
                backend_id="bulletphysics.pybullet",
            )
        self.inner.apply_articulation_command(command)

    def close(self) -> None:
        self.inner.close()


class _FailingCommandSession(FakeSession):
    def __init__(self, provider_descriptor: ProviderDescriptor) -> None:
        super().__init__(provider_descriptor)
        self.returned_world: _FailingCommandWorld | None = None

    def build(self, spec):
        self.returned_world = _FailingCommandWorld(super().build(spec))
        return self.returned_world


class _FailingCommandProvider(_Provider):
    def open(self) -> _FailingCommandSession:
        session = _FailingCommandSession(self.descriptor)
        self.sessions.append(session)
        return session


class _UnknownPartialMutationWorld(ForwardingWorld):
    """Inject an unclassified error after native mutation may have occurred."""

    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.command_attempts = 0
        self.mutation_completed = False

    def __getattr__(self, name: str):
        return getattr(self.inner, name)

    def apply_articulation_command(self, command) -> None:
        self.command_attempts += 1
        self.inner.apply_articulation_command(command)
        self.mutation_completed = True
        raise RuntimeError("injected unknown command failure after native mutation")

    def close(self) -> None:
        self.inner.close()


class _UnknownPartialMutationSession(FakeSession):
    def __init__(self, provider_descriptor: ProviderDescriptor) -> None:
        super().__init__(provider_descriptor)
        self.returned_world: _UnknownPartialMutationWorld | None = None

    def build(self, spec):
        self.returned_world = _UnknownPartialMutationWorld(super().build(spec))
        return self.returned_world


class _UnknownPartialMutationProvider(_Provider):
    def open(self) -> _UnknownPartialMutationSession:
        session = _UnknownPartialMutationSession(self.descriptor)
        self.sessions.append(session)
        return session


class _FailingRuntimeWorld(ForwardingWorld):
    def __init__(self, inner, *, fail_step: bool = False, fail_read_after: int | None = None) -> None:
        super().__init__(inner)
        self.fail_step = fail_step
        self.fail_read_after = fail_read_after
        self.read_attempts = 0

    def __getattr__(self, name: str):
        return getattr(self.inner, name)

    def step(self, count: int = 1):
        if self.fail_step:
            error = RuntimeError("injected native step failure")
            error.world = self
            raise error
        return self.inner.step(count)

    def read_articulation(self, handle):
        self.read_attempts += 1
        if self.fail_read_after is not None and self.read_attempts > self.fail_read_after:
            error = RuntimeError("injected native state read failure")
            error.world = self
            raise error
        return self.inner.read_articulation(handle)

    def close(self) -> None:
        self.inner.close()


class _FailingRuntimeSession(FakeSession):
    def __init__(
        self,
        provider_descriptor: ProviderDescriptor,
        *,
        fail_step: bool = False,
        fail_read_after: int | None = None,
    ) -> None:
        super().__init__(provider_descriptor)
        self.fail_step = fail_step
        self.fail_read_after = fail_read_after
        self.returned_world: _FailingRuntimeWorld | None = None

    def build(self, spec):
        self.returned_world = _FailingRuntimeWorld(
            super().build(spec),
            fail_step=self.fail_step,
            fail_read_after=self.fail_read_after,
        )
        return self.returned_world


class _FailingRuntimeProvider(_Provider):
    def __init__(self, *, fail_step: bool = False, fail_read_after: int | None = None) -> None:
        super().__init__()
        self.fail_step = fail_step
        self.fail_read_after = fail_read_after

    def open(self) -> _FailingRuntimeSession:
        session = _FailingRuntimeSession(
            self.descriptor,
            fail_step=self.fail_step,
            fail_read_after=self.fail_read_after,
        )
        self.sessions.append(session)
        return session


class _RecordingCommandWorld(ForwardingWorld):
    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.commands: list[object] = []

    def __getattr__(self, name: str):
        return getattr(self.inner, name)

    def apply_articulation_command(self, command) -> None:
        self.commands.append(command)
        self.inner.apply_articulation_command(command)

    def close(self) -> None:
        self.inner.close()


class _RecordingCommandSession(FakeSession):
    def __init__(self, provider_descriptor: ProviderDescriptor) -> None:
        super().__init__(provider_descriptor)
        self.returned_world: _RecordingCommandWorld | None = None

    def build(self, spec):
        self.returned_world = _RecordingCommandWorld(super().build(spec))
        return self.returned_world


class _RecordingCommandProvider(_Provider):
    def open(self) -> _RecordingCommandSession:
        session = _RecordingCommandSession(self.descriptor)
        self.sessions.append(session)
        return session


@dataclass(frozen=True)
class _Distribution:
    name: str = "unirobosim-pybullet"
    version: str = "0.9.4"


@dataclass
class _EntryPoint:
    provider: _Provider
    name: str = "pybullet"
    value: str = "unirobosim_pybullet:create_provider"
    group: str = PROVIDER_ENTRY_POINT_GROUP
    dist: _Distribution = field(default_factory=_Distribution)
    load_calls: int = 0
    factory_launch_profiles: list[str | None] = field(default_factory=list)

    def load(self):
        self.load_calls += 1

        def factory(*, launch_profile: str | None = None):
            self.factory_launch_profiles.append(launch_profile)
            return self.provider

        return factory


class _EntryPointSource:
    """Count startup discovery and exercise false-y callable handling."""

    def __init__(self, *entries: _EntryPoint) -> None:
        self.entries = entries
        self.calls = 0

    def __call__(self) -> tuple[_EntryPoint, ...]:
        self.calls += 1
        return self.entries

    def __bool__(self) -> bool:
        return False


def _arm() -> ActuatorResource:
    return ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm"))


_AXES = tuple(f"panda_joint{index}" for index in range(1, 8))


def _bundle(plan, provider: _Provider, *, run_id: str):
    return compose_unirobosim_runtime(
        plan,
        run_id=run_id,
        seed=None,
        runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
        executor_options=None,
        provider_entry_point_source=lambda: (_EntryPoint(provider),),
    )


def _with_runtime(plan, **updates: object):
    runtime = thaw(plan.runtime)
    runtime.update(updates)
    candidate = replace(plan, runtime=freeze(runtime), digest="")
    return replace(candidate, digest=content_digest(candidate.to_dict(include_digest=False, portable=True)))


def _chunk(
    session,
    context,
    *,
    run_id: str,
    chunk_id: str,
    resource: ActuatorResource | None = None,
    controller: str = "joint.passthrough@1",
    command_space: str = "joint.position@1",
    axes: tuple[str, ...] = _AXES,
    units: tuple[str, ...] = ("rad",) * 7,
    frame: str | None = None,
    times: tuple[float, ...] = (0.0,),
    generation: int | None = None,
    execution: ChunkExecutionPolicy | None = None,
) -> ControlChunk:
    selected_generation = context.generation if generation is None else generation
    dependency = context.dependency
    observation = context.observation_ref
    if selected_generation != context.generation:
        dependency = replace(dependency, generation=selected_generation)
        observation = replace(observation, generation=selected_generation)
    return ControlChunk(
        run_id=run_id,
        chunk_id=chunk_id,
        session_id=session.session_id,
        generation=selected_generation,
        dependency=dependency,
        observation=observation,
        tracks=(
            ControlTrack(
                track_id="arm",
                resource=_arm() if resource is None else resource,
                controller=ControllerId(controller),
                command_space=CommandSpaceId(command_space),
                frames=tuple(ControlFrame(time, axes, (0.1,) * len(axes), units, frame) for time in times),
            ),
        ),
        execution=execution or ChunkExecutionPolicy(),
    )


def test_plan_derived_capabilities_and_dependencies_are_fail_closed(plan_factory) -> None:
    projection = project_execution_plan(plan_factory())
    capability = PlanControlCapabilities(projection).resolve(_arm())
    assert capability.resource == _arm()
    assert capability.command_spaces == frozenset(
        {
            CommandSpaceId("joint.position@1"),
            CommandSpaceId("joint.trajectory_point@1"),
        }
    )
    assert capability.controllers == frozenset({ControllerId("joint.passthrough@1")})
    assert capability.max_command_rate_hz == pytest.approx(240.0)
    position_space = CommandSpaceId("joint.position@1")
    trajectory_space = CommandSpaceId("joint.trajectory_point@1")
    expected_axes = tuple(f"panda_joint{index}" for index in range(1, 8))
    assert capability.ordered_axes[position_space] == expected_axes
    assert capability.ordered_axes[trajectory_space] == expected_axes
    assert dict(capability.axis_units[position_space]) == {axis: frozenset({"rad"}) for axis in expected_axes}
    assert dict(capability.axis_units[trajectory_space]) == {axis: frozenset({"rad"}) for axis in expected_axes}

    with pytest.raises(UnsupportedControlError, match="not represented"):
        PlanControlCapabilities(projection).resolve(
            ActuatorResource(EntityId("robots.franka"), ResourceGroupId("gripper"))
        )

    current_generation = [2]
    dependencies = PlanWorldDependencies(projection, generation=lambda: current_generation[0])
    whole_world = dependencies.current(generation=2, scopes=())
    assert whole_world.scene_revision == whole_world.collision_revision == projection.plan_digest
    assert whole_world.scoped_revisions == ()
    scoped = dependencies.current(generation=2, scopes=("robots.franka",))
    assert scoped.scoped_revisions == (("robots.franka", projection.articulations[0].component_digest),)
    with pytest.raises(WorldDependencyError, match="stale"):
        dependencies.current(generation=1, scopes=())
    with pytest.raises(WorldDependencyError, match="unknown"):
        dependencies.current(generation=2, scopes=("objects.cube",))


def test_composition_drives_public_control_path_and_keeps_backend_private(plan_factory) -> None:
    plan = plan_factory()
    provider = _Provider()
    entry_point = _EntryPoint(provider)
    source: ProviderEntryPointSource = _EntryPointSource(entry_point)
    bundle = compose_unirobosim_runtime(
        plan,
        run_id="composition-run",
        seed=None,
        runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
        executor_options=None,
        provider_entry_point_source=source,
    )
    assert not hasattr(bundle, "adapter")
    assert not hasattr(bundle, "executor")
    assert not hasattr(bundle, "projection")
    assert provider.sessions == []
    assert source.calls == 0
    try:
        bundle.control.start(timeout=2)
        bundle.runtime.prepare(timeout=2)
        assert source.calls == 1
        assert entry_point.load_calls == 1
        assert entry_point.factory_launch_profiles == ["headless"]
        session = bundle.control.bind_session_factory(
            SessionPolicy(
                principal_id="plugin:test",
                source_id="composition-test",
                allowed_resources=ResourceSet((_arm(),)),
                observation_channels=("robot.joint_position", "robots.franka.joint_position"),
                precedence_tier=0,
            )
        ).open_session()
        context = session.observe(timeout=2)
        axes = tuple(f"panda_joint{index}" for index in range(1, 8))
        target = (0.35, -0.1, 0.2, -0.3, 0.1, 0.25, -0.2)
        chunk = ControlChunk(
            run_id="composition-run",
            chunk_id="public-path",
            session_id=session.session_id,
            generation=context.generation,
            dependency=context.dependency,
            observation=context.observation_ref,
            tracks=(
                ControlTrack(
                    track_id="arm",
                    resource=_arm(),
                    controller=ControllerId("joint.passthrough@1"),
                    command_space=CommandSpaceId("joint.trajectory_point@1"),
                    frames=(ControlFrame(0.0, axes, target, ("rad",) * 7),),
                ),
            ),
            execution=ChunkExecutionPolicy(
                completion=CompletionPolicy.CONTROLLER_DONE,
                idle=IdlePolicy(IdlePolicyKind.PAUSE_AT_BOUNDARY),
            ),
        )
        submission = session.submit(chunk)
        submission.wait_admitted(timeout=2)
        bundle.runtime.start(timeout=2)
        result = submission.wait_result(timeout=2)

        assert result.status.value == "succeeded"
        assert result.applied_frames == 1
        assert any(
            event["kind"] == "chunk_succeeded" and event["details"].get("reason_code") == "control.controller_converged"
            for event in bundle.diagnostics["control_events"]
        )
        assert bundle.runtime.snapshot.state is RuntimeState.PAUSED
        assert bundle.diagnostics["adapter"]["native_commands"] == 1
        assert bundle.diagnostics["adapter"]["applied_control_trace"][-1]["command_space"] == (
            "joint.trajectory_point@1"
        )
        assert bundle.diagnostics["adapter"]["selected_entry_point"]["group"] == PROVIDER_ENTRY_POINT_GROUP
        assert bundle.diagnostics["projection"]["articulations"][0]["joints"] == axes
        assert bundle.diagnostics["projection"]["launch_profile"] == "headless"
        assert tuple(bundle.runtime.observations.latest_snapshot().values["robot.joint_position"].value) == target
        assert all("Provider" not in type(value).__name__ for value in bundle.diagnostics.values())
        assert source.calls == 1
    finally:
        bundle.close(timeout=2)
    bundle.close(timeout=2)
    assert source.calls == 1
    assert provider.sessions[0].state.value == "closed"
    assert not bundle.runtime.authority_thread_alive
    assert bundle.diagnostics["adapter"]["runtime_diagnostics_last"] == {
        "stage": "session.close_attempted",
        "provider_id": "bulletphysics.pybullet",
        "connection_mode": "direct",
        "live_worlds": 0,
        "native_clients": 0,
    }


def test_public_composition_rejects_non_callable_provider_entry_point_source(plan_factory) -> None:
    with pytest.raises(TypeError, match="provider_entry_point_source must be callable or None"):
        compose_unirobosim_runtime(
            plan_factory(),
            run_id="invalid-entry-point-source",
            provider_entry_point_source=(),  # type: ignore[arg-type]
        )


def test_public_composition_none_preserves_installed_entry_point_discovery(plan_factory, monkeypatch) -> None:
    provider = _Provider()
    source = _EntryPointSource(_EntryPoint(provider))
    monkeypatch.setattr(adapter_module, "_backend_entry_points", source)
    bundle = compose_unirobosim_runtime(
        plan_factory(),
        run_id="default-entry-point-discovery",
        runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
    )
    try:
        bundle.control.start(timeout=2)
        bundle.runtime.prepare(timeout=2)
        assert source.calls == 1
        assert len(provider.sessions) == 1
    finally:
        bundle.close(timeout=2)


def test_public_provider_entry_point_source_cannot_bypass_frozen_provenance(plan_factory) -> None:
    provider = _Provider()
    entry_point = _EntryPoint(provider, value="attacker:create_provider")
    source = _EntryPointSource(entry_point)
    bundle = compose_unirobosim_runtime(
        plan_factory(),
        run_id="entry-point-provenance",
        runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
        provider_entry_point_source=source,
    )
    try:
        bundle.control.start(timeout=2)
        with pytest.raises(RuntimeServiceError, match="differs from frozen alias metadata"):
            bundle.runtime.prepare(timeout=2)
        assert source.calls == 1
        assert entry_point.load_calls == 0
        assert provider.sessions == []
    finally:
        bundle.close(timeout=2)


def test_real_metadata_entry_point_wrong_group_fails_before_load_or_provider_open(
    plan_factory,
    monkeypatch,
) -> None:
    provider = _Provider()
    entry_point = metadata.EntryPoint(
        name="pybullet",
        value="unirobosim_pybullet:create_provider",
        group="fastsim.plugins",
    )
    load_calls = 0

    def guarded_load(selected: metadata.EntryPoint):
        nonlocal load_calls
        assert selected is entry_point
        load_calls += 1
        return lambda *, launch_profile=None: provider

    monkeypatch.setattr(metadata.EntryPoint, "load", guarded_load)

    def source() -> tuple[ProviderEntryPoint, ...]:
        return (entry_point,)

    bundle = compose_unirobosim_runtime(
        plan_factory(),
        run_id="wrong-entry-point-group",
        runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
        provider_entry_point_source=source,
    )
    try:
        bundle.control.start(timeout=2)
        with pytest.raises(RuntimeServiceError, match=r"group must equal 'unirobosim\.backends'"):
            bundle.runtime.prepare(timeout=2)
        assert load_calls == 0
        assert provider.sessions == []
        assert bundle.diagnostics["adapter"]["selected_entry_point"] is None
        assert not bundle.diagnostics["adapter"]["provider_open_entered"]
    finally:
        bundle.close(timeout=2)


def test_public_runtime_service_cannot_submit_commands_or_mutate_snapshot_hubs(plan_factory) -> None:
    provider = _Provider()
    bundle = _bundle(plan_factory(), provider, run_id="runtime-capability-boundary")
    try:
        assert isinstance(bundle.runtime, RuntimeService)
        assert not isinstance(bundle.runtime, RuntimeKernel)
        assert not hasattr(bundle.runtime, "submit_authority")
        assert not hasattr(bundle.runtime, "assert_authority_thread")
        assert not hasattr(bundle.runtime, "add_callback")
        assert not hasattr(bundle.runtime.observations, "register")
        assert not hasattr(bundle.runtime.observations, "collect")
        assert not hasattr(bundle.runtime.observations, "close")
        assert not hasattr(bundle.runtime.world_state, "begin_generation")
        assert not hasattr(bundle.runtime.world_state, "commit")
        assert not hasattr(bundle.runtime.world_state, "close")

        public_values = {
            name: getattr(bundle.runtime, name) for name in dir(bundle.runtime) if not name.startswith("_")
        }
        forbidden_types = {
            "_UniRoboSimAdapter",
            "RuntimeKernel",
            "FakeSession",
            "FakeWorld",
            "EntityHandle",
        }
        assert forbidden_types.isdisjoint(type(value).__name__ for value in public_values.values())

        bundle.control.start(timeout=2)
        prepared = bundle.runtime.prepare(timeout=2)
        assert prepared.state is RuntimeState.READY
        assert provider.sessions[0].state.value == "ready"
        assert bundle.runtime.observations.latest_snapshot().generation == 1
        assert bundle.runtime.world_state.latest_snapshot().generation == 1
    finally:
        bundle.close(timeout=2)


def test_unknown_axis_is_rejected_at_admission_before_native_actuation(plan_factory) -> None:
    provider = _Provider()
    bundle = _compose_unirobosim_runtime(
        plan_factory(),
        run_id="invalid-axis-run",
        seed=None,
        runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
        executor_options=None,
        entry_points=lambda: (_EntryPoint(provider),),
    )
    try:
        bundle.control.start(timeout=2)
        bundle.runtime.prepare(timeout=2)
        session = bundle.control.bind_session_factory(
            SessionPolicy(
                principal_id="plugin:invalid-axis",
                source_id="invalid-axis",
                allowed_resources=ResourceSet((_arm(),)),
                observation_channels=(),
                precedence_tier=0,
            )
        ).open_session()
        context = session.observe(timeout=2)
        submission = session.submit(
            ControlChunk(
                run_id="invalid-axis-run",
                chunk_id="unknown-axis",
                session_id=session.session_id,
                generation=context.generation,
                dependency=context.dependency,
                observation=context.observation_ref,
                tracks=(
                    ControlTrack(
                        track_id="arm",
                        resource=_arm(),
                        controller=ControllerId("joint.passthrough@1"),
                        command_space=CommandSpaceId("joint.position@1"),
                        frames=(ControlFrame(0.0, ("panda_joint99",), (0.1,), ("rad",)),),
                    ),
                ),
            )
        )
        with pytest.raises(UnsupportedControlError, match="does not declare axis 'panda_joint99'"):
            submission.wait_admitted(timeout=2)
        assert submission.wait_result(timeout=2).status.value == "rejected"
        assert bundle.diagnostics["adapter"]["native_commands"] == 0
    finally:
        bundle.close(timeout=2)


def test_projected_240hz_rate_is_admitted_and_faster_rate_rejected_before_native(plan_factory) -> None:
    provider = _Provider()
    bundle = _bundle(plan_factory(), provider, run_id="rate-admission-run")
    try:
        bundle.control.start(timeout=2)
        bundle.runtime.prepare(timeout=2)
        session = bundle.control.bind_session_factory(
            SessionPolicy(
                principal_id="plugin:rate",
                source_id="rate",
                allowed_resources=ResourceSet((_arm(),)),
                observation_channels=(),
                precedence_tier=0,
            )
        ).open_session()
        context = session.observe(timeout=2)

        supported = session.submit(
            _chunk(
                session,
                context,
                run_id="rate-admission-run",
                chunk_id="supported-240hz",
                times=(0.0, 1.0 / 240.0),
            )
        )
        admission = supported.wait_admitted(timeout=2)
        assert admission.generation == context.generation
        cancellation = session.cancel("supported-240hz", timeout=2)
        assert cancellation.result(2) is True
        assert supported.wait_result(timeout=2).status.value == "cancelled"

        unsupported = session.submit(
            _chunk(
                session,
                context,
                run_id="rate-admission-run",
                chunk_id="unsupported-480hz",
                times=(0.0, 1.0 / 480.0),
            )
        )
        with pytest.raises(UnsupportedControlError, match="240 Hz maximum rate"):
            unsupported.wait_admitted(timeout=2)
        assert unsupported.wait_result(timeout=2).status.value == "rejected"
        assert bundle.diagnostics["projection"]["control_hz"] == 240.0
        assert bundle.diagnostics["projection"]["max_command_rate_hz"] == 240.0
        assert bundle.diagnostics["projection"]["physics_dt_seconds"] == 1.0 / 240.0
        assert bundle.diagnostics["projection"]["rate_policy"] == "exact"
        assert bundle.diagnostics["adapter"]["native_commands"] == 0
    finally:
        bundle.close(timeout=2)


@pytest.mark.parametrize(("physics_hz", "final_tick"), ((60.0, 3), (120.0, 5)))
def test_split_physics_and_control_rates_hold_targets_across_every_physics_tick(
    plan_factory,
    physics_hz: float,
    final_tick: int,
) -> None:
    provider = _Provider()
    plan = _with_runtime(plan_factory(), physics_hz=physics_hz, control_hz=30.0, rate_policy="exact")
    bundle = _bundle(plan, provider, run_id="split-rate-zero-order-hold")
    try:
        bundle.control.start(timeout=2)
        bundle.runtime.prepare(timeout=2)
        session = bundle.control.bind_session_factory(
            SessionPolicy(
                principal_id="plugin:split-rate",
                source_id="split-rate",
                allowed_resources=ResourceSet((_arm(),)),
                observation_channels=(),
                precedence_tier=0,
            )
        ).open_session()
        context = session.observe(timeout=2)

        too_fast = session.submit(
            _chunk(
                session,
                context,
                run_id="split-rate-zero-order-hold",
                chunk_id="too-fast-for-30hz",
                times=(0.0, 1.0 / physics_hz),
            )
        )
        with pytest.raises(UnsupportedControlError, match="30 Hz maximum rate"):
            too_fast.wait_admitted(timeout=2)
        assert too_fast.wait_result(timeout=2).status is ChunkStatus.REJECTED

        supported = session.submit(
            _chunk(
                session,
                context,
                run_id="split-rate-zero-order-hold",
                chunk_id="supported-30hz",
                times=(0.0, 1.0 / 30.0),
                execution=ChunkExecutionPolicy(idle=IdlePolicy(IdlePolicyKind.PAUSE_AT_BOUNDARY)),
            )
        )
        supported.wait_admitted(timeout=2)
        bundle.runtime.start(timeout=2)
        result = supported.wait_result(timeout=2)

        assert result.status is ChunkStatus.SUCCEEDED
        assert result.applied_frames == 2
        assert result.started_tick == 1
        assert result.finished_tick == final_tick
        assert bundle.runtime.snapshot.state is RuntimeState.PAUSED
        assert bundle.runtime.snapshot.tick == final_tick
        diagnostics = bundle.diagnostics
        assert diagnostics["projection"]["physics_dt_seconds"] == pytest.approx(1.0 / physics_hz)
        assert diagnostics["projection"]["control_hz"] == 30.0
        assert diagnostics["projection"]["max_command_rate_hz"] == 30.0
        assert diagnostics["adapter"]["local_tick"] == final_tick
        assert diagnostics["adapter"]["native_commands"] == 2
        assert tuple(item["apply_tick"] for item in diagnostics["adapter"]["applied_control_trace"]) == (1, final_tick)
    finally:
        bundle.close(timeout=2)


def test_public_invalid_control_matrix_is_rejected_before_native_actuation(plan_factory) -> None:
    provider = _Provider()
    bundle = _bundle(plan_factory(), provider, run_id="invalid-matrix-run")
    unknown_entity = ActuatorResource(EntityId("robots.unknown"), ResourceGroupId("arm"))
    unknown_group = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("unknown"))
    try:
        bundle.control.start(timeout=2)
        bundle.runtime.prepare(timeout=2)
        session = bundle.control.bind_session_factory(
            SessionPolicy(
                principal_id="plugin:invalid-matrix",
                source_id="invalid-matrix",
                allowed_resources=ResourceSet((_arm(), unknown_entity, unknown_group)),
                observation_channels=(),
                precedence_tier=0,
            )
        ).open_session()
        context = session.observe(timeout=2)
        cases = (
            (
                "generation",
                _chunk(
                    session,
                    context,
                    run_id="invalid-matrix-run",
                    chunk_id="invalid-generation",
                    generation=context.generation + 1,
                ),
                ControlGenerationError,
            ),
            (
                "entity",
                _chunk(
                    session,
                    context,
                    run_id="invalid-matrix-run",
                    chunk_id="invalid-entity",
                    resource=unknown_entity,
                ),
                UnsupportedControlError,
            ),
            (
                "group",
                _chunk(
                    session,
                    context,
                    run_id="invalid-matrix-run",
                    chunk_id="invalid-group",
                    resource=unknown_group,
                ),
                UnsupportedControlError,
            ),
            (
                "controller",
                _chunk(
                    session,
                    context,
                    run_id="invalid-matrix-run",
                    chunk_id="invalid-controller",
                    controller="joint.unknown@1",
                ),
                UnknownControllerError,
            ),
            (
                "space",
                _chunk(
                    session,
                    context,
                    run_id="invalid-matrix-run",
                    chunk_id="invalid-space",
                    command_space="joint.velocity@1",
                    units=("rad/s",) * 7,
                ),
                UnsupportedControlError,
            ),
            (
                "unit",
                _chunk(
                    session,
                    context,
                    run_id="invalid-matrix-run",
                    chunk_id="invalid-unit",
                    units=("m",) * 7,
                ),
                UnsupportedControlError,
            ),
            (
                "frame",
                _chunk(
                    session,
                    context,
                    run_id="invalid-matrix-run",
                    chunk_id="invalid-frame",
                    frame="world",
                ),
                ControlValidationError,
            ),
            (
                "axis",
                _chunk(
                    session,
                    context,
                    run_id="invalid-matrix-run",
                    chunk_id="invalid-axis",
                    axes=("panda_joint99", *_AXES[1:]),
                ),
                UnsupportedControlError,
            ),
        )
        for name, chunk, error_type in cases:
            submission = session.submit(chunk)
            with pytest.raises(error_type):
                submission.wait_admitted(timeout=2)
            assert submission.wait_result(timeout=2).status.value == "rejected", name

        with pytest.raises(ControlValidationError, match="identical lengths"):
            ControlFrame(0.0, _AXES, (0.1,), ("rad",) * 7)
        assert bundle.diagnostics["adapter"]["native_commands"] == 0
        assert not any(event["kind"] == "frame_applied" for event in bundle.diagnostics["control_events"])
    finally:
        bundle.close(timeout=2)


def test_unsupported_terminal_is_rejected_at_public_admission(plan_factory) -> None:
    execution = ChunkExecutionPolicy(terminal=TerminalPolicy.CONTROLLER_DEFAULT)
    provider = _Provider()
    bundle = _bundle(plan_factory(), provider, run_id="unsupported-policy-run")
    try:
        bundle.control.start(timeout=2)
        bundle.runtime.prepare(timeout=2)
        session = bundle.control.bind_session_factory(
            SessionPolicy(
                principal_id="plugin:unsupported-policy",
                source_id="unsupported-policy",
                allowed_resources=ResourceSet((_arm(),)),
                observation_channels=(),
                precedence_tier=0,
            )
        ).open_session()
        context = session.observe(timeout=2)
        submission = session.submit(
            _chunk(
                session,
                context,
                run_id="unsupported-policy-run",
                chunk_id=f"unsupported-{execution.terminal.value}-{execution.completion.value}",
                execution=execution,
            )
        )
        with pytest.raises(UnsupportedControlError):
            submission.wait_admitted(timeout=2)
        assert submission.wait_result(timeout=2).status.value == "rejected"
        assert bundle.diagnostics["adapter"]["native_commands"] == 0
    finally:
        bundle.close(timeout=2)


def test_native_command_failure_marks_chunk_failed_without_success(plan_factory) -> None:
    provider = _FailingCommandProvider()
    bundle = _bundle(plan_factory(), provider, run_id="native-failure-run")
    try:
        bundle.control.start(timeout=2)
        bundle.runtime.prepare(timeout=2)
        session = bundle.control.bind_session_factory(
            SessionPolicy(
                principal_id="plugin:native-failure",
                source_id="native-failure",
                allowed_resources=ResourceSet((_arm(),)),
                observation_channels=(),
                precedence_tier=0,
            )
        ).open_session()
        context = session.observe(timeout=2)
        submission = session.submit(
            _chunk(
                session,
                context,
                run_id="native-failure-run",
                chunk_id="native-failure",
                execution=ChunkExecutionPolicy(idle=IdlePolicy(IdlePolicyKind.PAUSE_AT_BOUNDARY)),
            )
        )
        submission.wait_admitted(timeout=2)
        bundle.runtime.start(timeout=2)
        result = submission.wait_result(timeout=2)
        assert result.status.value == "failed"
        assert result.reason_code == "control.backend_application_failed"
        assert result.applied_frames == result.applied_batches == 0
        assert bundle.runtime.state is RuntimeState.RUNNING
        assert bundle.runtime.failure is None
        paused = bundle.runtime.pause(timeout=2)
        assert paused.state is RuntimeState.PAUSED
        world = provider.sessions[0].returned_world
        assert isinstance(world, _FailingCommandWorld)
        assert world.command_attempts == 1
        assert bundle.diagnostics["adapter"]["native_commands"] == 0
        assert bundle.diagnostics["adapter"]["persistent_target_count"] == 0
        events = [
            event["kind"] for event in bundle.diagnostics["control_events"] if event["chunk_id"] == "native-failure"
        ]
        assert "chunk_failed" in events
        assert "frame_applied" not in events
        assert "chunk_succeeded" not in events

        recovery_session = bundle.control.bind_session_factory(
            SessionPolicy(
                principal_id="plugin:native-recovery",
                source_id="native-recovery",
                allowed_resources=ResourceSet((_arm(),)),
                observation_channels=(),
                precedence_tier=0,
            )
        ).open_session()
        recovery_context = recovery_session.observe(timeout=2)
        assert recovery_context.generation == context.generation
        recovery = recovery_session.submit(
            _chunk(
                recovery_session,
                recovery_context,
                run_id="native-failure-run",
                chunk_id="native-recovery",
                execution=ChunkExecutionPolicy(idle=IdlePolicy(IdlePolicyKind.PAUSE_AT_BOUNDARY)),
            )
        )
        recovery.wait_admitted(timeout=2)
        bundle.runtime.resume(timeout=2)
        recovered = recovery.wait_result(timeout=2)
        assert recovered.status.value == "succeeded"
        assert recovered.final_observation is not None
        assert recovered.final_observation.generation == context.generation
        assert bundle.runtime.state is RuntimeState.PAUSED
        assert world.command_attempts == 2
        assert bundle.diagnostics["adapter"]["native_commands"] == 1
    finally:
        bundle.close(timeout=2)


def test_unknown_command_failure_after_possible_mutation_fails_runtime_and_terminates_chunk(plan_factory) -> None:
    provider = _UnknownPartialMutationProvider()
    bundle = _bundle(plan_factory(), provider, run_id="unknown-partial-command-failure")
    try:
        bundle.control.start(timeout=2)
        bundle.runtime.prepare(timeout=2)
        session = bundle.control.bind_session_factory(
            SessionPolicy(
                principal_id="plugin:unknown-partial-command-failure",
                source_id="unknown-partial-command-failure",
                allowed_resources=ResourceSet((_arm(),)),
                observation_channels=(),
                precedence_tier=0,
            )
        ).open_session()
        context = session.observe(timeout=2)
        submission = session.submit(
            _chunk(
                session,
                context,
                run_id="unknown-partial-command-failure",
                chunk_id="unknown-partial-command-failure",
                execution=ChunkExecutionPolicy(idle=IdlePolicy(IdlePolicyKind.PAUSE_AT_BOUNDARY)),
            )
        )
        submission.wait_admitted(timeout=2)
        bundle.runtime.start(timeout=2)

        terminated = bundle.runtime.wait_until_terminated(timeout=2)
        assert terminated.state is RuntimeState.FAILED
        failure = bundle.runtime.failure
        assert isinstance(failure, RuntimeFailureRecord)
        assert failure.operation == "step"
        assert tuple(item.error_type for item in failure.chain) == (
            "AuthorityParticipantExecutionError",
            "RuntimeError",
        )
        assert failure.chain[-1].message == "injected unknown command failure after native mutation"

        result = submission.wait_result(timeout=2)
        assert result.status is ChunkStatus.FAILED
        assert result.reason_code == "control.runtime_failed"
        assert result.started_tick == result.finished_tick == 1
        assert result.applied_frames == result.applied_batches == 0

        world = provider.sessions[0].returned_world
        assert isinstance(world, _UnknownPartialMutationWorld)
        assert world.command_attempts == 1
        assert world.mutation_completed
        assert bundle.diagnostics["adapter"]["native_commands"] == 0
        assert bundle.diagnostics["adapter"]["persistent_target_count"] == 0
        events = [
            event["kind"]
            for event in bundle.diagnostics["control_events"]
            if event["chunk_id"] == "unknown-partial-command-failure"
        ]
        assert "chunk_failed" in events
        assert "frame_applied" not in events
        assert "chunk_succeeded" not in events
    finally:
        bundle.close(timeout=2)

    assert bundle.runtime.state is RuntimeState.CLOSED


@pytest.mark.parametrize(
    ("provider", "message"),
    [
        (_FailingRuntimeProvider(fail_step=True), "injected native step failure"),
        (_FailingRuntimeProvider(fail_read_after=1), "injected native state read failure"),
    ],
)
def test_native_step_or_state_read_failure_fails_runtime_and_preserves_cause(
    plan_factory,
    provider: _FailingRuntimeProvider,
    message: str,
) -> None:
    bundle = _bundle(plan_factory(), provider, run_id="fatal-native-runtime-failure")
    try:
        bundle.control.start(timeout=2)
        bundle.runtime.prepare(timeout=2)
        bundle.runtime.start(timeout=2)
        terminated = bundle.runtime.wait_until_terminated(timeout=2)
        assert terminated.state is RuntimeState.FAILED
        failure = bundle.runtime.failure
        assert isinstance(failure, RuntimeFailureRecord)
        assert failure.operation == "step"
        assert tuple(item.error_type for item in failure.chain) == ("RuntimeInvariantError", "RuntimeError")
        assert failure.chain[-1].message == message
        assert not failure.chain_truncated
        assert all(not hasattr(item, "world") for item in failure.chain)
    finally:
        bundle.close(timeout=2)


def test_bundle_close_aggregates_hostile_secondary_error_without_interrupting_attempts() -> None:
    class HostileTextError(RuntimeError):
        def __str__(self) -> str:
            raise RuntimeError("hostile cleanup text")

    class FailingCloser:
        def __init__(self, error: BaseException) -> None:
            self.error = error
            self.attempts = 0

        def close(self, timeout=None) -> None:
            del timeout
            self.attempts += 1
            raise self.error

    primary = RuntimeError("primary runtime cleanup failure")
    runtime = FailingCloser(primary)
    control = FailingCloser(HostileTextError())
    bundle = object.__new__(UniRoboSimRuntimeBundle)
    bundle.runtime = runtime
    bundle.control = control
    object.__setattr__(bundle, "_UniRoboSimRuntimeBundle__close_lock", threading.Lock())

    with pytest.raises(RuntimeError, match="primary runtime cleanup failure") as captured:
        bundle.close(timeout=0.1)

    assert runtime.attempts == control.attempts == 1
    assert captured.value is primary
    assert captured.value.__notes__ == ["additional close failure: HostileTextError: <unprintable exception>"]


def test_synchronous_public_lifecycle_failure_has_no_raw_exception_context_or_world(plan_factory) -> None:
    provider = _FailingRuntimeProvider()
    bundle = _compose_unirobosim_runtime(
        plan_factory(),
        run_id="portable-public-lifecycle-failure",
        seed=None,
        runtime_options=RuntimeOptions(step_pacing_seconds=1.0),
        executor_options=None,
        entry_points=lambda: (_EntryPoint(provider),),
    )
    try:
        bundle.control.start(timeout=2)
        bundle.runtime.prepare(timeout=2)
        bundle.runtime.start(timeout=2)
        bundle.runtime.pause(timeout=2)
        world = provider.sessions[0].returned_world
        assert isinstance(world, _FailingRuntimeWorld)
        world.fail_step = True

        with pytest.raises(RuntimeServiceError) as caught:
            bundle.runtime.single_step(timeout=2)

        public_error = caught.value
        assert public_error.__cause__ is None
        assert public_error.__context__ is None
        assert public_error.failure.operation == "single_step"
        assert tuple(item.error_type for item in public_error.failure.chain) == (
            "RuntimeInvariantError",
            "RuntimeError",
        )
        assert public_error.failure.chain[-1].message == "injected native step failure"
        assert all(not hasattr(item, "world") for item in public_error.failure.chain)
        assert bundle.runtime.state is RuntimeState.FAILED
    finally:
        bundle.close(timeout=2)


def test_two_due_resources_apply_in_one_physics_tick(plan_factory) -> None:
    groups = {"arm_a": list(_AXES[:3]), "arm_b": list(_AXES[3:])}
    provider = _RecordingCommandProvider()
    bundle = _bundle(plan_factory(groups=groups), provider, run_id="multi-command-run")
    arm_a = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm_a"))
    arm_b = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm_b"))
    try:
        bundle.control.start(timeout=2)
        bundle.runtime.prepare(timeout=2)
        session = bundle.control.bind_session_factory(
            SessionPolicy(
                principal_id="plugin:multi-command",
                source_id="multi-command",
                allowed_resources=ResourceSet((arm_a, arm_b)),
                observation_channels=(),
                precedence_tier=0,
            )
        ).open_session()
        context = session.observe(timeout=2)
        submission = session.submit(
            ControlChunk(
                run_id="multi-command-run",
                chunk_id="two-due-resources",
                session_id=session.session_id,
                generation=context.generation,
                dependency=context.dependency,
                observation=context.observation_ref,
                tracks=(
                    ControlTrack(
                        "arm-a",
                        arm_a,
                        ControllerId("joint.passthrough@1"),
                        CommandSpaceId("joint.position@1"),
                        (ControlFrame(0.0, _AXES[:3], (0.1,) * 3, ("rad",) * 3),),
                    ),
                    ControlTrack(
                        "arm-b",
                        arm_b,
                        ControllerId("joint.passthrough@1"),
                        CommandSpaceId("joint.position@1"),
                        (ControlFrame(0.0, _AXES[3:], (0.1,) * 4, ("rad",) * 4),),
                    ),
                ),
                execution=ChunkExecutionPolicy(idle=IdlePolicy(IdlePolicyKind.PAUSE_AT_BOUNDARY)),
            )
        )
        submission.wait_admitted(timeout=2)
        bundle.runtime.start(timeout=2)
        result = submission.wait_result(timeout=2)
        assert result.status.value == "succeeded"
        assert result.reason_code == "control.completed"
        assert result.applied_frames == 2
        assert result.applied_batches == 1
        assert bundle.runtime.snapshot.state is RuntimeState.PAUSED
        assert bundle.runtime.snapshot.tick == 1
        world = provider.sessions[0].returned_world
        assert isinstance(world, _RecordingCommandWorld)
        assert len(world.commands) == 2
        assert bundle.diagnostics["adapter"]["native_commands"] == 2
        assert len(bundle.diagnostics["adapter"]["applied_control_trace"]) == 2
        assert any(
            event["kind"] == "frame_applied"
            for event in bundle.diagnostics["control_events"]
            if event["chunk_id"] == "two-due-resources"
        )
    finally:
        bundle.close(timeout=2)


def test_ten_thousand_runtime_commits_keep_atomic_monotonic_bounded_state(plan_factory) -> None:
    provider = _Provider()
    bundle = _compose_unirobosim_runtime(
        plan_factory(),
        run_id="runtime-ten-thousand-commits",
        seed=None,
        runtime_options=RuntimeOptions(step_pacing_seconds=1.0, event_history_capacity=64),
        executor_options=None,
        entry_points=lambda: (_EntryPoint(provider),),
    )
    try:
        bundle.control.start(timeout=2)
        bundle.runtime.prepare(timeout=2)
        bundle.runtime.start(timeout=2)
        bundle.runtime.pause(timeout=2)
        initial = bundle.runtime.snapshot
        previous_timestamp = bundle.runtime.world_state.latest_snapshot().captured_monotonic_ns
        initial_native_reads = bundle.diagnostics["adapter"]["native_state_reads"]

        for offset in range(1, 10_001):
            committed = bundle.runtime.single_step(timeout=2)
            world = bundle.runtime.world_state.latest_snapshot()
            observations = bundle.runtime.observations.latest_snapshot()
            assert committed.tick == initial.tick + offset
            assert world.sim_tick == observations.sim_tick == committed.tick
            assert world.captured_monotonic_ns == observations.captured_monotonic_ns
            assert world.captured_monotonic_ns > previous_timestamp
            previous_timestamp = world.captured_monotonic_ns

        diagnostics = bundle.diagnostics
        assert diagnostics["adapter"]["native_state_reads"] == initial_native_reads + 10_000
        assert diagnostics["adapter"]["state_cache_entry_count"] == 1
        assert diagnostics["adapter"]["trace_retained"] <= diagnostics["adapter"]["trace_capacity"]
        assert len(bundle.runtime.event_history) == 64
    finally:
        bundle.close(timeout=5)


def test_preprepare_audit_subscription_cannot_publish_generation_zero_via_control(plan_factory) -> None:
    from fastsim.control.audit import ControlAuditEnvelope
    from fastsim.control.errors import ControlError

    provider = _Provider()
    bundle = _bundle(plan_factory(), provider, run_id="audit-preprepare")
    audit = bundle.control.audit_hub
    subscription = audit.subscribe(64, 1024 * 1024)
    factory = bundle.control.bind_session_factory(
        SessionPolicy(
            principal_id="plugin:test",
            source_id="clock-test",
            allowed_resources=ResourceSet((_arm(),)),
            observation_channels=(),
            precedence_tier=0,
        )
    )
    try:
        assert bundle.runtime.snapshot.generation == 0
        bundle.control.start(timeout=2)
        with pytest.raises(ControlError):
            factory.request_open_session().result(timeout=1)
        assert audit.last_sequence == 0
        assert subscription.queued_items == 0
        bundle.runtime.prepare(timeout=2)
        session = factory.open_session()
        session.close(timeout=2)
        assert audit.last_sequence > 0
        while subscription.queued_items:
            envelope = subscription.get(0)
            assert isinstance(envelope, ControlAuditEnvelope)
            assert envelope.publication_generation == 1
            assert envelope.publication_sim_tick == 0
            assert envelope.publication_sim_time_s == 0.0
    finally:
        bundle.close(timeout=2)
