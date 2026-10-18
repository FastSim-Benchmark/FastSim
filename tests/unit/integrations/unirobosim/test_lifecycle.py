from __future__ import annotations

import gc
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from pathlib import Path

import numpy as np
import pytest
from tests.unit.integrations.unirobosim._world_proxy import (
    RUNTIME_PROTOCOL_PROPERTY_READS,
    ForwardingWorld,
)
from unirobosim.api import (
    BuildFingerprint,
    BuildReport,
    CapabilityDeclaration,
    CapabilityId,
    CapabilityIssue,
    CapabilitySet,
    CommandError,
    FrozenMap,
    NegotiationReport,
    ProbeReport,
    ProviderDescriptor,
    RuntimeDiagnostics,
    Tick,
    World,
)
from unirobosim.testing import FAKE_CAPABILITIES, FakeProvider
from unirobosim.testing.fake_backend import FakeSession

from fastsim.control import (
    ActuatorResource,
    AppliedControlFrame,
    AppliedTrackCommand,
    CommandSpaceId,
    ControllerId,
    ResourceGroupId,
    ResourceSet,
    TerminalPolicy,
)
from fastsim.control.errors import ControlBackendError
from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter
from fastsim.integrations.unirobosim.aliases import backend_alias
from fastsim.integrations.unirobosim.projection import observation_providers, project_execution_plan
from fastsim.runtime import (
    EntityId,
    ObservationMissingError,
    RuntimeInvariantError,
    RuntimeKernel,
    RuntimeOptions,
    ThreadAffinityError,
)

_MIXED_JOINT_NAMES = (
    "virtual_base_x",
    "virtual_base_y",
    "virtual_base_yaw",
    *(f"left_joint{index}" for index in range(1, 6)),
    *(f"right_joint{index}" for index in range(1, 6)),
)
_MIXED_JOINT_UNITS = tuple(
    "m" if joint in {"virtual_base_x", "virtual_base_y"} else "rad" for joint in _MIXED_JOINT_NAMES
)
_MIXED_GROUPS = {
    "base": list(_MIXED_JOINT_NAMES[:3]),
    "left_arm": list(_MIXED_JOINT_NAMES[3:8]),
    "right_arm": list(_MIXED_JOINT_NAMES[8:]),
    "whole": list(_MIXED_JOINT_NAMES),
}


def _assert_exact_portable_graph(value: object, native: object) -> None:
    assert value is not native
    if isinstance(value, Mapping):
        for key, item in value.items():
            assert type(key) is str
            _assert_exact_portable_graph(item, native)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _assert_exact_portable_graph(item, native)
        return
    assert type(value) in {str, int, float, bool, type(None)}
    assert not hasattr(value, "native")


class _NativeString(str):
    def __new__(cls, value: str, native: object):
        instance = str.__new__(cls, value)
        instance.native = native
        return instance

    def __str__(self) -> str:
        raise AssertionError("native string conversion must not run")


class _NativeInt(int):
    def __new__(cls, value: int, native: object):
        instance = int.__new__(cls, value)
        instance.native = native
        return instance

    def __int__(self) -> int:
        raise AssertionError("native integer conversion must not run")


class _NativeFloat(float):
    def __new__(cls, value: float, native: object):
        instance = float.__new__(cls, value)
        instance.native = native
        return instance

    def __float__(self) -> float:
        raise AssertionError("native float conversion must not run")


def descriptor(*, provider_id: str = "bulletphysics.pybullet") -> ProviderDescriptor:
    capabilities = CapabilitySet((*FAKE_CAPABILITIES, CapabilityDeclaration(CapabilityId("runtime.diagnostics@1"))))
    return ProviderDescriptor(
        provider_id=provider_id,
        display_name="SDK-free unit Provider",
        version="0.9.4",
        contract_version="v0alpha5",
        capabilities=capabilities,
        supported_world_schema_versions=("unirobosim.world/v0alpha4", "unirobosim.world/v0alpha5"),
    )


class Provider:
    def __init__(self, *, provider_descriptor: ProviderDescriptor | None = None, build_failures: int = 0) -> None:
        self._descriptor = provider_descriptor or descriptor()
        self._build_failures = build_failures
        self.sessions: list[FakeSession] = []
        self.probe_calls = 0

    @property
    def descriptor(self) -> ProviderDescriptor:
        return self._descriptor

    def probe(self) -> ProbeReport:
        self.probe_calls += 1
        return ProbeReport(self.descriptor, True)

    def open(self) -> FakeSession:
        session = FakeSession(self.descriptor, build_failures=self._build_failures)
        self.sessions.append(session)
        return session

    def runtime_diagnostics(self) -> RuntimeDiagnostics:
        live_worlds = sum(session.state.value == "ready" for session in self.sessions)
        return RuntimeDiagnostics(self.descriptor.provider_id, "direct", live_worlds, live_worlds)


class UnavailableProvider(Provider):
    def probe(self) -> ProbeReport:
        self.probe_calls += 1
        return ProbeReport(self.descriptor, False, "injected unavailable provider")


class OpenFailureProvider(Provider):
    def open(self) -> FakeSession:
        raise RuntimeError("injected provider open failure")


class InvalidSessionProvider(Provider):
    def __init__(self) -> None:
        super().__init__()
        self.open_calls = 0

    def open(self) -> object:
        self.open_calls += 1
        return object()


class InvalidWorldSession(FakeSession):
    def __init__(self, provider_descriptor: ProviderDescriptor) -> None:
        super().__init__(provider_descriptor)
        self.build_calls = 0
        self.close_calls = 0

    def build(self, spec) -> object:
        self.build_calls += 1
        return object()

    def close(self) -> None:
        self.close_calls += 1
        super().close()


class InvalidWorldProvider(Provider):
    def open(self) -> InvalidWorldSession:
        session = InvalidWorldSession(self.descriptor)
        self.sessions.append(session)
        return session


class InvalidRuntimeDiagnosticsProvider(Provider):
    def runtime_diagnostics(self):
        return object()


class UnexpectedConnectionModeProvider(Provider):
    def runtime_diagnostics(self) -> RuntimeDiagnostics:
        return RuntimeDiagnostics(self.descriptor.provider_id, "gui", 0, 0)


class GuiProvider(Provider):
    def runtime_diagnostics(self) -> RuntimeDiagnostics:
        live_worlds = sum(session.state.value == "ready" for session in self.sessions)
        return RuntimeDiagnostics(self.descriptor.provider_id, "gui", live_worlds, live_worlds)


class LeakingProbeProvider(Provider):
    def runtime_diagnostics(self) -> RuntimeDiagnostics:
        return RuntimeDiagnostics(self.descriptor.provider_id, "direct", 0, 1)


class CountingSession(FakeSession):
    def __init__(self, provider_descriptor: ProviderDescriptor) -> None:
        super().__init__(provider_descriptor)
        self.build_calls = 0

    def build(self, spec):
        self.build_calls += 1
        return super().build(spec)


class CountingProvider(Provider):
    def open(self) -> CountingSession:
        session = CountingSession(self.descriptor)
        self.sessions.append(session)
        return session


class AdversarialNegotiationSession(CountingSession):
    def __init__(self, provider_descriptor: ProviderDescriptor, *, mode: str) -> None:
        super().__init__(provider_descriptor)
        self.mode = mode

    def negotiate(self, requirements):
        report = super().negotiate(requirements)
        if self.mode == "duplicate":
            return NegotiationReport((*report.matched, report.matched[0]), (), ())
        if self.mode == "optional_issue":
            issue = CapabilityIssue(report.matched[0], False, "injected_optional_issue")
            return NegotiationReport(report.matched, (), (issue,))
        raise AssertionError(f"unknown negotiation test mode: {self.mode}")


class AdversarialNegotiationProvider(Provider):
    def __init__(self, *, mode: str) -> None:
        super().__init__()
        self.mode = mode

    def open(self) -> AdversarialNegotiationSession:
        session = AdversarialNegotiationSession(self.descriptor, mode=self.mode)
        self.sessions.append(session)
        return session


class HostileDescriptorSession(FakeSession):
    def __init__(self, provider_descriptor: ProviderDescriptor) -> None:
        super().__init__(provider_descriptor)
        self.close_calls = 0
        self.descriptor_reads = 0

    @property
    def descriptor(self) -> ProviderDescriptor:
        self.descriptor_reads += 1
        if self.descriptor_reads > RUNTIME_PROTOCOL_PROPERTY_READS:
            raise ValueError("injected hostile descriptor getter")
        return super().descriptor

    def close(self) -> None:
        self.close_calls += 1
        super().close()


class HostileSessionProvider(Provider):
    def open(self) -> HostileDescriptorSession:
        session = HostileDescriptorSession(self.descriptor)
        self.sessions.append(session)
        return session


class WorldProxy(ForwardingWorld):
    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.close_calls = 0

    def __getattr__(self, name: str):
        return getattr(self.inner, name)

    # Python 3.12 runtime Protocol checks use static attribute lookup, so
    # __getattr__ alone cannot make this test proxy a PlanningSceneWorld.
    def planning_scene_catalog(self, environment_index: int = 0):
        return self.inner.planning_scene_catalog(environment_index)

    def planning_scene_state(self, environment_index: int = 0):
        return self.inner.planning_scene_state(environment_index)

    def planning_scene_delta(self, base_sequence: int, environment_index: int = 0):
        return self.inner.planning_scene_delta(base_sequence, environment_index)

    def resolve_planning_geometry(self, geometry_id, representation=None, environment_index: int = 0):
        return self.inner.resolve_planning_geometry(geometry_id, representation, environment_index)

    def close(self) -> None:
        self.close_calls += 1
        self.inner.close()


class ForeignIdentityWorld(WorldProxy):
    @property
    def world_id(self) -> str:
        return "foreign-world"


class HostileIdentityWorld(WorldProxy):
    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.world_id_reads = 0

    @property
    def world_id(self) -> str:
        self.world_id_reads += 1
        if self.world_id_reads > RUNTIME_PROTOCOL_PROPERTY_READS:
            raise ValueError("injected hostile world identity getter")
        return self.inner.world_id


class LateHostileResolveIdentityWorld(WorldProxy):
    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.world_id_reads = 0

    @property
    def world_id(self) -> str:
        self.world_id_reads += 1
        if self.world_id_reads > RUNTIME_PROTOCOL_PROPERTY_READS + 1:
            raise ValueError("injected late hostile world identity getter")
        return self.inner.world_id


class ResolveAfterResetFailureWorld(WorldProxy):
    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.after_reset = False

    def reset(self, environment_indices=None):
        result = self.inner.reset(environment_indices)
        self.after_reset = True
        return result

    def resolve(self, path):
        if self.after_reset:
            raise RuntimeError("injected resolve failure after native reset")
        return self.inner.resolve(path)


class BadCapabilityFingerprintWorld(WorldProxy):
    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.resolve_calls = 0

    @property
    def build_report(self) -> BuildReport:
        report = self.inner.build_report
        fingerprint = report.fingerprint
        return BuildReport(
            fingerprint=BuildFingerprint(
                provider_id=fingerprint.provider_id,
                provider_version=fingerprint.provider_version,
                contract_version=fingerprint.contract_version,
                world_digest=fingerprint.world_digest,
                capability_digest="0" * 64,
            ),
            world_id=report.world_id,
            generation=report.generation,
            environment_count=report.environment_count,
            entity_count=report.entity_count,
        )

    def resolve(self, path):
        self.resolve_calls += 1
        return self.inner.resolve(path)


class RecordingCommandWorld(WorldProxy):
    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.commands: list[object] = []

    def apply_articulation_command(self, command) -> None:
        self.commands.append(command)
        self.inner.apply_articulation_command(command)


class ConvergenceStateWorld(RecordingCommandWorld):
    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.position_offsets: dict[int, float] = {}
        self.velocity_values: dict[int, float] = {}

    def read_articulation(self, handle):
        state = self.inner.read_articulation(handle)
        positions = list(state.joint_positions.values)
        velocities = list(state.joint_velocities.values)
        for index, offset in self.position_offsets.items():
            positions[index] += offset
        for index, value in self.velocity_values.items():
            velocities[index] = value
        object.__setattr__(state.joint_positions, "values", tuple(positions))
        object.__setattr__(state.joint_velocities, "values", tuple(velocities))
        return state


