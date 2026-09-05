from __future__ import annotations

import ast
import importlib.abc
import math
import re
import sys
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import ClassVar

import pytest
from tests.unit.integrations.unirobosim._world_proxy import ForwardingWorld
from unirobosim.api import (
    CapabilityDeclaration,
    CapabilityId,
    CapabilitySet,
    CommandMode,
    EntityHandle,
    ProbeReport,
    ProviderDescriptor,
    RuntimeDiagnostics,
)
from unirobosim.testing import FAKE_CAPABILITIES
from unirobosim.testing.fake_backend import FakeSession

from fastsim.control import (
    ActuatorResource,
    AppliedControlFrame,
    AppliedTrackCommand,
    CommandSpaceId,
    ControllerId,
    ResourceGroupId,
)
from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter
from fastsim.integrations.unirobosim.projection import project_execution_plan
from fastsim.plan import ExecutionPlan, ResourceRecord, content_digest, freeze, thaw
from fastsim.runtime import EntityId, RuntimeInvariantError

_AXES = tuple(f"panda_joint{index}" for index in range(1, 8))
_FORBIDDEN_RUNTIME_IMPORT_ROOTS = frozenset(
    {
        "isaaclab",
        "isaacsim",
        "mujoco",
        "pybullet",
        "unirobosim_isaaclab",
        "unirobosim_mujoco",
    }
)
_HANDLE_FIELDS = frozenset(
    {
        "provider_id",
        "session_id",
        "world_id",
        "generation",
        "path",
        "entity_kind",
        "token",
    }
)


@dataclass(frozen=True, slots=True)
class _Call:
    operation: str
    thread_id: int
    detail: object | None = None


@dataclass(slots=True)
class _CallTrace:
    calls: list[_Call] = field(default_factory=list)

    def record(self, operation: str, detail: object | None = None) -> None:
        self.calls.append(_Call(operation, threading.get_ident(), detail))

    def count(self, operation: str) -> int:
        return sum(call.operation == operation for call in self.calls)


class _TracingHandle(EntityHandle):
    _trace: ClassVar[_CallTrace | None] = None

    def __getattribute__(self, name: str):
        if name in _HANDLE_FIELDS:
            trace = type(self)._trace
            if trace is not None:
                trace.record(f"handle.{name}")
        return super().__getattribute__(name)


class _TracingWorld(ForwardingWorld):
    def __init__(self, inner: object, trace: _CallTrace) -> None:
        super().__init__(inner)
        self._inner = inner
        self._trace = trace
        self.commands: list[object] = []
        self.reset_arguments: list[object] = []

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    @property
    def world_id(self):
        self._trace.record("world.world_id")
        return self._inner.world_id

    @property
    def generation(self):
        self._trace.record("world.generation")
        return self._inner.generation

    @property
    def state(self):
        self._trace.record("world.state")
        return self._inner.state

    @property
    def tick(self):
        self._trace.record("world.tick")
        return self._inner.tick

    @property
    def build_report(self):
        self._trace.record("world.build_report")
        return self._inner.build_report

    def resolve(self, path):
        self._trace.record("resolve", path.value)
        handle = self._inner.resolve(path)
        _TracingHandle._trace = self._trace
        return _TracingHandle(
            provider_id=handle.provider_id,
            session_id=handle.session_id,
            world_id=handle.world_id,
            generation=handle.generation,
            path=handle.path,
            entity_kind=handle.entity_kind,
            token=handle.token,
        )

    def reset(self, environment_indices=None):
        self._trace.record("reset", environment_indices)
        self.reset_arguments.append(environment_indices)
        return self._inner.reset(environment_indices)

    def apply_articulation_command(self, command) -> None:
        self._trace.record("world.apply_articulation_command")
        self.commands.append(command)
        self._inner.apply_articulation_command(command)

    def read_articulation(self, handle):
        self._trace.record("world.read_articulation")
        return self._inner.read_articulation(handle)

    def step(self, count: int = 1):
        self._trace.record("world.step", count)
        return self._inner.step(count)

    def close(self) -> None:
        self._trace.record("world.close")
        self._inner.close()