class FailingCommandWorld(WorldProxy):
    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.command_attempts = 0

    def apply_articulation_command(self, command) -> None:
        del command
        self.command_attempts += 1
        raise CommandError(
            "injected command rejection",
            operation="world.apply_articulation_command",
            backend_id="bulletphysics.pybullet",
        )


class FailingSecondCommandWorld(WorldProxy):
    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.command_attempts = 0
        self.commands: list[object] = []

    def apply_articulation_command(self, command) -> None:
        self.command_attempts += 1
        if self.command_attempts == 2:
            raise CommandError(
                "injected second command rejection",
                operation="world.apply_articulation_command",
                backend_id="bulletphysics.pybullet",
            )
        self.inner.apply_articulation_command(command)
        self.commands.append(command)


class OverflowStateWorld(WorldProxy):
    def read_articulation(self, handle):
        state = self.inner.read_articulation(handle)
        values = tuple(state.joint_velocities.values)
        object.__setattr__(state.joint_velocities, "values", (10**1000, *values[1:]))
        return state


class FailingCloseWorld(WorldProxy):
    def close(self) -> None:
        self.close_calls += 1
        if self.close_calls == 1:
            raise RuntimeError("injected direct World close failure")
        self.inner.close()


class PersistentFailingCloseWorld(WorldProxy):
    def close(self) -> None:
        self.close_calls += 1
        raise RuntimeError("injected persistent World close failure")


class WrappedWorldSession(FakeSession):
    def __init__(self, provider_descriptor: ProviderDescriptor, wrapper_type) -> None:
        super().__init__(provider_descriptor)
        self.wrapper_type = wrapper_type
        self.returned_world = None

    def build(self, spec, *, build_input=None):
        inner = super().build(spec, build_input=build_input)
        self.returned_world = self.wrapper_type(inner)
        return self.returned_world


class WrappedWorldProvider(Provider):
    def __init__(self, wrapper_type) -> None:
        super().__init__()
        self.wrapper_type = wrapper_type

    def open(self) -> WrappedWorldSession:
        session = WrappedWorldSession(self.descriptor, self.wrapper_type)
        self.sessions.append(session)
        return session


class RetryingCloseSession(FakeSession):
    def __init__(
        self,
        provider_descriptor: ProviderDescriptor,
        *,
        world_type,
        session_failures: int,
    ) -> None:
        super().__init__(provider_descriptor)
        self.world_type = world_type
        self.session_failures = session_failures
        self.close_calls = 0
        self.returned_world = None

    def build(self, spec):
        inner = super().build(spec)
        self.returned_world = self.world_type(inner)
        return self.returned_world

    def close(self) -> None:
        self.close_calls += 1
        if self.close_calls <= self.session_failures:
            raise RuntimeError(f"injected Session close failure {self.close_calls}")
        super().close()


class RetryingCloseProvider(Provider):
    def __init__(self, *, world_type, session_failures: int) -> None:
        super().__init__()
        self.world_type = world_type
        self.session_failures = session_failures

    def open(self) -> RetryingCloseSession:
        session = RetryingCloseSession(
            self.descriptor,
            world_type=self.world_type,
            session_failures=self.session_failures,
        )
        self.sessions.append(session)
        return session


class HostileCloseTextError(RuntimeError):
    def __str__(self) -> str:
        raise RuntimeError("hostile cleanup text")


class HostileRetryingCloseSession(RetryingCloseSession):
    def close(self) -> None:
        self.close_calls += 1
        if self.close_calls == 1:
            raise HostileCloseTextError()
        FakeSession.close(self)


class HostileRetryingCloseProvider(Provider):
    def open(self) -> HostileRetryingCloseSession:
        session = HostileRetryingCloseSession(
            self.descriptor,
            world_type=FailingCloseWorld,
            session_failures=0,
        )
        self.sessions.append(session)
        return session


class IntermittentDiagnosticsProvider(Provider):
    def __init__(self, *, failing_calls: set[int]) -> None:
        super().__init__()
        self.failing_calls = failing_calls
        self.runtime_diagnostics_calls = 0

    def runtime_diagnostics(self) -> RuntimeDiagnostics:
        self.runtime_diagnostics_calls += 1
        if self.runtime_diagnostics_calls in self.failing_calls:
            raise RuntimeError(f"injected runtime diagnostics failure {self.runtime_diagnostics_calls}")
        return super().runtime_diagnostics()


class RetryingHostileDescriptorSession(HostileDescriptorSession):
    def __init__(self, provider_descriptor: ProviderDescriptor) -> None:
        super().__init__(provider_descriptor)
        self.remaining_close_failures = 1

    def close(self) -> None:
        if self.remaining_close_failures:
            self.remaining_close_failures -= 1
            self.close_calls += 1
            raise RuntimeError("injected partial-acquisition Session close failure")
        super().close()


class RetryingHostileSessionProvider(Provider):
    def open(self) -> RetryingHostileDescriptorSession:
        session = RetryingHostileDescriptorSession(self.descriptor)
        self.sessions.append(session)
        return session


@dataclass
class Distribution:
    name: str = "unirobosim-pybullet"
    version: str = "0.9.4"


@dataclass
class EntryPoint:
    provider: Provider
    name: str = "pybullet"
    value: str = "unirobosim_pybullet:create_provider"
    group: str = "unirobosim.backends"
    dist: Distribution = dataclass_field(default_factory=Distribution)
    load_calls: int = 0
    factory_launch_profiles: list[str | None] = dataclass_field(default_factory=list)

    def load(self):
        self.load_calls += 1

        def factory(*, launch_profile: str | None = None):
            self.factory_launch_profiles.append(launch_profile)
            return self.provider

        return factory


@dataclass
class FaultingEntryPoint:
    failure_stage: str
    provider: Provider
    name: str = "pybullet"
    value: str = "unirobosim_pybullet:create_provider"
    group: str = "unirobosim.backends"
    dist: Distribution = dataclass_field(default_factory=Distribution)

    def load(self):
        if self.failure_stage == "load":
            raise RuntimeError("injected entry-point load failure")
        if self.failure_stage == "factory":

            def fail_factory(*, launch_profile: str | None = None):
                raise RuntimeError("injected provider factory failure")

            return fail_factory
        raise AssertionError(f"unknown entry-point failure stage: {self.failure_stage}")


def adapter_for(plan, entries):
    return _UniRoboSimAdapter(project_execution_plan(plan), entry_points=lambda: entries)


def _isaaclab_adapter(projection):
    provider_descriptor = ProviderDescriptor(
        provider_id="nvidia.isaaclab",
        display_name="SDK-free Isaac Lab profile Provider",
        version="0.10.28",
        contract_version="v0alpha6",
        capabilities=CapabilitySet(FAKE_CAPABILITIES),
        supported_world_schema_versions=(
            "unirobosim.world/v0alpha4",
            "unirobosim.world/v0alpha5",
            "unirobosim.world/v0alpha6",
        ),
    )
    provider = CountingProvider(provider_descriptor=provider_descriptor)
    entry = EntryPoint(
        provider,
        name="isaaclab",
        value="unirobosim_isaaclab:create_easy_provider",
        dist=Distribution(name="unirobosim-isaaclab", version="0.10.28"),
    )
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (entry,))
    return adapter, provider


def _planning_reader_plugin() -> dict[str, object]:
    services = ["planning.capture"]
    return {
        "access": {"services": services},
        "bindings": {},
        "component": {
            "identity": "plugin://tests/planning-reader",
            "manifest_sha256": "f" * 64,
            "variant": "*",
            "version": "0.1.0",
        },
        "config": {},
        "requirements": {"services": services},
        "role": "observer",
        "session": {},
    }


def _applied_command(
    projection,
    *,
    track_id: str = "arm",
    resource: ActuatorResource | None = None,
    controller: str = "joint.passthrough@1",
    command_space: str = "joint.position@1",
) -> AppliedTrackCommand:
    axes = projection.articulations[0].joint_names
    return AppliedTrackCommand(
        track_id=track_id,
        resource=resource or ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm")),
        controller=ControllerId(controller),
        command_space=CommandSpaceId(command_space),
        axes=axes,
        values=(0.1,) * len(axes),
        units=("rad",) * len(axes),
        frame=None,
    )


def _applied_frame(
    commands: tuple[AppliedTrackCommand, ...],
    *,
    generation: int = 1,
    apply_tick: int = 1,
    apply_sim_time_s: float = 1.0 / 240.0,
) -> AppliedControlFrame:
    return AppliedControlFrame(
        chunk_id="adapter-test",
        session_id="adapter-test",
        generation=generation,
        apply_tick=apply_tick,
        apply_sim_time_s=apply_sim_time_s,
        elapsed_s=0.0,
        commands=commands,
    )


def _off_thread(callable_):
    errors: list[BaseException] = []

    def invoke() -> None:
        try:
            callable_()
        except BaseException as error:
            errors.append(error)

    worker = threading.Thread(target=invoke, name="tests-unirobosim-off-authority")
    worker.start()
    worker.join(2)
    assert not worker.is_alive()
    assert len(errors) == 1
    return errors[0]


def test_forwarding_world_protocol_shape_is_complete_and_missing_member_is_rejected(plan_factory) -> None:
    class MissingCloseWorld(ForwardingWorld):
        close = None

    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = Provider()
    session = provider.open()
    negotiation = session.negotiate(projection.world_spec.requirements)
    assert negotiation.accepted
    inner = session.build(projection.world_spec)
    try:
        assert isinstance(ForwardingWorld(inner), World)
        assert not isinstance(MissingCloseWorld(inner), World)
    finally:
        session.close()


def test_runtime_lifecycle_state_cache_step_reset_and_cleanup(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = Provider()
    entry = EntryPoint(provider)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (entry,))
    runtime = RuntimeKernel(
        plan,
        adapter,
        run_id="unit-unirobosim",
        options=RuntimeOptions(step_pacing_seconds=0.0),
    )
    for observation_provider in observation_providers(projection):
        runtime.observations.register(observation_provider)
    try:
        prepared = runtime.prepare(timeout=2)
        assert (prepared.generation, prepared.tick, prepared.sim_time_seconds) == (1, 0, 0.0)
        assert entry.load_calls == provider.probe_calls == 1
        assert entry.factory_launch_profiles == ["headless"]
        diagnostics = adapter.diagnostics
        assert diagnostics["launch_profile"] == "headless"
        assert diagnostics["selected_entry_point"] == {
            "name": "pybullet",
            "group": "unirobosim.backends",
            "value": "unirobosim_pybullet:create_provider",
            "distribution": "unirobosim-pybullet",
            "version": "0.9.4",
        }
        assert diagnostics["provider_descriptor"]["contract_version"] == "v0alpha5"
        assert diagnostics["provider_descriptor"]["capabilities"]
        assert diagnostics["probe_report"] == {"available": True, "reason": None, "details": {}}
        assert [item["stage"] for item in diagnostics["runtime_diagnostics_trace"]] == [
            "provider.probed",
            "session.opened",
            "world.built",
        ]
        assert diagnostics["runtime_diagnostics_last"] == {
            "stage": "world.built",
            "provider_id": "bulletphysics.pybullet",
            "connection_mode": "direct",
            "live_worlds": 1,
            "native_clients": 1,
        }
        assert adapter.diagnostics["native_state_reads"] == 1
        world = runtime.world_state.latest_snapshot()
        observations = runtime.observations.latest_snapshot()
        assert world.captured_monotonic_ns == observations.captured_monotonic_ns
        assert np.asarray(world.values["robots.franka.joint_position"].value).shape == (7,)
        assert np.asarray(observations.values["robot.joint_position"].value).shape == (7,)
        assert adapter.diagnostics["native_state_reads"] == 1

        runtime.start(timeout=2)
        paused = runtime.pause(timeout=2)
        reads_before_step = adapter.diagnostics["native_state_reads"]
        stepped = runtime.single_step(timeout=2)
        assert stepped.tick == paused.tick + 1
        assert adapter.diagnostics["native_state_reads"] == reads_before_step + 1
        reads_before_reset = adapter.diagnostics["native_state_reads"]
        reset = runtime.reset(timeout=2)
        assert (reset.generation, reset.tick, reset.sim_time_seconds) == (2, 0, 0.0)
        assert adapter.diagnostics["native_state_reads"] == reads_before_reset + 1

        runtime.close(timeout=2)
        assert adapter.diagnostics["trace"][-3:] == (
            "world.close_attempted",
            "session.close_attempted",
            "close.complete",
        )
        assert adapter.diagnostics["world_close_attempts"] == 1
        assert adapter.diagnostics["session_close_attempts"] == 1
        assert adapter.diagnostics["runtime_diagnostics_last"] == {
            "stage": "session.close_attempted",
            "provider_id": "bulletphysics.pybullet",
            "connection_mode": "direct",
            "live_worlds": 0,
            "native_clients": 0,
        }
        assert not runtime.authority_thread_alive
    finally:
        runtime.close(timeout=2)


@pytest.mark.parametrize("backend", ["pybullet", "isaaclab"])
def test_mixed_axis_virtual_base_closes_planning_state_observation_and_control_units(
    plan_factory,
    backend: str,
) -> None:
    plan = plan_factory(
        backend=backend,
        joint_names=_MIXED_JOINT_NAMES,
        joint_units=dict(zip(_MIXED_JOINT_NAMES, _MIXED_JOINT_UNITS, strict=True)),
        groups=_MIXED_GROUPS,
        plugins={"planning_reader": _planning_reader_plugin()},
    )
    projection = project_execution_plan(plan)
    provider = WrappedWorldProvider(RecordingCommandWorld)
    if backend == "isaaclab":
        provider._descriptor = ProviderDescriptor(
            provider_id="nvidia.isaaclab",
            display_name="SDK-free Isaac Lab profile Provider",
            version="0.10.28",
            contract_version="v0alpha6",
            capabilities=CapabilitySet(FAKE_CAPABILITIES),
            supported_world_schema_versions=(
                "unirobosim.world/v0alpha4",
                "unirobosim.world/v0alpha5",
                "unirobosim.world/v0alpha6",
            ),
        )
        entry = EntryPoint(
            provider,
            name="isaaclab",
            value="unirobosim_isaaclab:create_easy_provider",
            dist=Distribution(name="unirobosim-isaaclab", version="0.10.28"),
        )
    else:
        entry = EntryPoint(provider)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (entry,))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    world = provider.sessions[0].returned_world
    assert isinstance(world, RecordingCommandWorld)
    try:
        capture = adapter._planning_capture()
        planning_entity = next(
            item for item in capture.catalog.entities if item.path == projection.articulations[0].path.value
        )
        planning_joints = {item.joint_id: item for item in capture.catalog.joints}
        planning_state = next(
            item for item in capture.state.articulations if item.entity_id == planning_entity.entity_id
        )
        assert tuple(planning_joints[item].authored_name for item in planning_entity.joint_ids) == _MIXED_JOINT_NAMES
        assert tuple(planning_joints[item].position_unit for item in planning_entity.joint_ids) == _MIXED_JOINT_UNITS
        assert planning_state.position_units == _MIXED_JOINT_UNITS

        state = adapter.read_world_state()
        assert "robots.franka.joint_position" not in state
        assert "robots.franka.joint_velocity" not in state
        assert len(state) == 26
        assert state["robots.franka.joint_position.virtual_base_x"].schema.unit == "m"
        assert state["robots.franka.joint_velocity.virtual_base_x"].schema.unit == "m/s"
        assert state["robots.franka.joint_position.virtual_base_yaw"].schema.unit == "rad"
        assert state["robots.franka.joint_velocity.virtual_base_yaw"].schema.unit == "rad/s"
        np.testing.assert_array_equal(
            adapter.read_observation("robots.franka", "robot.joint_position.virtual_base_x"),
            np.array([0.0]),
        )
        with pytest.raises(ObservationMissingError, match=r"robot\.joint_position"):
            adapter.read_observation("robots.franka", "robot.joint_position")

        resource = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("whole"))
        values = tuple(0.05 * (index + 1) for index in range(len(_MIXED_JOINT_NAMES)))
        command = AppliedTrackCommand(
            track_id="whole",
            resource=resource,
            controller=ControllerId("joint.passthrough@1"),
            command_space=CommandSpaceId("joint.trajectory_point@1"),
            axes=_MIXED_JOINT_NAMES,
            values=values,
            units=_MIXED_JOINT_UNITS,
            frame=None,
        )
        wrong = replace(command, units=("rad",) * len(_MIXED_JOINT_NAMES))
        with pytest.raises(ControlBackendError, match="axes/values/units/frame are invalid"):
            adapter.apply_control(_applied_frame((wrong,)))
        assert world.commands == []

        adapter.apply_control(_applied_frame((command,)))
        assert len(world.commands) == 1
        native = world.commands[0]
        assert native.target_units == _MIXED_JOINT_UNITS
        assert native.degree_of_freedom_indices == tuple(range(13))
        adapter.step()
        stepped = adapter.read_world_state()
        for index, joint in enumerate(_MIXED_JOINT_NAMES):
            np.testing.assert_allclose(
                stepped[f"robots.franka.joint_position.{joint}"].value,
                np.array([values[index]]),
            )

        adapter.apply_terminal(ResourceSet((resource,)), TerminalPolicy.ZERO)
        assert world.commands[-1].target_units == _MIXED_JOINT_UNITS
        assert world.commands[-1].targets.rows() == ((0.0,) * 13,)
    finally:
        adapter.close()


def test_planning_axis_validation_allows_native_joints_outside_projected_controls(
    plan_factory,
) -> None:
    plan = plan_factory(
        backend="isaaclab",
        joint_names=_MIXED_JOINT_NAMES,
        joint_units=dict(zip(_MIXED_JOINT_NAMES, _MIXED_JOINT_UNITS, strict=True)),
        groups=_MIXED_GROUPS,
        plugins={"planning_reader": _planning_reader_plugin()},
    )
    projection = project_execution_plan(plan)
    projected_entity = projection.world_spec.entities[0]
    native_entity = replace(
        projected_entity,
        joint_names=("native_only_fixed_or_mimic", *projected_entity.joint_names),
        initial_joint_positions=(0.0, *projected_entity.initial_joint_positions),
        joint_position_units=("rad", *projected_entity.joint_position_units),
    )
    native_spec = replace(projection.world_spec, entities=(native_entity,))
    session = FakeProvider().open()
    world = session.build(native_spec, build_input=projection.build_input)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: ())
    try:
        catalog = world.planning_scene_catalog()
        state = world.planning_scene_state()
        native_catalog_entity = next(item for item in catalog.entities if item.path == projected_entity.path.value)
        native_articulation = next(
            item for item in state.articulations if item.entity_id == native_catalog_entity.entity_id
        )
        assert len(native_articulation.joint_ids) == len(projected_entity.joint_names) + 1
        adapter._validate_planning_axis_units(catalog, state)

        def rebuilt_catalog(joints):
            return type(catalog).build(
                catalog.provider_id,
                catalog.world_id,
                catalog.generation,
                catalog.environment_index,
                catalog.catalog_revision,
                catalog.geometry_revision,
                catalog.entities,
                catalog.links,
                tuple(joints),
                catalog.frames,
                catalog.geometries,
            )

        projected_name = "virtual_base_yaw"
        missing = rebuilt_catalog(
            replace(joint, authored_name="renamed_projected_joint") if joint.authored_name == projected_name else joint
            for joint in catalog.joints
        )
        duplicate = rebuilt_catalog(
            replace(joint, authored_name=projected_name)
            if joint.authored_name == "native_only_fixed_or_mimic"
            else joint
            for joint in catalog.joints
        )
        fixed = rebuilt_catalog(
            replace(joint, joint_type="fixed", lower=None, upper=None)
            if joint.authored_name == projected_name
            else joint
            for joint in catalog.joints
        )
        for invalid in (missing, duplicate, fixed):
            invalid_state = replace(state, catalog_content_sha256=invalid.content_sha256)
            with pytest.raises(RuntimeInvariantError, match="PLANNING_SCENE_INCOMPLETE"):
                adapter._validate_planning_axis_units(invalid, invalid_state)
    finally:
        world.close()
        session.close()


def test_provider_origin_diagnostics_are_lowered_to_exact_portable_builtins(plan_factory) -> None:
    native = object()

    class CarrierTickWorld(WorldProxy):
        @property
        def tick(self) -> Tick:
            inner = self.inner.tick
            result = Tick(inner.step_index, inner.sim_time_seconds)
            object.__setattr__(result, "step_index", _NativeInt(inner.step_index, native))
            object.__setattr__(result, "sim_time_seconds", _NativeFloat(inner.sim_time_seconds, native))
            return result

    base = descriptor()
    declarations = []
    for declaration in base.capabilities:
        if declaration.capability.value == "runtime.diagnostics@1":
            declarations.append(
                CapabilityDeclaration(
                    CapabilityId(_NativeString(declaration.capability.value, native)),
                    FrozenMap({_NativeString("sample_limit", native): _NativeInt(7, native)}),
                    (_NativeString("portable snapshots only", native),),
                )
            )
        else:
            declarations.append(declaration)
    carrier_descriptor = ProviderDescriptor(
        provider_id=_NativeString(base.provider_id, native),
        display_name=_NativeString(base.display_name, native),
        version=_NativeString(base.version, native),
        contract_version=_NativeString(base.contract_version, native),
        capabilities=CapabilitySet(declarations),
        supported_world_schema_versions=base.supported_world_schema_versions,
        metadata=FrozenMap(
            {
                _NativeString("owner", native): _NativeString("provider", native),
                _NativeString("revision", native): _NativeInt(7, native),
            }
        ),
    )

    class CarrierProvider(WrappedWorldProvider):
        def __init__(self) -> None:
            super().__init__(CarrierTickWorld)
            self._descriptor = carrier_descriptor

        def probe(self) -> ProbeReport:
            self.probe_calls += 1
            return ProbeReport(
                self.descriptor,
                True,
                _NativeString("available", native),
                FrozenMap(
                    {
                        _NativeString("attempt", native): _NativeInt(1, native),
                        _NativeString("latency", native): _NativeFloat(0.25, native),
                    }
                ),
            )

        def runtime_diagnostics(self) -> RuntimeDiagnostics:
            live_worlds = sum(session.state.value == "ready" for session in self.sessions)
            result = RuntimeDiagnostics(base.provider_id, "direct", live_worlds, live_worlds)
            object.__setattr__(result, "provider_id", _NativeString(base.provider_id, native))
            object.__setattr__(result, "connection_mode", _NativeString("direct", native))
            object.__setattr__(result, "live_worlds", _NativeInt(live_worlds, native))
            object.__setattr__(result, "native_clients", _NativeInt(live_worlds, native))
            return result

    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = CarrierProvider()
    entry = EntryPoint(provider)
    entry.name = _NativeString("pybullet", native)
    entry.value = _NativeString("unirobosim_pybullet:create_provider", native)
    entry.dist = Distribution(
        name=_NativeString("unirobosim-pybullet", native),
        version=_NativeString("0.9.4", native),
    )
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (entry,))
    try:
        adapter.prepare(plan, seed=projection.initial_generation_seed)
        diagnostics = adapter.diagnostics
        _assert_exact_portable_graph(diagnostics, native)
        capability = next(
            item for item in diagnostics["provider_descriptor"]["capabilities"] if item["id"] == "runtime.diagnostics@1"
        )
        assert capability == {
            "id": "runtime.diagnostics@1",
            "properties": {"sample_limit": 7},
            "limitations": ["portable snapshots only"],
        }
        assert diagnostics["probe_report"] == {
            "available": True,
            "reason": "available",
            "details": {"attempt": 1, "latency": 0.25},
        }
        assert diagnostics["native_origin_step"] == 0
        assert diagnostics["native_origin_time_s"] == 0.0
        assert diagnostics["runtime_diagnostics_last"]["live_worlds"] == 1
    finally:
        adapter.close()