class _TracingSession(FakeSession):
    def __init__(self, descriptor: ProviderDescriptor, trace: _CallTrace) -> None:
        super().__init__(descriptor)
        self._trace = trace
        self._inside_build = False
        self.world: _TracingWorld | None = None

    @property
    def descriptor(self):
        self._trace.record("session.descriptor")
        return super().descriptor

    @property
    def session_id(self):
        self._trace.record("session.session_id")
        return super().session_id

    @property
    def state(self):
        self._trace.record("session.state")
        return super().state

    def negotiate(self, requirements):
        if not self._inside_build:
            self._trace.record("negotiate")
        return super().negotiate(requirements)

    def build(self, spec):
        self._trace.record("build")
        self._inside_build = True
        try:
            inner = super().build(spec)
        finally:
            self._inside_build = False
        self.world = _TracingWorld(inner, self._trace)
        return self.world

    def close(self) -> None:
        self._trace.record("session.close")
        super().close()


def _descriptor() -> ProviderDescriptor:
    return ProviderDescriptor(
        provider_id="bulletphysics.pybullet",
        display_name="Phase 04 contract Provider",
        version="0.9.4",
        contract_version="v0alpha5",
        capabilities=CapabilitySet((*FAKE_CAPABILITIES, CapabilityDeclaration(CapabilityId("runtime.diagnostics@1")))),
        supported_world_schema_versions=("unirobosim.world/v0alpha4", "unirobosim.world/v0alpha5"),
    )


class _TracingProvider:
    def __init__(self, trace: _CallTrace) -> None:
        self._trace = trace
        self._descriptor = _descriptor()
        self.sessions: list[_TracingSession] = []

    @property
    def descriptor(self) -> ProviderDescriptor:
        self._trace.record("provider.descriptor")
        return self._descriptor

    def probe(self) -> ProbeReport:
        self._trace.record("probe")
        return ProbeReport(self._descriptor, True)

    def open(self) -> _TracingSession:
        self._trace.record("open")
        session = _TracingSession(self._descriptor, self._trace)
        self.sessions.append(session)
        return session

    def runtime_diagnostics(self) -> RuntimeDiagnostics:
        self._trace.record("provider.runtime_diagnostics")
        live_worlds = sum(session.state.value == "ready" for session in self.sessions)
        return RuntimeDiagnostics(self._descriptor.provider_id, "direct", live_worlds, live_worlds)


@dataclass(frozen=True, slots=True)
class _Distribution:
    name: str = "unirobosim-pybullet"
    version: str = "0.9.4"


class _SelectedEntryPoint:
    name = "pybullet"
    value = "unirobosim_pybullet:create_provider"
    group = "unirobosim.backends"
    dist = _Distribution()

    def __init__(self, trace: _CallTrace) -> None:
        self.trace = trace
        self.load_calls = 0
        self.provider: _TracingProvider | None = None

    def load(self):
        self.trace.record("entry.load")
        self.load_calls += 1

        def factory(*, launch_profile: str | None = None) -> _TracingProvider:
            self.trace.record("factory")
            self.trace.record("factory_launch_profile", launch_profile)
            assert self.provider is None, "Provider factory must be called exactly once"
            self.provider = _TracingProvider(self.trace)
            return self.provider

        return factory


class _UnselectedEntryPoint:
    def __init__(self, name: str) -> None:
        self.name = name
        self.load_calls = 0

    @property
    def value(self):
        raise AssertionError("unselected entry-point metadata must not be read")

    @property
    def group(self):
        raise AssertionError("unselected entry-point group must not be read")

    @property
    def dist(self):
        raise AssertionError("unselected entry-point distribution must not be read")

    def load(self):
        self.load_calls += 1
        raise AssertionError("unselected entry point must not be loaded")


class _ForbiddenImportFinder(importlib.abc.MetaPathFinder):
    def __init__(self) -> None:
        self.attempts: list[str] = []

    def find_spec(self, fullname: str, path, target=None):
        del path, target
        root = fullname.split(".", 1)[0]
        if root in _FORBIDDEN_RUNTIME_IMPORT_ROOTS or fullname == "unirobosim.easy":
            self.attempts.append(fullname)
            raise AssertionError(f"forbidden simulator import attempted: {fullname}")
        return None