def test_all_adapter_operations_reject_off_authority_with_bounded_portable_evidence(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(Provider()),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    axes = projection.articulations[0].joint_names
    resource = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm"))
    command = AppliedTrackCommand(
        track_id="arm",
        resource=resource,
        controller=ControllerId("joint.passthrough@1"),
        command_space=CommandSpaceId("joint.position@1"),
        axes=axes,
        values=(0.1,) * 7,
        units=("rad",) * 7,
        frame=None,
    )
    frame = AppliedControlFrame(
        chunk_id="off-authority",
        session_id="off-authority",
        generation=1,
        apply_tick=1,
        apply_sim_time_s=1.0 / 240.0,
        elapsed_s=0.0,
        commands=(command,),
    )
    operations = (
        ("prepare", lambda: adapter.prepare(plan, seed=projection.initial_generation_seed), RuntimeInvariantError),
        ("reset", lambda: adapter.reset(seed=19), RuntimeInvariantError),
        ("step", adapter.step, RuntimeInvariantError),
        ("read_world_state", adapter.read_world_state, RuntimeInvariantError),
        (
            "read_observation",
            lambda: adapter.read_observation("robots.franka", "robot.joint_position"),
            RuntimeInvariantError,
        ),
        ("apply_control", lambda: adapter.apply_control(frame), ControlBackendError),
        (
            "apply_terminal",
            lambda: adapter.apply_terminal(ResourceSet((resource,)), TerminalPolicy.HOLD),
            ControlBackendError,
        ),
        (
            "controller_converged",
            lambda: adapter.controller_converged(ControllerId("joint.passthrough@1"), resource),
            ControlBackendError,
        ),
        ("close", adapter.close, RuntimeInvariantError),
    )
    try:
        for operation, call, error_type in operations:
            error = _off_thread(call)
            assert isinstance(error, error_type)
            assert "backend=pybullet" in str(error)
            assert operation in str(error)
            assert isinstance(error.__cause__, ThreadAffinityError)

        diagnostics = adapter.diagnostics
        evidence = diagnostics["authority_rejections"]
        assert [item["operation"] for item in evidence] == [item[0] for item in operations]
        assert all(item["backend"] == "pybullet" for item in evidence)
        assert all(item["owner_thread_id"] == threading.get_ident() for item in evidence)
        assert all(item["caller_thread_id"] != item["owner_thread_id"] for item in evidence)
        assert diagnostics["authority_rejection_dropped"] == 0

        capacity = diagnostics["authority_rejection_capacity"]

        def overflow_rejections() -> None:
            for _ in range(capacity + 5):
                with pytest.raises(RuntimeInvariantError):
                    adapter.step()
            raise StopIteration("overflow exercise complete")

        overflow_error = _off_thread(overflow_rejections)
        assert isinstance(overflow_error, StopIteration)
        bounded = adapter.diagnostics
        assert bounded["authority_rejection_retained"] == capacity
        assert len(bounded["authority_rejections"]) == capacity
        assert bounded["authority_rejection_dropped"] == len(operations) + 5
        assert all(item["operation"] == "step" for item in bounded["authority_rejections"][-5:])
    finally:
        adapter.close()


def test_missing_and_duplicate_alias_fail_before_load(plan_factory) -> None:
    plan = plan_factory()
    missing = adapter_for(plan, ())
    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.discovery.*unirobosim-pybullet"):
        missing.prepare(plan, seed=project_execution_plan(plan).initial_generation_seed)

    first = EntryPoint(Provider())
    second = EntryPoint(Provider())
    duplicate = adapter_for(plan, (first, second))
    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.discovery.*ambiguous"):
        duplicate.prepare(plan, seed=project_execution_plan(plan).initial_generation_seed)
    assert first.load_calls == second.load_calls == 0


def test_legacy_zero_argument_factory_has_explicit_upgrade_error(plan_factory) -> None:
    class LegacyEntryPoint:
        name = "pybullet"
        value = "unirobosim_pybullet:create_provider"
        group = "unirobosim.backends"
        dist = Distribution()

        def __init__(self, provider: Provider) -> None:
            self.provider = provider

        def load(self):
            return lambda: self.provider

    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = Provider()
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (LegacyEntryPoint(provider),))

    with pytest.raises(RuntimeInvariantError, match="must accept the keyword argument 'launch_profile'") as caught:
        adapter.prepare(plan, seed=projection.initial_generation_seed)

    assert caught.value.__cause__ is None
    assert provider.probe_calls == 0
    assert provider.sessions == []


def test_visible_pybullet_projection_and_runtime_diagnostics_use_gui_mode(plan_factory) -> None:
    plan = plan_factory(launch_profile="visible")
    projection = project_execution_plan(plan)
    provider = GuiProvider()
    entry = EntryPoint(provider)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (entry,))

    assert projection.backend.runtime_connection_mode == "gui"
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    try:
        assert entry.factory_launch_profiles == ["visible"]
        assert adapter.diagnostics["launch_profile"] == "visible"
        assert adapter.diagnostics["runtime_diagnostics_last"] == {
            "stage": "world.built",
            "provider_id": "bulletphysics.pybullet",
            "connection_mode": "gui",
            "live_worlds": 1,
            "native_clients": 1,
        }
    finally:
        adapter.close()


@pytest.mark.parametrize(
    ("entity_id", "provider_key"),
    [
        ("robots.unknown", "robot.joint_position"),
        ("robots.franka", "robot.unknown"),
    ],
)
def test_unknown_observation_pair_is_typed_without_native_read(plan_factory, entity_id: str, provider_key: str) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(Provider()),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    try:
        with pytest.raises(ObservationMissingError, match=f"{entity_id}:{provider_key}"):
            adapter.read_observation(entity_id, provider_key)
        assert adapter.diagnostics["native_state_reads"] == 0
    finally:
        adapter.close()


@pytest.mark.parametrize(
    ("value", "distribution", "version"),
    [
        ("attacker:create_provider", "unirobosim-pybullet", "0.9.4"),
        ("unirobosim_pybullet:create_provider", "other-distribution", "0.9.4"),
        ("unirobosim_pybullet:create_provider", "unirobosim-pybullet", "9.9.9"),
    ],
)
def test_entry_point_provenance_mismatch_fails_before_load(
    plan_factory, value: str, distribution: str, version: str
) -> None:
    plan = plan_factory()
    entry = EntryPoint(Provider(), value=value, dist=Distribution(distribution, version))
    adapter = adapter_for(plan, (entry,))

    with pytest.raises(RuntimeInvariantError, match="differs from frozen alias metadata"):
        adapter.prepare(plan, seed=project_execution_plan(plan).initial_generation_seed)

    assert entry.load_calls == 0


@pytest.mark.parametrize("backend", ("pybullet", "mujoco"))
def test_adapter_release_gate_rejects_092_and_accepts_093(plan_factory, backend: str) -> None:
    plan = plan_factory(backend=backend)
    alias = backend_alias(backend)
    provider = Provider(provider_descriptor=descriptor(provider_id=alias.provider_id))
    legacy = EntryPoint(
        provider,
        name=alias.alias,
        value=alias.entry_point_value,
        dist=Distribution(alias.distribution, "0.9.2"),
    )
    rejected = adapter_for(plan, (legacy,))

    with pytest.raises(RuntimeInvariantError, match="differs from frozen alias metadata"):
        rejected.prepare(plan, seed=project_execution_plan(plan).initial_generation_seed)

    assert legacy.load_calls == 0

    current = EntryPoint(
        provider,
        name=alias.alias,
        value=alias.entry_point_value,
        dist=Distribution(alias.distribution, "0.9.4"),
    )
    accepted = adapter_for(plan, (current,))
    accepted.prepare(plan, seed=project_execution_plan(plan).initial_generation_seed)
    try:
        assert current.load_calls == 1
        assert accepted.diagnostics["selected_entry_point"]["version"] == "0.9.4"
    finally:
        accepted.close()


def test_descriptor_mismatch_fails_before_open(plan_factory) -> None:
    plan = plan_factory()
    provider = Provider(provider_descriptor=descriptor(provider_id="other.provider"))
    entry = EntryPoint(provider)
    adapter = adapter_for(plan, (entry,))
    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.provider.*pinned"):
        adapter.prepare(plan, seed=project_execution_plan(plan).initial_generation_seed)
    assert provider.sessions == []


def test_required_runtime_diagnostics_failure_before_open_does_not_park_cleanup(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = InvalidRuntimeDiagnosticsProvider()
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))

    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.runtime_diagnostics") as caught:
        adapter.prepare(plan, seed=projection.initial_generation_seed)

    assert type(caught.value.__cause__).__name__ == "ValidationError"
    assert provider.sessions == []
    assert adapter.diagnostics["runtime_diagnostics_trace"] == ()
    assert not adapter.diagnostics["provider_open_entered"]
    adapter.close()
    assert adapter.diagnostics["state"] == "closed"


@pytest.mark.parametrize(
    ("provider_type", "message"),
    (
        (UnexpectedConnectionModeProvider, "connection mode differs"),
        (LeakingProbeProvider, "reported 1 native clients; expected 0"),
    ),
)
def test_pinned_runtime_diagnostics_profile_rejects_inconsistent_probe_evidence(
    plan_factory, provider_type, message: str
) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = provider_type()
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))

    with pytest.raises(RuntimeInvariantError, match=message):
        adapter.prepare(plan, seed=projection.initial_generation_seed)

    assert provider.sessions == []
    assert adapter.diagnostics["runtime_diagnostics_trace"] == ()
    assert not adapter.diagnostics["provider_open_entered"]
    adapter.close()
    assert adapter.diagnostics["state"] == "closed"


@pytest.mark.parametrize("mode", ["duplicate", "optional_issue"])
def test_negotiation_must_be_exact_unique_and_issue_free_before_build(plan_factory, mode: str) -> None:
    plan = plan_factory()
    provider = AdversarialNegotiationProvider(mode=mode)
    adapter = adapter_for(plan, (EntryPoint(provider),))

    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.negotiate.*exact requirements"):
        adapter.prepare(plan, seed=project_execution_plan(plan).initial_generation_seed)

    assert len(provider.sessions) == 1
    session = provider.sessions[0]
    assert isinstance(session, AdversarialNegotiationSession)
    assert session.build_calls == 0
    assert session.state.value == "closed"
    assert adapter.diagnostics["session_close_attempts"] == 1


def test_build_failure_closes_open_session_once(plan_factory) -> None:
    plan = plan_factory()
    provider = Provider(build_failures=1)
    adapter = adapter_for(plan, (EntryPoint(provider),))
    with pytest.raises(RuntimeInvariantError) as caught:
        adapter.prepare(plan, seed=project_execution_plan(plan).initial_generation_seed)
    assert "unirobosim.build" in str(caught.value)
    assert type(caught.value.__cause__).__name__ == "WorldBuildError"
    assert len(provider.sessions) == 1
    assert provider.sessions[0].state.value == "closed"
    assert adapter.diagnostics["session_close_attempts"] == 1
    adapter.close()
    assert adapter.diagnostics["session_close_attempts"] == 1


def test_asset_is_rehashed_on_authority_immediately_before_build(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    asset = Path(projection.articulations[0].asset_path)
    asset.write_text("<robot name='mutated-after-projection'/>", encoding="utf-8")
    provider = CountingProvider()
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))

    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.asset_revalidation.*digest changed"):
        adapter.prepare(plan, seed=projection.initial_generation_seed)

    assert len(provider.sessions) == 1
    session = provider.sessions[0]
    assert isinstance(session, CountingSession)
    assert session.build_calls == 0
    assert session.state.value == "closed"
    assert adapter.diagnostics["session_close_attempts"] == 1


def test_isaaclab_usd_passes_backend_profile_revalidation_before_fake_build(plan_factory) -> None:
    plan = plan_factory(backend="isaaclab")
    projection = project_execution_plan(plan)
    adapter, provider = _isaaclab_adapter(projection)

    try:
        prepared = adapter.prepare(plan, seed=projection.initial_generation_seed)
        assert (prepared.step_index, prepared.sim_time_seconds) == (0, 0.0)
        assert projection.articulations[0].asset_media_type == "model/vnd.usd"
        assert len(provider.sessions) == 1
        assert provider.sessions[0].build_calls == 1
        assert "assets.revalidated" in adapter.diagnostics["trace"]
    finally:
        adapter.close()


def test_isaaclab_usd_is_rehashed_after_projection_and_before_fake_build(plan_factory) -> None:
    plan = plan_factory(backend="isaaclab")
    projection = project_execution_plan(plan)
    Path(projection.articulations[0].asset_path).write_bytes(b"mutated-after-projection")
    adapter, provider = _isaaclab_adapter(projection)

    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.asset_revalidation.*digest changed"):
        adapter.prepare(plan, seed=projection.initial_generation_seed)

    assert len(provider.sessions) == 1
    assert provider.sessions[0].build_calls == 0
    assert provider.sessions[0].state.value == "closed"
    adapter.close()