def _seal(plan: ExecutionPlan) -> ExecutionPlan:
    candidate = replace(plan, digest="")
    return replace(candidate, digest=content_digest(candidate.to_dict(include_digest=False, portable=True)))


def _with_components(plan: ExecutionPlan, components) -> ExecutionPlan:
    return _seal(replace(plan, components=tuple(components)))


def _with_entities(plan: ExecutionPlan, entities: dict[str, object]) -> ExecutionPlan:
    scene = {"robots": {"franka": entities["robots.franka"]}}
    behavior = None if plan.scenario.behavior is None else thaw(plan.scenario.behavior)
    evaluation = None if plan.scenario.evaluation is None else thaw(plan.scenario.evaluation)
    scenario = replace(
        plan.scenario,
        scene=freeze(scene),
        digest=content_digest(
            {
                "behavior": behavior,
                "evaluation": evaluation,
                "scene": scene,
                "schema": plan.scenario.schema,
            }
        ),
    )
    return replace(plan, scenario=scenario, entities=freeze(entities))


def _with_component_resources(plan: ExecutionPlan, resources: tuple[ResourceRecord, ...]) -> ExecutionPlan:
    component = replace(plan.components[0], resources=resources)
    entities = thaw(plan.entities)
    entities["robots.franka"]["resources"] = [item.to_scenario_dict() for item in resources]
    return _seal(replace(_with_entities(plan, entities), components=(component,)))


def _with_semantics(plan: ExecutionPlan, semantics: dict[str, object]) -> ExecutionPlan:
    component = replace(plan.components[0], semantics=freeze(semantics))
    entities = thaw(plan.entities)
    entities["robots.franka"]["semantics"] = semantics
    return _seal(replace(_with_entities(plan, entities), components=(component,)))


def _adapter(plan: ExecutionPlan, trace: _CallTrace, *extra_entries: object):
    selected = _SelectedEntryPoint(trace)
    projection = project_execution_plan(plan)
    adapter = _UniRoboSimAdapter(
        projection,
        entry_points=lambda: (extra_entries[0], selected, *extra_entries[1:]) if extra_entries else (selected,),
    )
    return projection, adapter, selected


def _prepare(plan: ExecutionPlan, adapter: _UniRoboSimAdapter, projection) -> None:
    prepared = adapter.prepare(plan, seed=projection.initial_generation_seed)
    assert (prepared.step_index, prepared.sim_time_seconds) == (0, 0.0)


def test_disc_004_only_selected_entry_point_loads_and_no_unselected_sdk_is_imported(plan_factory) -> None:
    plan = plan_factory()
    trace = _CallTrace()
    mujoco = _UnselectedEntryPoint("mujoco")
    isaaclab = _UnselectedEntryPoint("isaaclab")
    projection, adapter, selected = _adapter(plan, trace, mujoco, isaaclab)
    import_guard = _ForbiddenImportFinder()
    modules_before = set(sys.modules)
    sys.meta_path.insert(0, import_guard)
    try:
        _prepare(plan, adapter, projection)
    finally:
        adapter.close()
        sys.meta_path.remove(import_guard)

    newly_loaded_roots = {name.split(".", 1)[0] for name in set(sys.modules) - modules_before}
    assert selected.load_calls == 1
    assert mujoco.load_calls == isaaclab.load_calls == 0
    assert not import_guard.attempts
    assert _FORBIDDEN_RUNTIME_IMPORT_ROOTS.isdisjoint(newly_loaded_roots)