def test_isaaclab_projected_media_suffix_and_provenance_tampering_fail_before_build(
    plan_factory,
    tmp_path: Path,
) -> None:
    plan = plan_factory(backend="isaaclab")
    projection = project_execution_plan(plan)
    articulation = projection.articulations[0]
    source = Path(articulation.asset_path)
    wrong_suffix = (tmp_path / "droid.urdf").resolve()
    wrong_suffix.write_bytes(source.read_bytes())
    wrong_uri_world = replace(
        projection.world_spec,
        entities=(replace(projection.world_spec.entities[0], asset_uri="file:///wrong/droid.usdc"),),
    )
    cases = {
        "media": (
            replace(articulation, asset_media_type="model/vnd.urdf+xml"),
            projection.world_spec,
            "media type changed",
        ),
        "suffix": (
            replace(
                articulation,
                asset_path=str(wrong_suffix),
                asset_requested_uri=str(wrong_suffix),
                asset_resolved_uri=wrong_suffix.as_uri(),
            ),
            projection.world_spec,
            "canonical regular .usd/.usda/.usdc",
        ),
        "digest": (
            replace(articulation, asset_sha256="0" * 64),
            projection.world_spec,
            "digest changed",
        ),
        "requested_uri": (
            replace(articulation, asset_requested_uri=""),
            projection.world_spec,
            "provenance changed",
        ),
        "resolved_uri": (
            replace(articulation, asset_resolved_uri="https://invalid.example/droid.usdc"),
            projection.world_spec,
            "provenance changed",
        ),
        "cache_hit": (
            replace(articulation, asset_cache_hit=False),
            projection.world_spec,
            "provenance changed",
        ),
        "world_uri": (
            articulation,
            wrong_uri_world,
            "URI differs from the WorldSpec",
        ),
    }

    for name, (candidate, world_spec, message) in cases.items():
        tampered = replace(projection, articulations=(candidate,), world_spec=world_spec)
        adapter, provider = _isaaclab_adapter(tampered)
        with pytest.raises(RuntimeInvariantError, match=message):
            adapter.prepare(plan, seed=tampered.initial_generation_seed)
        assert len(provider.sessions) == 1, name
        assert provider.sessions[0].build_calls == 0, name
        assert provider.sessions[0].state.value == "closed", name
        adapter.close()


def test_session_is_owned_before_hostile_descriptor_is_read(plan_factory) -> None:
    plan = plan_factory()
    provider = HostileSessionProvider()
    adapter = adapter_for(plan, (EntryPoint(provider),))

    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.session.descriptor") as caught:
        adapter.prepare(plan, seed=project_execution_plan(plan).initial_generation_seed)

    assert isinstance(caught.value.__cause__, ValueError)
    assert "hostile descriptor getter" in str(caught.value.__cause__)
    assert len(provider.sessions) == 1
    session = provider.sessions[0]
    assert isinstance(session, HostileDescriptorSession)
    assert session.close_calls == 1
    assert session.state.value == "closed"
    assert adapter.diagnostics["session_close_attempts"] == 1


def test_foreign_live_world_identity_fails_before_resolve_and_closes_once(plan_factory) -> None:
    plan = plan_factory()
    provider = WrappedWorldProvider(ForeignIdentityWorld)
    adapter = adapter_for(plan, (EntryPoint(provider),))

    with pytest.raises(RuntimeInvariantError, match="live identity differs"):
        adapter.prepare(plan, seed=project_execution_plan(plan).initial_generation_seed)

    session = provider.sessions[0]
    assert isinstance(session, WrappedWorldSession)
    assert isinstance(session.returned_world, ForeignIdentityWorld)
    assert session.returned_world.close_calls == 1
    assert adapter.diagnostics["world_close_attempts"] == adapter.diagnostics["session_close_attempts"] == 1
    assert not any(item.startswith("entity.resolved") for item in adapter.diagnostics["trace"])


def test_world_is_owned_before_hostile_identity_property_is_read(plan_factory) -> None:
    plan = plan_factory()
    provider = WrappedWorldProvider(HostileIdentityWorld)
    adapter = adapter_for(plan, (EntryPoint(provider),))

    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.build.identity") as caught:
        adapter.prepare(plan, seed=project_execution_plan(plan).initial_generation_seed)

    assert isinstance(caught.value.__cause__, ValueError)
    assert "hostile world identity getter" in str(caught.value.__cause__)
    session = provider.sessions[0]
    assert isinstance(session, WrappedWorldSession)
    assert isinstance(session.returned_world, HostileIdentityWorld)
    assert session.returned_world.close_calls == 1
    assert adapter.diagnostics["world_close_attempts"] == adapter.diagnostics["session_close_attempts"] == 1


def test_late_hostile_identity_getter_is_typed_at_resolve_and_closes_once(plan_factory) -> None:
    plan = plan_factory()
    provider = WrappedWorldProvider(LateHostileResolveIdentityWorld)
    adapter = adapter_for(plan, (EntryPoint(provider),))

    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.resolve.identity") as caught:
        adapter.prepare(plan, seed=project_execution_plan(plan).initial_generation_seed)

    assert isinstance(caught.value.__cause__, ValueError)
    assert "late hostile" in str(caught.value.__cause__)
    session = provider.sessions[0]
    assert isinstance(session, WrappedWorldSession)
    world = session.returned_world
    assert isinstance(world, LateHostileResolveIdentityWorld)
    assert world.close_calls == 1
    assert adapter.diagnostics["world_close_attempts"] == adapter.diagnostics["session_close_attempts"] == 1


def test_build_capability_fingerprint_mismatch_fails_before_resolve(plan_factory) -> None:
    plan = plan_factory()
    provider = WrappedWorldProvider(BadCapabilityFingerprintWorld)
    adapter = adapter_for(plan, (EntryPoint(provider),))

    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.build.*fingerprint"):
        adapter.prepare(plan, seed=project_execution_plan(plan).initial_generation_seed)

    session = provider.sessions[0]
    assert isinstance(session, WrappedWorldSession)
    world = session.returned_world
    assert isinstance(world, BadCapabilityFingerprintWorld)
    assert world.resolve_calls == 0
    assert world.close_calls == 1
    assert adapter.diagnostics["world_close_attempts"] == adapter.diagnostics["session_close_attempts"] == 1