def test_disc_005_static_and_runtime_boundary_never_constructs_easyapi_sim(plan_factory) -> None:
    integration_root = Path(__file__).parents[4] / "src" / "fastsim" / "integrations" / "unirobosim"
    violations: list[str] = []
    for source_path in sorted(integration_root.glob("*.py")):
        tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                violations.extend(
                    f"{source_path.name}:{node.lineno}:{alias.name}"
                    for alias in node.names
                    if alias.name.startswith("unirobosim.easy")
                )
            elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith("unirobosim.easy"):
                violations.append(f"{source_path.name}:{node.lineno}:{node.module}")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "unirobosim.easy" in node.value:
                violations.append(f"{source_path.name}:{node.lineno}:dynamic import literal")
    assert violations == []

    plan = plan_factory()
    trace = _CallTrace()
    projection, adapter, selected = _adapter(plan, trace)
    import_guard = _ForbiddenImportFinder()
    sys.meta_path.insert(0, import_guard)
    try:
        _prepare(plan, adapter, projection)
        assert selected.provider is not None
        assert len(selected.provider.sessions) == 1
        assert selected.provider.sessions[0].world is not None
    finally:
        adapter.close()
        sys.meta_path.remove(import_guard)

    assert "unirobosim.easy" not in import_guard.attempts
    assert trace.count("factory") == trace.count("open") == trace.count("build") == 1
    assert [call.detail for call in trace.calls if call.operation == "factory_launch_profile"] == ["headless"]
    assert trace.count("world.close") == trace.count("session.close") == 1