def test_reset_resolve_failure_clears_old_state_handles_and_targets(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = WrappedWorldProvider(ResolveAfterResetFailureWorld)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    adapter.read_world_state()
    axes = projection.articulations[0].joint_names
    resource = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm"))
    adapter.apply_control(
        AppliedControlFrame(
            chunk_id="before-reset",
            session_id="direct-test",
            generation=1,
            apply_tick=1,
            apply_sim_time_s=1.0 / 240.0,
            elapsed_s=0.0,
            commands=(
                AppliedTrackCommand(
                    track_id="arm",
                    resource=resource,
                    controller=ControllerId("joint.passthrough@1"),
                    command_space=CommandSpaceId("joint.position@1"),
                    axes=axes,
                    values=(0.1,) * 7,
                    units=("rad",) * 7,
                    frame=None,
                ),
            ),
        )
    )
    assert adapter.diagnostics["live_entity_count"] == 1
    assert adapter.diagnostics["state_cache_entry_count"] == 1
    assert adapter.diagnostics["persistent_target_count"] == 1

    with pytest.raises(RuntimeInvariantError, match="resolve failed") as caught:
        adapter.reset(seed=123)

    assert isinstance(caught.value.__cause__, RuntimeError)
    assert adapter.diagnostics["state"] == "failed"
    assert adapter.diagnostics["generation"] == 1
    assert adapter.diagnostics["live_entity_count"] == 0
    assert adapter.diagnostics["state_cache_entry_count"] == 0
    assert adapter.diagnostics["persistent_target_count"] == 0
    adapter.close()
    assert adapter.diagnostics["world_close_attempts"] == adapter.diagnostics["session_close_attempts"] == 1


def test_hold_terminal_validates_resource_without_native_application(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = Provider()
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    unknown = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("gripper"))

    with pytest.raises(ControlBackendError, match="resource group is unknown"):
        adapter.apply_terminal(ResourceSet((unknown,)), TerminalPolicy.HOLD)

    assert adapter.diagnostics["native_commands"] == 0
    assert "terminal.hold" not in adapter.diagnostics["trace"]
    adapter.close()


def test_hold_preserves_target_and_zero_emits_explicit_seven_axis_command(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = WrappedWorldProvider(RecordingCommandWorld)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    resource = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm"))
    world = provider.sessions[0].returned_world
    assert isinstance(world, RecordingCommandWorld)
    try:
        adapter.apply_control(_applied_frame((_applied_command(projection),)))
        assert len(world.commands) == 1
        assert adapter.diagnostics["persistent_target_count"] == 1

        adapter.apply_terminal(ResourceSet((resource,)), TerminalPolicy.HOLD)
        assert len(world.commands) == 1
        assert adapter.diagnostics["persistent_target_count"] == 1

        adapter.apply_terminal(ResourceSet((resource,)), TerminalPolicy.ZERO)
        assert len(world.commands) == 2
        zero = world.commands[-1]
        assert zero.mode.value == "position"
        assert zero.targets.shape == (1, 7)
        assert zero.targets.rows() == ((0.0,) * 7,)
        assert zero.environment_indices == (0,)
        assert zero.degree_of_freedom_indices == tuple(range(7))
        assert adapter.diagnostics["native_commands"] == 2
        assert adapter.diagnostics["persistent_target_count"] == 1
    finally:
        adapter.close()


def test_multi_command_frame_queues_non_overlapping_resources_before_one_step(plan_factory) -> None:
    axes = tuple(f"panda_joint{index}" for index in range(1, 8))
    groups = {"arm_a": list(axes[:3]), "arm_b": list(axes[3:])}
    plan = plan_factory(groups=groups)
    projection = project_execution_plan(plan)
    provider = WrappedWorldProvider(RecordingCommandWorld)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    world = provider.sessions[0].returned_world
    assert isinstance(world, RecordingCommandWorld)
    first = AppliedTrackCommand(
        track_id="arm-a",
        resource=ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm_a")),
        controller=ControllerId("joint.passthrough@1"),
        command_space=CommandSpaceId("joint.position@1"),
        axes=axes[:3],
        values=(0.1,) * 3,
        units=("rad",) * 3,
        frame=None,
    )
    second = AppliedTrackCommand(
        track_id="arm-b",
        resource=ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm_b")),
        controller=ControllerId("joint.passthrough@1"),
        command_space=CommandSpaceId("joint.position@1"),
        axes=axes[3:],
        values=(0.2,) * 4,
        units=("rad",) * 4,
        frame=None,
    )
    try:
        adapter.apply_control(_applied_frame((first, second)))
        assert len(world.commands) == 2
        assert world.tick.step_index == 0
        assert adapter.diagnostics["native_commands"] == 2
        assert adapter.diagnostics["persistent_target_count"] == 2
        assert tuple(item["resource"] for item in adapter.diagnostics["applied_control_trace"]) == (
            "robots.franka:arm_a",
            "robots.franka:arm_b",
        )

        stepped = adapter.step()
        assert stepped.step_index == world.tick.step_index == 1
        state = adapter.read_world_state()
        np.testing.assert_allclose(
            state["robots.franka.joint_position"].value,
            np.array((0.1,) * 3 + (0.2,) * 4),
        )
    finally:
        adapter.close()


def test_invalid_later_command_rejects_complete_frame_before_any_native_application(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = WrappedWorldProvider(RecordingCommandWorld)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    world = provider.sessions[0].returned_world
    assert isinstance(world, RecordingCommandWorld)
    first = _applied_command(projection, track_id="arm")
    second = _applied_command(
        projection,
        track_id="missing-group",
        resource=ActuatorResource(EntityId("robots.franka"), ResourceGroupId("missing")),
    )
    try:
        with pytest.raises(ControlBackendError, match="resource group is unknown"):
            adapter.apply_control(_applied_frame((first, second)))
        assert world.commands == []
        assert adapter.diagnostics["native_commands"] == 0
        assert adapter.diagnostics["persistent_target_count"] == 0
        assert adapter.diagnostics["applied_control_trace"] == ()
    finally:
        adapter.close()


def test_overlapping_physical_degrees_reject_complete_frame_before_native_application(plan_factory) -> None:
    axes = tuple(f"panda_joint{index}" for index in range(1, 8))
    groups = {"arm_a": list(axes[:4]), "arm_b": list(axes[3:])}
    plan = plan_factory(groups=groups)
    projection = project_execution_plan(plan)
    provider = WrappedWorldProvider(RecordingCommandWorld)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    world = provider.sessions[0].returned_world
    assert isinstance(world, RecordingCommandWorld)
    first = AppliedTrackCommand(
        track_id="arm-a",
        resource=ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm_a")),
        controller=ControllerId("joint.passthrough@1"),
        command_space=CommandSpaceId("joint.position@1"),
        axes=axes[:4],
        values=(0.1,) * 4,
        units=("rad",) * 4,
        frame=None,
    )
    second = AppliedTrackCommand(
        track_id="arm-b",
        resource=ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm_b")),
        controller=ControllerId("joint.passthrough@1"),
        command_space=CommandSpaceId("joint.position@1"),
        axes=axes[3:],
        values=(0.2,) * 4,
        units=("rad",) * 4,
        frame=None,
    )
    try:
        with pytest.raises(ControlBackendError, match="overlap physical articulation"):
            adapter.apply_control(_applied_frame((first, second)))
        assert world.commands == []
        assert adapter.diagnostics["native_commands"] == 0
    finally:
        adapter.close()


def test_second_native_queue_failure_fails_closed_without_claiming_atomic_rollback(plan_factory) -> None:
    axes = tuple(f"panda_joint{index}" for index in range(1, 8))
    groups = {"arm_a": list(axes[:3]), "arm_b": list(axes[3:])}
    plan = plan_factory(groups=groups)
    projection = project_execution_plan(plan)
    provider = WrappedWorldProvider(FailingSecondCommandWorld)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    world = provider.sessions[0].returned_world
    assert isinstance(world, FailingSecondCommandWorld)
    first = AppliedTrackCommand(
        track_id="arm-a",
        resource=ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm_a")),
        controller=ControllerId("joint.passthrough@1"),
        command_space=CommandSpaceId("joint.position@1"),
        axes=axes[:3],
        values=(0.1,) * 3,
        units=("rad",) * 3,
        frame=None,
    )
    second = AppliedTrackCommand(
        track_id="arm-b",
        resource=ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm_b")),
        controller=ControllerId("joint.passthrough@1"),
        command_space=CommandSpaceId("joint.position@1"),
        axes=axes[3:],
        values=(0.2,) * 4,
        units=("rad",) * 4,
        frame=None,
    )
    try:
        with pytest.raises(
            ControlBackendError,
            match="failed after 1 of 2 submissions; rollback is unavailable and adapter is failed",
        ) as caught:
            adapter.apply_control(_applied_frame((first, second)))
        assert isinstance(caught.value.__cause__, CommandError)
        assert world.command_attempts == 2
        assert len(world.commands) == 1
        assert adapter.diagnostics["state"] == "failed"
        assert adapter.diagnostics["native_commands"] == 1
        assert adapter.diagnostics["persistent_target_count"] == 0
        assert adapter.diagnostics["applied_control_trace"] == ()
        assert adapter.diagnostics["trace"][-1] == "control.partial_native_submission"
        with pytest.raises(RuntimeInvariantError, match="adapter is not prepared"):
            adapter.step()
    finally:
        adapter.close()


def test_native_command_error_is_chained_as_control_backend_error(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = WrappedWorldProvider(FailingCommandWorld)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    world = provider.sessions[0].returned_world
    assert isinstance(world, FailingCommandWorld)
    try:
        with pytest.raises(ControlBackendError, match="native articulation command failed") as caught:
            adapter.apply_control(_applied_frame((_applied_command(projection),)))
        assert isinstance(caught.value.__cause__, CommandError)
        assert caught.value.__cause__.operation == "world.apply_articulation_command"
        assert world.command_attempts == 1
        assert adapter.diagnostics["native_commands"] == 0
        assert adapter.diagnostics["applied_control_trace"] == ()
    finally:
        adapter.close()


def test_native_state_overflow_is_typed_and_composed_prepare_cleans_up(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = WrappedWorldProvider(OverflowStateWorld)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    runtime = RuntimeKernel(
        plan,
        adapter,
        run_id="overflow-state",
        options=RuntimeOptions(step_pacing_seconds=0.0),
    )

    with pytest.raises(RuntimeInvariantError, match="cannot be converted to float64") as caught:
        runtime.prepare(timeout=2)

    assert isinstance(caught.value.__cause__, OverflowError)
    assert runtime.state.value == "failed"
    assert adapter.diagnostics["state"] == "closed"
    assert runtime.close(timeout=2).state.value == "closed"
    assert not runtime.authority_thread_alive


def test_session_cleanup_recovers_native_resources_after_direct_world_close_failure(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = WrappedWorldProvider(FailingCloseWorld)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)

    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.cleanup") as caught:
        adapter.close()

    assert isinstance(caught.value.__cause__, RuntimeError)
    session = provider.sessions[0]
    assert session.state.value == "closed"
    assert adapter.diagnostics["world_close_attempts"] == adapter.diagnostics["session_close_attempts"] == 1
    assert adapter.diagnostics["runtime_diagnostics_last"] == {
        "stage": "session.close_attempted",
        "provider_id": "bulletphysics.pybullet",
        "connection_mode": "direct",
        "live_worlds": 0,
        "native_clients": 0,
    }
    assert adapter.diagnostics["state"] == "failed"

    adapter.close()
    assert adapter.diagnostics["state"] == "closed"
    assert adapter.diagnostics["world_close_attempts"] == 2
    assert adapter.diagnostics["session_close_attempts"] == 1
    adapter.close()
    assert adapter.diagnostics["world_close_attempts"] == 2
    assert adapter.diagnostics["session_close_attempts"] == 1


def test_world_and_session_close_failures_are_retried_in_reverse_order(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = RetryingCloseProvider(world_type=FailingCloseWorld, session_failures=2)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    session = provider.sessions[0]
    assert isinstance(session, RetryingCloseSession)
    world = session.returned_world
    assert isinstance(world, FailingCloseWorld)

    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.cleanup") as first:
        adapter.close()

    assert isinstance(first.value.__cause__, RuntimeError)
    assert "World close failure" in str(first.value.__cause__)
    assert any("Session close failure 1" in note for note in first.value.__notes__)
    assert adapter.diagnostics["state"] == "failed"
    assert world.close_calls == session.close_calls == 1

    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.cleanup") as second:
        adapter.close()

    assert isinstance(second.value.__cause__, RuntimeError)
    assert "Session close failure 2" in str(second.value.__cause__)
    assert adapter.diagnostics["state"] == "failed"
    assert world.close_calls == session.close_calls == 2

    adapter.close()
    assert adapter.diagnostics["state"] == "closed"
    assert world.close_calls == 2
    assert session.close_calls == 3
    assert adapter.diagnostics["runtime_diagnostics_last"] == {
        "stage": "session.close_attempted",
        "provider_id": "bulletphysics.pybullet",
        "connection_mode": "direct",
        "live_worlds": 0,
        "native_clients": 0,
    }

    adapter.close()
    assert world.close_calls == 2
    assert session.close_calls == 3


def test_cleanup_aggregation_bounds_hostile_exception_text_and_remains_retryable(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = HostileRetryingCloseProvider()
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    session = provider.sessions[0]
    assert isinstance(session, HostileRetryingCloseSession)
    world = session.returned_world
    assert isinstance(world, FailingCloseWorld)

    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.cleanup") as caught:
        adapter.close()

    assert isinstance(caught.value.__cause__, RuntimeError)
    assert any(
        note == "cleanup failure 3: HostileCloseTextError: <unprintable exception>" for note in caught.value.__notes__
    )
    assert world.close_calls == session.close_calls == 1
    assert adapter.diagnostics["state"] == "failed"

    adapter.close()
    assert world.close_calls == session.close_calls == 2
    assert adapter.diagnostics["state"] == "closed"


def test_persistent_world_close_failure_never_reports_false_closed(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = RetryingCloseProvider(
        world_type=PersistentFailingCloseWorld,
        session_failures=0,
    )
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    session = provider.sessions[0]
    assert isinstance(session, RetryingCloseSession)
    world = session.returned_world
    assert isinstance(world, PersistentFailingCloseWorld)

    for expected_world_attempts in (1, 2):
        with pytest.raises(RuntimeInvariantError, match=r"unirobosim.cleanup") as caught:
            adapter.close()
        assert isinstance(caught.value.__cause__, RuntimeError)
        assert "persistent World close failure" in str(caught.value.__cause__)
        assert adapter.diagnostics["state"] == "failed"
        assert world.close_calls == expected_world_attempts
        assert session.close_calls == 1

    assert adapter.diagnostics["runtime_diagnostics_last"] == {
        "stage": "world.close_attempted",
        "provider_id": "bulletphysics.pybullet",
        "connection_mode": "direct",
        "live_worlds": 0,
        "native_clients": 0,
    }


@pytest.mark.parametrize("failing_call", [4, 5])
def test_close_diagnostics_failure_retains_provider_for_retry(plan_factory, failing_call: int) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = IntermittentDiagnosticsProvider(failing_calls={failing_call})
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)

    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.cleanup") as caught:
        adapter.close()

    assert isinstance(caught.value.__cause__, RuntimeInvariantError)
    assert "runtime_diagnostics" in str(caught.value.__cause__)
    assert adapter.diagnostics["state"] == "failed"
    assert adapter.diagnostics["world_close_attempts"] == 1
    assert adapter.diagnostics["session_close_attempts"] == 1
    assert provider.runtime_diagnostics_calls == 5

    adapter.close()
    assert provider.runtime_diagnostics_calls == 6
    assert adapter.diagnostics["state"] == "closed"
    assert adapter.diagnostics["world_close_attempts"] == 1
    assert adapter.diagnostics["session_close_attempts"] == 1
    assert adapter.diagnostics["runtime_diagnostics_last"] == {
        "stage": "provider.cleanup",
        "provider_id": "bulletphysics.pybullet",
        "connection_mode": "direct",
        "live_worlds": 0,
        "native_clients": 0,
    }


def test_prepare_partial_acquisition_cleanup_failure_is_retried(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = RetryingHostileSessionProvider()
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))

    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.session.descriptor") as caught:
        adapter.prepare(plan, seed=projection.initial_generation_seed)

    assert isinstance(caught.value.__cause__, ValueError)
    assert "hostile descriptor getter" in str(caught.value.__cause__)
    assert any("partial-acquisition Session close failure" in note for note in caught.value.__notes__)
    session = provider.sessions[0]
    assert isinstance(session, RetryingHostileDescriptorSession)
    assert session.close_calls == 1
    assert session.state.value == "open"
    assert adapter.diagnostics["state"] == "failed"

    adapter.close()
    assert session.close_calls == 2
    assert session.state.value == "closed"
    assert adapter.diagnostics["state"] == "closed"
    assert adapter.diagnostics["runtime_diagnostics_last"] == {
        "stage": "session.close_attempted",
        "provider_id": "bulletphysics.pybullet",
        "connection_mode": "direct",
        "live_worlds": 0,
        "native_clients": 0,
    }

    adapter.close()
    assert session.close_calls == 2


def test_unsupported_terminal_and_missing_target_convergence_are_explicit(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = WrappedWorldProvider(RecordingCommandWorld)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    resource = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm"))
    world = provider.sessions[0].returned_world
    assert isinstance(world, RecordingCommandWorld)
    try:
        with pytest.raises(ControlBackendError, match="controller_default is unsupported"):
            adapter.apply_terminal(ResourceSet((resource,)), TerminalPolicy.CONTROLLER_DEFAULT)
        assert adapter.controller_converged(ControllerId("joint.passthrough@1"), resource) is False
        with pytest.raises(ControlBackendError, match="controller is unsupported"):
            adapter.controller_converged(ControllerId("joint.other@1"), resource)
        assert world.commands == []
        assert adapter.diagnostics["native_commands"] == 0
    finally:
        adapter.close()


@pytest.mark.parametrize("backend", ["pybullet", "isaaclab"])
def test_position_controller_convergence_uses_position_deltas_units_and_merged_partial_targets(
    plan_factory,
    backend: str,
) -> None:
    plan = plan_factory(
        backend=backend,
        joint_names=_MIXED_JOINT_NAMES,
        joint_units=dict(zip(_MIXED_JOINT_NAMES, _MIXED_JOINT_UNITS, strict=True)),
        groups=_MIXED_GROUPS,
    )
    projection = project_execution_plan(plan)
    provider = WrappedWorldProvider(ConvergenceStateWorld)
    if backend == "isaaclab":
        provider._descriptor = ProviderDescriptor(
            provider_id="nvidia.isaaclab",
            display_name="SDK-free Isaac Lab profile Provider",
            version="0.10.28",
            contract_version="v0alpha6",
            capabilities=CapabilitySet(FAKE_CAPABILITIES),
            supported_world_schema_versions=(
                "unirobosim.world/v0alpha4",
                "unirobosim.world/v0alpha5",
                "unirobosim.world/v0alpha6",
            ),
        )
        entry = EntryPoint(
            provider,
            name="isaaclab",
            value="unirobosim_isaaclab:create_easy_provider",
            dist=Distribution(name="unirobosim-isaaclab", version="0.10.28"),
        )
    else:
        entry = EntryPoint(provider)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (entry,))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    world = provider.sessions[0].returned_world
    assert isinstance(world, ConvergenceStateWorld)
    resource = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("base"))
    controller = ControllerId("joint.passthrough@1")
    try:
        first = AppliedTrackCommand(
            track_id="base-x",
            resource=resource,
            controller=controller,
            command_space=CommandSpaceId("joint.position@1"),
            axes=("virtual_base_x",),
            values=(0.2,),
            units=("m",),
            frame=None,
        )
        adapter.apply_control(_applied_frame((first,)))
        # Native velocity is intentionally contradictory.  PhysX/TGS can
        # report this while the sampled position remains exactly stationary.
        world.velocity_values[0] = 123.0
        adapter.step()
        assert adapter.controller_converged(controller, resource) is False

        # 0.03 mm in one 1/240 s tick is 0.0072 m/s: inside the 1 mm target
        # band but above the 0.005 m/s finite-difference velocity threshold.
        world.position_offsets[0] = 3.0e-5
        adapter.step()
        assert adapter.controller_converged(controller, resource) is False
        for expected in (False, False, True):
            adapter.step()
            assert adapter.controller_converged(controller, resource) is expected

        second = AppliedTrackCommand(
            track_id="base-yaw",
            resource=resource,
            controller=controller,
            command_space=CommandSpaceId("joint.position@1"),
            axes=("virtual_base_yaw",),
            values=(0.3,),
            units=("rad",),
            frame=None,
        )
        adapter.apply_control(
            _applied_frame(
                (second,),
                apply_tick=adapter._local_tick + 1,
                apply_sim_time_s=(adapter._local_tick + 1) * projection.physics_dt_seconds,
            )
        )
        world.position_offsets[2] = 4.9e-2
        world.velocity_values[2] = 456.0
        adapter.step()
        assert adapter.controller_converged(controller, resource) is False

        # 0.1 mrad in one 1/240 s tick is 0.024 rad/s: inside the 0.05 rad
        # target band but above the 0.02 rad/s angular velocity threshold.
        world.position_offsets[2] += 1.0e-4
        adapter.step()
        assert adapter.controller_converged(controller, resource) is False
        for expected in (False, False, True):
            adapter.step()
            assert adapter.controller_converged(controller, resource) is expected

        # The second partial command must not discard the first axis target.
        world.position_offsets[0] = 1.01e-3
        adapter.step()
        assert adapter.controller_converged(controller, resource) is False

        world.position_offsets[0] = 0.0
        world.position_offsets[2] = 5.001e-2
        adapter.step()
        assert adapter.controller_converged(controller, resource) is False
    finally:
        adapter.close()


def test_position_controller_convergence_resets_only_when_target_changes(plan_factory) -> None:
    plan = plan_factory(
        joint_names=_MIXED_JOINT_NAMES,
        joint_units=dict(zip(_MIXED_JOINT_NAMES, _MIXED_JOINT_UNITS, strict=True)),
        groups=_MIXED_GROUPS,
    )
    projection = project_execution_plan(plan)
    provider = WrappedWorldProvider(ConvergenceStateWorld)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    resource = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("base"))
    controller = ControllerId("joint.passthrough@1")

    def command(value: float) -> AppliedTrackCommand:
        return AppliedTrackCommand(
            track_id="base-x",
            resource=resource,
            controller=controller,
            command_space=CommandSpaceId("joint.position@1"),
            axes=("virtual_base_x",),
            values=(value,),
            units=("m",),
            frame=None,
        )

    def apply_next(value: float) -> None:
        apply_tick = adapter._local_tick + 1
        adapter.apply_control(
            _applied_frame(
                (command(value),),
                apply_tick=apply_tick,
                apply_sim_time_s=apply_tick * projection.physics_dt_seconds,
            )
        )

    try:
        apply_next(0.2)
        for expected in (False, False, False):
            adapter.step()
            assert adapter.controller_converged(controller, resource) is expected

        # Re-applying an identical persistent target preserves the streak.
        apply_next(0.2)
        adapter.step()
        assert adapter.controller_converged(controller, resource) is True

        # A genuinely different target discards all evidence from the former
        # target and must collect a fresh three consecutive stable deltas.
        apply_next(0.25)
        for expected in (False, False, False, True):
            adapter.step()
            assert adapter.controller_converged(controller, resource) is expected
    finally:
        adapter.close()


def test_position_controller_convergence_requires_adjacent_authority_ticks_and_clears_on_lifecycle(
    plan_factory,
) -> None:
    plan = plan_factory(
        joint_names=_MIXED_JOINT_NAMES,
        joint_units=dict(zip(_MIXED_JOINT_NAMES, _MIXED_JOINT_UNITS, strict=True)),
        groups=_MIXED_GROUPS,
    )
    projection = project_execution_plan(plan)
    provider = WrappedWorldProvider(ConvergenceStateWorld)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    resource = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("base"))
    controller = ControllerId("joint.passthrough@1")
    command = AppliedTrackCommand(
        track_id="base-x",
        resource=resource,
        controller=controller,
        command_space=CommandSpaceId("joint.position@1"),
        axes=("virtual_base_x",),
        values=(0.2,),
        units=("m",),
        frame=None,
    )
    try:
        adapter.apply_control(_applied_frame((command,)))
        adapter.step()
        assert adapter.controller_converged(controller, resource) is False

        # Skipping one authority tick breaks continuity, and repeated reads in
        # one tick are idempotent rather than additional stability evidence.
        adapter.step()
        adapter.step()
        assert adapter.controller_converged(controller, resource) is False
        assert adapter.controller_converged(controller, resource) is False
        for expected in (False, False, True):
            adapter.step()
            assert adapter.controller_converged(controller, resource) is expected
            assert adapter.controller_converged(controller, resource) is expected

        adapter.apply_terminal(ResourceSet((resource,)), TerminalPolicy.ZERO)
        assert adapter.diagnostics["position_convergence_sample_count"] == 0
        assert adapter.controller_converged(controller, resource) is False
        assert adapter.diagnostics["position_convergence_sample_count"] == 0

        adapter.reset(seed=2)
        assert adapter.controller_converged(controller, resource) is False
        assert adapter.diagnostics["persistent_target_count"] == 0
        assert adapter.diagnostics["position_convergence_sample_count"] == 0
    finally:
        adapter.close()
    assert adapter.diagnostics["position_convergence_sample_count"] == 0


def test_adapter_invalid_control_matrix_rejects_before_native_application(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = WrappedWorldProvider(RecordingCommandWorld)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    world = provider.sessions[0].returned_world
    assert isinstance(world, RecordingCommandWorld)
    cases: list[tuple[str, AppliedControlFrame]] = [
        ("generation", _applied_frame((_applied_command(projection),), generation=2)),
        ("apply_tick", _applied_frame((_applied_command(projection),), apply_tick=2)),
        ("apply time", _applied_frame((_applied_command(projection),), apply_sim_time_s=2.0 / 240.0)),
        (
            "resource entity",
            _applied_frame(
                (
                    _applied_command(
                        projection,
                        resource=ActuatorResource(EntityId("robots.unknown"), ResourceGroupId("arm")),
                    ),
                )
            ),
        ),
        (
            "resource group",
            _applied_frame(
                (
                    _applied_command(
                        projection,
                        resource=ActuatorResource(EntityId("robots.franka"), ResourceGroupId("unknown")),
                    ),
                )
            ),
        ),
        ("controller", _applied_frame((_applied_command(projection, controller="joint.other@1"),))),
        ("command space", _applied_frame((_applied_command(projection, command_space="joint.velocity@1"),))),
    ]
    corruptions = {
        "unit": ("units", ("rad/s",) * 7),
        "frame": ("frame", "world"),
        "axis": ("axes", ("panda_joint99", *projection.articulations[0].joint_names[1:])),
        "shape": ("values", (0.1,)),
        "dtype": ("dtype", "float32"),
        "duplicate axis": ("axes", ("panda_joint1",) * 7),
        "non-finite": ("values", (float("nan"),) + (0.1,) * 6),
        "overflow": ("values", (10**1000,) + (0.1,) * 6),
    }
    for name, (field, value) in corruptions.items():
        command = _applied_command(projection)
        object.__setattr__(command, field, value)
        cases.append((name, _applied_frame((command,))))

    try:
        for name, frame in cases:
            with pytest.raises(ControlBackendError) as caught:
                adapter.apply_control(frame)
            assert "backend=pybullet" in str(caught.value), name
        assert world.commands == []
        assert adapter.diagnostics["native_commands"] == 0
    finally:
        adapter.close()


def test_adapter_diagnostic_traces_are_bounded_under_high_frequency_control(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = Provider()
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    try:
        before = adapter.diagnostics
        authority_capacity = before["authority_rejection_capacity"]
        authority_total = authority_capacity + 5
        for _ in range(authority_total):
            assert isinstance(_off_thread(adapter.step), RuntimeInvariantError)

        runtime_diagnostics_capacity = before["runtime_diagnostics_trace_capacity"]
        reset_count = runtime_diagnostics_capacity + 5
        for seed in range(reset_count):
            adapter.reset(seed=seed)

        applied_capacity = before["applied_control_trace_capacity"]
        applied_total = applied_capacity + 37
        axes = projection.articulations[0].joint_names
        resource = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm"))
        command = AppliedTrackCommand(
            track_id="arm",
            resource=resource,
            controller=ControllerId("joint.passthrough@1"),
            command_space=CommandSpaceId("joint.position@1"),
            axes=axes,
            values=(0.1,) * 7,
            units=("rad",) * 7,
            frame=None,
        )
        for index in range(applied_total):
            adapter.apply_control(
                AppliedControlFrame(
                    chunk_id=f"chunk-{index}",
                    session_id="bounded-trace-test",
                    generation=adapter.generation,
                    apply_tick=1,
                    apply_sim_time_s=1.0 / 240.0,
                    elapsed_s=0.0,
                    commands=(command,),
                )
            )

        diagnostics = adapter.diagnostics
        _assert_exact_portable_graph(diagnostics, object())
        applied = diagnostics["applied_control_trace"]
        assert diagnostics["native_commands"] == applied_total
        assert diagnostics["applied_control_trace_retained"] == applied_capacity
        assert len(applied) == applied_capacity
        assert diagnostics["applied_control_trace_dropped"] == 37
        assert applied[0]["chunk_id"] == "chunk-37"
        assert applied[-1]["chunk_id"] == f"chunk-{applied_total - 1}"
        assert diagnostics["authority_rejection_retained"] == authority_capacity
        assert len(diagnostics["authority_rejections"]) == authority_capacity
        assert diagnostics["authority_rejection_dropped"] == authority_total - authority_capacity
        assert diagnostics["runtime_diagnostics_trace_retained"] == runtime_diagnostics_capacity
        assert len(diagnostics["runtime_diagnostics_trace"]) == runtime_diagnostics_capacity
        assert diagnostics["runtime_diagnostics_trace_dropped"] == 3 + reset_count - runtime_diagnostics_capacity
        assert diagnostics["trace_retained"] == diagnostics["trace_capacity"]
        expected_trace_events = before["trace_retained"] + authority_total + 2 * reset_count + applied_total
        assert diagnostics["trace_dropped"] == expected_trace_events - diagnostics["trace_capacity"]
    finally:
        adapter.close()


def test_runtime_diagnostics_trace_is_bounded_across_repeated_resets(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(Provider()),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    try:
        capacity = adapter.diagnostics["runtime_diagnostics_trace_capacity"]
        reset_count = capacity + 19
        for seed in range(reset_count):
            adapter.reset(seed=seed)

        diagnostics = adapter.diagnostics
        trace = diagnostics["runtime_diagnostics_trace"]
        assert diagnostics["runtime_diagnostics_trace_retained"] == capacity
        assert len(trace) == capacity
        assert diagnostics["runtime_diagnostics_trace_dropped"] == 3 + reset_count - capacity
        assert trace[0]["stage"] == "world.reset"
        assert trace[-1] == {
            "stage": "world.reset",
            "provider_id": "bulletphysics.pybullet",
            "connection_mode": "direct",
            "live_worlds": 1,
            "native_clients": 1,
        }
    finally:
        adapter.close()


def _live_non_daemon_threads() -> tuple[tuple[str, int | None], ...]:
    return tuple(
        sorted(
            (thread.name, thread.ident) for thread in threading.enumerate() if thread.is_alive() and not thread.daemon
        )
    )


def _live_named_threads(prefix: str) -> tuple[tuple[str, int | None, bool], ...]:
    """Track every test-owned thread, including daemon threads."""

    return tuple(
        sorted(
            (thread.name, thread.ident, thread.daemon)
            for thread in threading.enumerate()
            if thread.is_alive() and thread.name.startswith(prefix)
        )
    )


@pytest.mark.parametrize("failure_point", ("provider_protocol", "session_protocol", "world_protocol"))
def test_uncloseable_protocol_values_do_not_park_runtime_authority_across_100_cycles(
    plan_factory, failure_point: str
) -> None:
    """A non-Provider or non-closeable child is not retryable backend ownership."""

    plan = plan_factory()
    projection = project_execution_plan(plan)
    prefix = f"phase04-unirobosim-{failure_point}-"
    gc.collect()
    baseline_fds = len(os.listdir("/proc/self/fd"))
    baseline_threads = _live_named_threads(prefix)

    for cycle in range(100):
        provider: Provider | None
        if failure_point == "provider_protocol":
            provider = None
            entries = (EntryPoint(object()),)
        elif failure_point == "session_protocol":
            provider = InvalidSessionProvider()
            entries = (EntryPoint(provider),)
        elif failure_point == "world_protocol":
            provider = InvalidWorldProvider()
            entries = (EntryPoint(provider),)
        else:  # pragma: no cover - the parameter list is closed above.
            raise AssertionError(f"unknown failure point: {failure_point}")

        adapter = _UniRoboSimAdapter(projection, entry_points=lambda entries=entries: entries)
        runtime = RuntimeKernel(
            plan,
            adapter,
            run_id=f"protocol-failure-{failure_point}-{cycle}",
            options=RuntimeOptions(step_pacing_seconds=0.0),
            thread_name=f"{prefix}{cycle}",
        )

        with pytest.raises(RuntimeInvariantError):
            runtime.prepare(timeout=2)

        assert runtime.state.value == "failed"
        closed = runtime.close(timeout=2)
        assert closed.state.value == "closed"
        assert not runtime.authority_thread_alive
        assert adapter.diagnostics["state"] == "closed"
        assert adapter.diagnostics["live_entity_count"] == 0
        assert adapter.diagnostics["state_cache_entry_count"] == 0
        assert adapter.diagnostics["persistent_target_count"] == 0

        if provider is None:
            assert adapter.diagnostics["runtime_diagnostics_trace"] == ()
            assert adapter.diagnostics["session_close_attempts"] == 0
            assert adapter.diagnostics["world_close_attempts"] == 0
        else:
            last = adapter.diagnostics["runtime_diagnostics_last"]
            assert last["live_worlds"] == 0
            assert last["native_clients"] == 0
            if isinstance(provider, InvalidSessionProvider):
                assert provider.open_calls == 1
                assert adapter.diagnostics["session_close_attempts"] == 0
                assert adapter.diagnostics["world_close_attempts"] == 0
            else:
                assert isinstance(provider, InvalidWorldProvider)
                assert len(provider.sessions) == 1
                session = provider.sessions[0]
                assert isinstance(session, InvalidWorldSession)
                assert session.build_calls == session.close_calls == 1
                assert session.state.value == "closed"
                assert adapter.diagnostics["session_close_attempts"] == 1
                assert adapter.diagnostics["world_close_attempts"] == 0

    gc.collect()
    assert len(os.listdir("/proc/self/fd")) == baseline_fds
    assert _live_named_threads(prefix) == baseline_threads


@pytest.mark.parametrize(
    "failure_point",
    (
        "discovery_missing",
        "entry_point_load",
        "provider_factory",
        "provider_unavailable",
        "provider_open",
        "negotiation",
        "world_build",
        "session_descriptor",
        "world_identity",
        "build_fingerprint",
        "resolve_identity",
    ),
)
def test_prepare_failure_points_are_resource_stable_across_100_cycles(plan_factory, failure_point: str) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    gc.collect()
    baseline_fds = len(os.listdir("/proc/self/fd"))
    baseline_threads = _live_non_daemon_threads()

    for _ in range(100):
        provider: Provider | None
        if failure_point == "discovery_missing":
            provider = None
            entries: tuple[object, ...] = ()
        elif failure_point in {"entry_point_load", "provider_factory"}:
            provider = Provider()
            stage = "load" if failure_point == "entry_point_load" else "factory"
            entries = (FaultingEntryPoint(stage, provider),)
        elif failure_point == "provider_unavailable":
            provider = UnavailableProvider()
            entries = (EntryPoint(provider),)
        elif failure_point == "provider_open":
            provider = OpenFailureProvider()
            entries = (EntryPoint(provider),)
        elif failure_point == "negotiation":
            provider = AdversarialNegotiationProvider(mode="duplicate")
            entries = (EntryPoint(provider),)
        elif failure_point == "world_build":
            provider = Provider(build_failures=1)
            entries = (EntryPoint(provider),)
        elif failure_point == "session_descriptor":
            provider = HostileSessionProvider()
            entries = (EntryPoint(provider),)
        elif failure_point == "world_identity":
            provider = WrappedWorldProvider(HostileIdentityWorld)
            entries = (EntryPoint(provider),)
        elif failure_point == "build_fingerprint":
            provider = WrappedWorldProvider(BadCapabilityFingerprintWorld)
            entries = (EntryPoint(provider),)
        elif failure_point == "resolve_identity":
            provider = WrappedWorldProvider(LateHostileResolveIdentityWorld)
            entries = (EntryPoint(provider),)
        else:  # pragma: no cover - the parameter list is closed above.
            raise AssertionError(f"unknown failure point: {failure_point}")

        adapter = _UniRoboSimAdapter(projection, entry_points=lambda entries=entries: entries)
        with pytest.raises(RuntimeInvariantError):
            adapter.prepare(plan, seed=projection.initial_generation_seed)

        failed = adapter.diagnostics
        assert failed["state"] == "failed"
        assert failed["live_entity_count"] == 0
        assert failed["state_cache_entry_count"] == 0
        assert failed["persistent_target_count"] == 0
        assert failed["world_close_attempts"] <= 1
        assert failed["session_close_attempts"] <= 1
        if provider is not None:
            assert all(session.state.value == "closed" for session in provider.sessions)

        adapter.close()
        adapter.close()
        closed = adapter.diagnostics
        assert closed["state"] == "closed"
        assert closed["world_close_attempts"] <= 1
        assert closed["session_close_attempts"] <= 1

    gc.collect()
    assert len(os.listdir("/proc/self/fd")) == baseline_fds
    assert _live_non_daemon_threads() == baseline_threads


def test_state_cache_and_clock_remain_bounded_across_10000_ticks(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    provider = Provider()
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    prepared = adapter.prepare(plan, seed=projection.initial_generation_seed)
    assert (prepared.step_index, prepared.sim_time_seconds) == (0, 0.0)
    assert adapter.diagnostics["native_state_reads"] == 0

    previous_time = -1.0
    try:
        for tick in range(10_001):
            current = prepared if tick == 0 else adapter.step()
            assert current.step_index == tick
            assert current.sim_time_seconds == pytest.approx(tick * projection.physics_dt_seconds, abs=1e-12)
            assert current.sim_time_seconds > previous_time
            previous_time = current.sim_time_seconds

            state = adapter.read_world_state()
            positions = adapter.read_observation("robots.franka", "robot.joint_position")
            velocities = adapter.read_observation("robots.franka", "robot.joint_velocity")
            repeated = adapter.read_world_state()

            np.testing.assert_array_equal(positions, state["robots.franka.joint_position"].value)
            np.testing.assert_array_equal(velocities, state["robots.franka.joint_velocity"].value)
            np.testing.assert_array_equal(repeated["robots.franka.joint_position"].value, positions)
            diagnostics = adapter.diagnostics
            assert diagnostics["native_state_reads"] == tick + 1
            assert diagnostics["state_cache_entry_count"] == 1
            assert diagnostics["generation"] == 1
            assert diagnostics["local_tick"] == tick

        final = adapter.diagnostics
        assert final["native_state_reads"] == 10_001
        assert final["native_commands"] == 0
        assert final["applied_control_trace_retained"] == 0
        assert final["trace_retained"] <= final["trace_capacity"]
    finally:
        adapter.close()

    closed = adapter.diagnostics
    assert closed["live_entity_count"] == 0
    assert closed["state_cache_entry_count"] == 0
    assert closed["persistent_target_count"] == 0
    assert closed["world_close_attempts"] == closed["session_close_attempts"] == 1


def test_embedded_base_velocity_and_upper_position_share_atomic_frame(plan_factory) -> None:
    """Declared base velocity never leaks into position target persistence or another group."""
    from fastsim.integrations.unirobosim.services import PlanControlCapabilities

    plan = plan_factory(
        joint_names=_MIXED_JOINT_NAMES,
        joint_units=dict(zip(_MIXED_JOINT_NAMES, _MIXED_JOINT_UNITS, strict=True)),
        groups={"base": list(_MIXED_JOINT_NAMES[:3]), "upper": list(_MIXED_JOINT_NAMES[3:]),
                "whole": list(_MIXED_JOINT_NAMES)},
        embedded_base_joints={"declaration_id": "test-base", "group": "base", "supported_models": ["holonomic"]},
    )
    projection = project_execution_plan(plan)
    provider = WrappedWorldProvider(RecordingCommandWorld)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    world = provider.sessions[0].returned_world
    base = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("base"))
    upper = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("upper"))
    velocity = CommandSpaceId("joint.velocity@1")
    caps = PlanControlCapabilities(projection)
    assert velocity in caps.resolve(base).command_spaces
    assert velocity not in caps.resolve(upper).command_spaces
    command = AppliedTrackCommand(
        track_id="base", resource=base, controller=ControllerId("joint.passthrough@1"),
        command_space=velocity, axes=_MIXED_JOINT_NAMES[:3], values=(.1, -.2, .3),
        units=("m/s", "m/s", "rad/s"), frame=None,
    )
    arm = replace(command, track_id="upper", resource=upper, command_space=CommandSpaceId("joint.position@1"),
                  axes=_MIXED_JOINT_NAMES[3:], values=(0.,)*10, units=_MIXED_JOINT_UNITS[3:])
    try:
        with pytest.raises(ControlBackendError):
            adapter.apply_control(_applied_frame((command, replace(arm, command_space=velocity))))
        assert world.commands == []
        with pytest.raises(ControlBackendError):
            adapter.apply_control(_applied_frame((replace(command, units=("m", "m", "rad")), arm)))
        assert world.commands == []
        adapter.apply_control(_applied_frame((command, arm)))
        assert len(world.commands) == 2
        assert world.commands[0].mode.value == "velocity"
        assert world.commands[1].mode.value == "position"
        assert world.commands[0].target_units == ("m/s", "m/s", "rad/s")
        assert base not in adapter._persistent_targets
        assert upper in adapter._persistent_targets
        adapter.apply_terminal(ResourceSet((base, upper)), TerminalPolicy.HOLD)
        assert len(world.commands) == 3
        assert world.commands[-1].mode.value == "velocity"
        assert world.commands[-1].targets.values == (0., 0., 0.)
        assert upper in adapter._persistent_targets
    finally:
        adapter.close()