def test_plan_001_world_fields_requirements_and_metadata_are_exact(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    spec = projection.world_spec

    assert spec.world_id == f"fastsim-{plan.digest[:16]}"
    assert spec.physics.time_step_seconds == 1.0 / 240.0
    assert spec.physics.substeps == 1
    assert spec.physics.gravity_m_s2 == (0.0, 0.0, -9.81)
    assert spec.environments.count == 1
    assert [requirement.capability.value for requirement in spec.requirements] == [
        "control.articulation.position@1",
        "profile.core-robotics@1",
        "runtime.diagnostics@1",
        "state.articulation@1",
    ]
    assert spec.metadata.to_dict() == {
        "fastsim_authoring_sha256": plan.authoring_sha256,
        "fastsim_backend": "pybullet",
        "fastsim_effective_sha256": plan.effective_sha256,
        "fastsim_initial_generation_seed": projection.initial_generation_seed,
        "fastsim_launch_profile": "headless",
        "fastsim_physics_profile": "balanced",
        "fastsim_plan_digest": plan.digest,
    }


@pytest.mark.parametrize("unsafe_id", ["robots.franka/arm", "robots.franka.alias"])
def test_plan_002_entity_path_mapping_is_reversible_and_rejects_collision_primitives(
    plan_factory, unsafe_id: str
) -> None:
    projection = project_execution_plan(plan_factory())
    forward = {item.entity_id: item.path.value for item in projection.articulations}
    reverse = {path: entity_id for entity_id, path in forward.items()}

    assert forward == {"robots.franka": "/robots/franka"}
    assert reverse == {"/robots/franka": "robots.franka"}
    assert len(forward) == len(reverse) == len(projection.world_spec.entities)

    with pytest.raises(RuntimeInvariantError, match="cannot map to an EntityPath"):
        project_execution_plan(plan_factory(entity_id=unsafe_id))


@pytest.mark.parametrize("component_count", [0, 2])
def test_plan_003_component_identity_tuple_must_join_exactly_once(plan_factory, component_count: int) -> None:
    plan = plan_factory()
    components = () if component_count == 0 else (plan.components[0], plan.components[0])

    with pytest.raises(RuntimeInvariantError, match="must join exactly one component record"):
        project_execution_plan(_with_components(plan, components))


def test_plan_003_resource_role_media_and_absolute_uri_are_exact(plan_factory) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    entity = projection.world_spec.entities[0]
    resource = plan.components[0].resources[0]
    scenario_resource = thaw(plan.scenario.scene)["robots"]["franka"]["resources"][0]

    assert entity.asset_uri == Path(resource.local_path).as_uri()
    assert projection.articulations[0].asset_path == resource.local_path
    assert set(scenario_resource) == {"format", "name", "role", "sha256"}
    assert "local_path" not in scenario_resource
    assert entity.metadata.to_dict() == {
        "fastsim_component_identity": "robot://droid",
        "fastsim_component_manifest_sha256": "a" * 64,
        "fastsim_component_variant": "pybullet",
        "fastsim_component_version": "1.0.0",
        "fastsim_entity_id": "robots.franka",
        "fastsim_entity_kind": "robot",
        "fastsim_resources": [
            {
                "format": "model/vnd.urdf+xml",
                "name": "model",
                "role": "simulation",
                "sha256": resource.sha256,
            }
        ],
        "fastsim_scale_xyz": [1.0, 1.0, 1.0],
        "fastsim_simulation_resource": "model",
    }

    visual_resource = replace(resource, role="visual")
    with pytest.raises(RuntimeInvariantError, match="requires exactly one simulation articulation resource"):
        project_execution_plan(_with_component_resources(plan, (visual_resource,)))


@pytest.mark.parametrize(
    ("semantics_update", "message"),
    [
        ({"joints": (_AXES[0], _AXES[0], *_AXES[2:])}, "non-empty unique tuple"),
        ({"groups": {"arm": ()}}, "group 'arm' has invalid joints"),
        ({"groups": {"arm": (*_AXES[:-1], "unknown_joint")}}, "group 'arm' has invalid joints"),
        ({"joint_units": {axis: "rad" for axis in _AXES[:-1]}}, "cover every joint exactly"),
        (
            {"joint_units": {**{axis: "rad" for axis in _AXES}, "unknown_joint": "rad"}},
            "cover every joint exactly",
        ),
    ],
)
def test_plan_004_joint_semantics_fail_for_duplicate_missing_or_unknown_joints(
    plan_factory, semantics_update: dict[str, object], message: str
) -> None:
    plan = plan_factory()
    semantics = thaw(plan.components[0].semantics)
    semantics.update(semantics_update)

    with pytest.raises(RuntimeInvariantError, match=message):
        project_execution_plan(_with_semantics(plan, semantics))


def test_plan_005_omitted_joint_positions_are_explicit_zeros_in_semantic_order(plan_factory) -> None:
    plan = plan_factory(
        initial_joints={
            "panda_joint2": 0.25,
            "panda_joint5": {"velocity": 0.0},
            "panda_joint7": {"position": -0.5, "velocity": 0.0},
        }
    )
    entity = project_execution_plan(plan).world_spec.entities[0]

    assert entity.joint_names == _AXES
    assert entity.initial_joint_positions == (0.0, 0.25, 0.0, 0.0, 0.0, 0.0, -0.5)

    with pytest.raises(RuntimeInvariantError, match="unrepresentable initial velocity"):
        project_execution_plan(plan_factory(initial_joints={"panda_joint1": {"velocity": 1e-6}}))


def test_plan_006_pose_is_not_reordered_or_rescaled_and_nonuniform_articulation_scale_fails(plan_factory) -> None:
    position = (1.25, -2.5, 0.375)
    orientation_xyzw = (0.5, -0.5, 0.5, 0.5)
    entity = project_execution_plan(plan_factory(xyz_m=position, quat_xyzw=orientation_xyzw)).world_spec.entities[0]

    assert entity.pose.position == position
    assert entity.pose.orientation_xyzw == orientation_xyzw

    with pytest.raises(RuntimeInvariantError, match="articulation scale must be uniform"):
        project_execution_plan(plan_factory(scale=(1.0, 1.0, 1.000001)))


@pytest.mark.parametrize(
    ("kind", "entity_id", "message"),
    [
        ("articulation", "articulations.microwave", "component kind 'robot' differs"),
        ("object", "objects.cube", "component kind 'robot' differs"),
        ("environment", "environment", "component kind 'robot' differs"),
        ("deformable", "deformables.cloth", "component kind 'robot' differs"),
        ("light", "lights.key", "kind is not supported by the physical projection"),
        ("unknown", "unknowns.future", "kind is not supported by the physical projection"),
    ],
)
def test_plan_007_invalid_kind_or_component_pair_fails_actionably(
    plan_factory, kind: str, entity_id: str, message: str
) -> None:
    with pytest.raises(RuntimeInvariantError, match=re.escape(message)):
        project_execution_plan(plan_factory(entity_kind=kind, entity_id=entity_id, enabled=True))


def test_life_001_and_006_prepare_order_and_all_successful_native_calls_share_authority_thread(
    plan_factory,
) -> None:
    plan = plan_factory()
    trace = _CallTrace()
    projection, adapter, selected = _adapter(plan, trace)
    authority_thread_id = threading.get_ident()
    try:
        _prepare(plan, adapter, projection)
        adapter.read_world_state()
        adapter.step()
        assert selected.provider is not None
        assert selected.provider.sessions[0].world is not None
    finally:
        adapter.close()
        _TracingHandle._trace = None

    lifecycle = [
        call.operation
        for call in trace.calls
        if call.operation in {"factory", "probe", "open", "negotiate", "build", "resolve"}
    ]
    assert lifecycle == ["factory", "probe", "open", "negotiate", "build", "resolve"]
    assert all(call.thread_id == authority_thread_id for call in trace.calls)
    assert adapter.diagnostics["authority_thread_id"] == authority_thread_id
    assert trace.count("provider.runtime_diagnostics") >= 3
    assert trace.count("world.read_articulation") == 1
    assert any(call.operation.startswith("handle.") for call in trace.calls)


def test_life_004_reset_passes_none_once_and_recaptures_nonresetting_native_origin(plan_factory) -> None:
    plan = plan_factory()
    trace = _CallTrace()
    projection, adapter, selected = _adapter(plan, trace)
    try:
        _prepare(plan, adapter, projection)
        for _ in range(3):
            adapter.step()
        assert selected.provider is not None
        world = selected.provider.sessions[0].world
        assert world is not None
        native_before_reset = world.tick

        reset = adapter.reset(seed=12345)

        assert (reset.step_index, reset.sim_time_seconds) == (0, 0.0)
        assert world.reset_arguments == [None]
        assert trace.count("reset") == 1
        assert world.tick == native_before_reset
        diagnostics = adapter.diagnostics
        assert diagnostics["generation"] == 2
        assert diagnostics["local_tick"] == 0
        assert diagnostics["native_origin_step"] == native_before_reset.step_index
        assert diagnostics["native_origin_time_s"] == native_before_reset.sim_time_seconds
        assert diagnostics["last_reset_seed"] == 12345

        next_tick = adapter.step()
        assert (next_tick.step_index, next_tick.sim_time_seconds) == (1, 1.0 / 240.0)
        assert world.tick.step_index == native_before_reset.step_index + 1
    finally:
        adapter.close()
        _TracingHandle._trace = None


def test_ctl_003_shuffled_axis_command_preserves_values_and_maps_named_dofs_in_command_order(
    plan_factory,
) -> None:
    plan = plan_factory()
    trace = _CallTrace()
    projection, adapter, selected = _adapter(plan, trace)
    shuffled_axes = (_AXES[6], _AXES[0], _AXES[4], _AXES[2], _AXES[5], _AXES[1], _AXES[3])
    shuffled_values = (0.7, 0.1, 0.5, 0.3, 0.6, 0.2, 0.4)
    resource = ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm"))
    command = AppliedTrackCommand(
        track_id="shuffled-arm",
        resource=resource,
        controller=ControllerId("joint.passthrough@1"),
        command_space=CommandSpaceId("joint.position@1"),
        axes=shuffled_axes,
        values=shuffled_values,
        units=("rad",) * 7,
        frame=None,
    )
    frame = AppliedControlFrame(
        chunk_id="ctl-003-shuffled",
        session_id="phase04-contract",
        generation=1,
        apply_tick=1,
        apply_sim_time_s=1.0 / 240.0,
        elapsed_s=0.0,
        commands=(command,),
    )
    try:
        _prepare(plan, adapter, projection)
        adapter.apply_control(frame)
        assert selected.provider is not None
        world = selected.provider.sessions[0].world
        assert world is not None
        assert len(world.commands) == 1
        native = world.commands[0]
        assert native.mode is CommandMode.POSITION
        assert native.targets.shape == (1, 7)
        assert native.targets.rows() == (shuffled_values,)
        assert native.environment_indices == (0,)
        assert native.degree_of_freedom_indices == (6, 0, 4, 2, 5, 1, 3)
        assert adapter.diagnostics["native_commands"] == 1
        assert adapter.diagnostics["applied_control_trace"][-1]["axes"] == shuffled_axes
        assert adapter.diagnostics["applied_control_trace"][-1]["values"] == shuffled_values
        assert math.isclose(frame.apply_sim_time_s, projection.physics_dt_seconds, rel_tol=0.0, abs_tol=0.0)
    finally:
        adapter.close()
        _TracingHandle._trace = None
