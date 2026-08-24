from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
from contextlib import suppress
from dataclasses import FrozenInstanceError, dataclass, field, fields, replace
from importlib import import_module

import pytest
from tests.unit.integrations.unirobosim._world_proxy import ForwardingWorld
from unirobosim.api import (
    CapabilityDeclaration,
    CapabilityId,
    CapabilitySet,
    PlanningSceneCatalog,
    PlanningSceneState,
    PlanningSceneWorld,
    ProbeReport,
    ProviderDescriptor,
    RuntimeDiagnostics,
    SessionState,
)
from unirobosim.testing import FAKE_CAPABILITIES
from unirobosim.testing.fake_backend import FakePlanningWorld, FakeSession, FakeWorld

from fastsim.application.composition import CompositionRoot
from fastsim.integrations.unirobosim import compose_unirobosim_runtime
from fastsim.integrations.unirobosim._planning_raw import (
    _RawPlanningSnapshot,
    _RawPlanningUnavailableError,
)
from fastsim.integrations.unirobosim.projection import _planning_reads_demanded, project_execution_plan
from fastsim.plan import ExecutionPlan, FrozenDict, ResolvedComponent, content_digest, freeze, thaw
from fastsim.plugins import (
    InstalledPluginFactory,
    PluginBinding,
    PluginFactoryDescriptor,
    PluginFactoryProvenance,
    PluginRuntimeContext,
    PluginStopReason,
)
from fastsim.runtime import RuntimeInvariantError, RuntimeOptions, RuntimeServiceError

_PLANNING_PARTICIPANT = "fastsim.unirobosim.planning_raw"
_SERVICES = ("frame.query", "scene.geometry", "scene.query")

_FRESH_NO_DEMAND_SCRIPT = r"""
import sys
import tempfile
from pathlib import Path

from tests.unit.integrations.unirobosim.conftest import plan_factory
from tests.unit.integrations.unirobosim.test_unirobosim_composition import _Provider, _bundle
from unirobosim.testing.fake_backend import FakeWorld

assert sys.dont_write_bytecode

module = "fastsim.integrations.unirobosim._planning_raw"
with tempfile.TemporaryDirectory() as raw:
    make = plan_factory.__wrapped__(Path(raw))
    plan = make()
    provider = _Provider()
    assert module not in sys.modules
    bundle = _bundle(plan, provider, run_id="fresh-no-demand")
    try:
        assert bundle.planning_raw is None
        assert module not in sys.modules
        kernel = bundle._UniRoboSimRuntimeBundle__kernel
        assert "fastsim.unirobosim.planning_raw" not in kernel.authority_participant_ids
        bundle.runtime.prepare(timeout=2)
        assert module not in sys.modules
        assert type(provider.sessions[0]._active_world) is FakeWorld
        bundle.runtime.start(timeout=2)
        bundle.runtime.pause(timeout=2)
        bundle.runtime.single_step(timeout=2)
        assert module not in sys.modules
        bundle.runtime.reset(timeout=2)
        assert module not in sys.modules
    finally:
        bundle.close(timeout=2)
    assert module not in sys.modules
"""


def _descriptor() -> ProviderDescriptor:
    return ProviderDescriptor(
        provider_id="bulletphysics.pybullet",
        display_name="Raw-planning integration Provider",
        version="0.9.1",
        contract_version="v0alpha5",
        capabilities=CapabilitySet((*FAKE_CAPABILITIES, CapabilityDeclaration(CapabilityId("runtime.diagnostics@1")))),
        supported_world_schema_versions=("unirobosim.world/v0alpha4", "unirobosim.world/v0alpha5"),
    )


class _PlanningWorldProxy(ForwardingWorld):
    def __init__(
        self,
        inner: FakePlanningWorld,
        *,
        block_reset: bool,
        hostile_catalog: bool,
    ) -> None:
        super().__init__(inner)
        self.block_reset = block_reset
        self.hostile_catalog = hostile_catalog
        self.reset_entered = threading.Event()
        self.reset_release = threading.Event()
        self.catalog_captures = 0
        self.state_captures = 0
        self.delta_calls = 0
        self.resource_calls = 0

    def planning_scene_catalog(self, environment_index: int = 0):
        self.catalog_captures += 1
        if self.hostile_catalog:
            return _HostilePlanningValue()
        return self.inner.planning_scene_catalog(environment_index)

    def planning_scene_state(self, environment_index: int = 0):
        self.state_captures += 1
        return self.inner.planning_scene_state(environment_index)

    def planning_scene_delta(self, base_sequence: int, environment_index: int = 0):
        self.delta_calls += 1
        return self.inner.planning_scene_delta(base_sequence, environment_index)

    def resolve_planning_geometry(self, geometry_id, representation=None, environment_index: int = 0):
        self.resource_calls += 1
        return self.inner.resolve_planning_geometry(geometry_id, representation, environment_index)

    def reset(self, environment_indices=None):
        if self.block_reset:
            self.reset_entered.set()
            if not self.reset_release.wait(2):
                raise RuntimeError("test reset release timed out")
        return self.inner.reset(environment_indices)


class _HostilePlanningValue:
    def __getattribute__(self, name: str) -> object:
        if name.startswith("__"):
            return object.__getattribute__(self, name)
        raise AssertionError("hostile planning value was inspected")


class _Session(FakeSession):
    def __init__(
        self,
        descriptor: ProviderDescriptor,
        *,
        block_reset: bool,
        hostile_catalog: bool,
    ) -> None:
        super().__init__(descriptor)
        self.block_reset = block_reset
        self.hostile_catalog = hostile_catalog
        self.returned_world: FakeWorld | _PlanningWorldProxy | None = None

    def build(self, spec):
        world = super().build(spec)
        if type(world) is FakePlanningWorld:
            self.returned_world = _PlanningWorldProxy(
                world,
                block_reset=self.block_reset,
                hostile_catalog=self.hostile_catalog,
            )
        else:
            self.returned_world = world
        return self.returned_world


class _Provider:
    def __init__(self, *, block_reset: bool = False, hostile_catalog: bool = False) -> None:
        self._descriptor = _descriptor()
        self.block_reset = block_reset
        self.hostile_catalog = hostile_catalog
        self.sessions: list[_Session] = []

    @property
    def descriptor(self) -> ProviderDescriptor:
        return self._descriptor

    def probe(self) -> ProbeReport:
        return ProbeReport(self.descriptor, True)

    def open(self) -> _Session:
        session = _Session(
            self.descriptor,
            block_reset=self.block_reset,
            hostile_catalog=self.hostile_catalog,
        )
        self.sessions.append(session)
        return session

    def runtime_diagnostics(self) -> RuntimeDiagnostics:
        live_worlds = sum(session.state.value == "ready" for session in self.sessions)
        return RuntimeDiagnostics(self.descriptor.provider_id, "direct", live_worlds, live_worlds)


@dataclass(frozen=True)
class _Distribution:
    name: str = "unirobosim-pybullet"
    version: str = "0.9.1"


@dataclass
class _EntryPoint:
    provider: _Provider
    name: str = "pybullet"
    value: str = "unirobosim_pybullet:create_provider"
    group: str = "unirobosim.backends"
    dist: _Distribution = field(default_factory=_Distribution)

    def load(self):
        return lambda *, launch_profile=None: self.provider


def _plugin(*, required: tuple[str, ...], accessible: tuple[str, ...]) -> dict[str, object]:
    return {
        "access": {"control": {}, "observe": [], "services": list(accessible)},
        "bindings": {},
        "component": {
            "identity": "plugin://example/planning-consumer",
            "manifest_sha256": "d" * 64,
            "variant": "*",
            "version": "1.0.0",
        },
        "config": {},
        "requirements": {"services": list(required)},
        "role": "data_consumer",
        "session": {},
    }


def _capture_control_plugin() -> dict[str, object]:
    services = ["control", "control.targets", "planning.capture"]
    control = {"robot": ["arm"]}
    return {
        "access": {"control": control, "observe": [], "services": services},
        "bindings": {"robot": "robots.franka"},
        "component": {
            "identity": "plugin://example/planning-capture-consumer",
            "manifest_sha256": "e" * 64,
            "variant": "*",
            "version": "1.0.0",
        },
        "config": {},
        "requirements": {
            "artifacts": {},
            "control_groups": control,
            "observation_channels": [],
            "services": services,
        },
        "role": "control_producer",
        "session": {},
    }


def _with_locked_capture_plugin(plan: ExecutionPlan) -> ExecutionPlan:
    component = ResolvedComponent(
        requested="plugin://example/planning-capture-consumer",
        identity="plugin://example/planning-capture-consumer",
        version="1.0.0",
        kind="plugin",
        manifest_sha256="e" * 64,
        manifest_source="planning-capture-consumer/plugin.yaml",
        variant="*",
        capabilities=("plugin.control_producer",),
        requires=(),
        semantics=freeze({"plugin": {}}),
        defaults=freeze({}),
        config_schema=freeze({}),
        resources=(),
    )
    candidate = replace(plan, components=(*plan.components, component), digest="")
    return replace(candidate, digest=content_digest(candidate.to_dict(include_digest=False, portable=True)))


class _ApplicationCapturePlugin:
    def __init__(self) -> None:
        self.context: PluginRuntimeContext | None = None

    async def prepare(self, context: PluginRuntimeContext) -> None:
        assert tuple(context.services) == ("control", "control.targets", "planning.capture")
        self.context = context

    async def start(self) -> None:
        return None

    async def stop(self, reason: PluginStopReason) -> None:
        assert isinstance(reason, PluginStopReason)

    async def close(self) -> None:
        return None


class _ApplicationCaptureFactory:
    def __init__(self) -> None:
        self._descriptor = PluginFactoryDescriptor(
            "plugin://example/planning-capture-consumer",
            "1.0.0",
        )
        self.instances: list[_ApplicationCapturePlugin] = []

    @property
    def descriptor(self) -> PluginFactoryDescriptor:
        return self._descriptor

    def create(self, binding: PluginBinding) -> _ApplicationCapturePlugin:
        assert binding.plugin_id == self.descriptor.plugin_id
        instance = _ApplicationCapturePlugin()
        self.instances.append(instance)
        return instance


class _ApplicationCaptureRegistry:
    def __init__(self, factory: _ApplicationCaptureFactory) -> None:
        self._installed = InstalledPluginFactory(
            factory=factory,
            provenance=PluginFactoryProvenance(
                distribution="fastsim-planning-capture-test",
                distribution_version="1.0.0",
                entry_point="fastsim.test_planning_capture",
                entry_point_value="fastsim_test_planning_capture.plugin:create_factory",
            ),
        )

    def load_selected(self, plan: ExecutionPlan) -> None:
        assert tuple(plan.plugins) == ("capture",)

    def resolve(self, binding: PluginBinding) -> InstalledPluginFactory:
        assert binding.instance == "capture"
        return self._installed


def _bundle(plan, provider: _Provider, *, run_id: str):
    return compose_unirobosim_runtime(
        plan,
        run_id=run_id,
        seed=None,
        runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
        executor_options=None,
        provider_entry_point_source=lambda: (_EntryPoint(provider),),
    )


def _with_semantics(plan: ExecutionPlan, **additions: object) -> ExecutionPlan:
    semantics = thaw(plan.components[0].semantics)
    semantics.update(additions)
    component = replace(plan.components[0], semantics=freeze(semantics))
    entities = thaw(plan.entities)
    entities["robots.franka"]["semantics"] = semantics
    candidate = replace(plan, components=(component,), entities=freeze(entities), digest="")
    return replace(
        candidate,
        digest=content_digest(candidate.to_dict(include_digest=False, portable=True)),
    )


@pytest.mark.parametrize(
    ("required", "accessible", "expected"),
    (
        (("scene.query",), ("scene.query",), True),
        (("frame.query",), ("frame.query",), True),
        (("scene.geometry",), ("scene.geometry",), True),
        (("planning.capture",), ("planning.capture",), True),
        (("planning.capture",), (), False),
        ((), ("planning.capture",), False),
        (("scene.query",), (), False),
        ((), ("scene.query",), False),
    ),
)
def test_planning_demand_is_exact_locked_requirement_access_intersection(
    plan_factory,
    required: tuple[str, ...],
    accessible: tuple[str, ...],
    expected: bool,
) -> None:
    plan = plan_factory(plugins={"reader": _plugin(required=required, accessible=accessible)})
    projection = project_execution_plan(plan)

    assert projection.planning_reads_demanded is expected
    capabilities = tuple(item.capability.value for item in projection.world_spec.requirements)
    assert ("planning.scene@2" in capabilities) is expected
    metadata = projection.world_spec.entities[0].metadata
    assert (metadata.get("planning_entity_kind") == "robot") is expected


def test_demand_scan_validates_later_plugin_after_an_earlier_match() -> None:
    valid = FrozenDict._from_canonical_items(
        (
            ("access", FrozenDict._from_canonical_items((("services", ("scene.query",)),))),
            ("requirements", FrozenDict._from_canonical_items((("services", ("scene.query",)),))),
        )
    )
    invalid = FrozenDict._from_canonical_items(
        (
            ("access", FrozenDict._from_canonical_items((("services", ("scene.query",)),))),
            ("requirements", FrozenDict._from_canonical_items((("services", (object(),)),))),
        )
    )
    plugins = FrozenDict._from_canonical_items((("a", valid), ("z", invalid)))

    with pytest.raises(RuntimeInvariantError, match="immutable string tuple"):
        _planning_reads_demanded(plugins)


@pytest.mark.parametrize(
    ("kind", "entity_id"),
    (
        ("object", "objects.cube"),
        ("articulation", "articulations.fixture"),
        ("environment", "environment"),
    ),
)
def test_demand_rejects_entity_and_component_kind_mismatch(
    plan_factory,
    kind: str,
    entity_id: str,
) -> None:
    services = ("scene.query",)
    plan = plan_factory(
        entity_kind=kind,
        entity_id=entity_id,
        plugins={"reader": _plugin(required=services, accessible=services)},
    )

    with pytest.raises(
        RuntimeInvariantError,
        match=r"component kind 'robot' differs from entity kind",
    ):
        project_execution_plan(plan)


@pytest.mark.parametrize(
    ("declaration", "value"),
    (
        ("links", ("base_link",)),
        ("frames", ("tool_frame",)),
    ),
)
def test_demand_accepts_legacy_physical_declarations_without_promoting_planning_authority(
    plan_factory,
    declaration: str,
    value: object,
) -> None:
    services = ("scene.query",)
    plan = plan_factory(plugins={"reader": _plugin(required=services, accessible=services)})

    projection = project_execution_plan(_with_semantics(plan, **{declaration: value}))

    entity = next(item for item in projection.world_spec.entities if item.path.value == "/robots/franka")
    assert "planning_frame_declarations" not in entity.metadata


def test_demand_rejects_unknown_component_semantic_fields(plan_factory) -> None:
    services = ("scene.query",)
    plan = plan_factory(plugins={"reader": _plugin(required=services, accessible=services)})

    with pytest.raises(
        RuntimeInvariantError,
        match=r"semantics must contain joints/groups/joint_units and only physical declarations",
    ):
        project_execution_plan(_with_semantics(plan, collision_geometry=("fixture_collision",)))


def test_no_demand_is_structurally_absent_in_a_fresh_process() -> None:
    command = (sys.executable, "-B", "-c", _FRESH_NO_DEMAND_SCRIPT)
    assert command[:3] == (sys.executable, "-B", "-c")
    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize(
    ("plugins", "expected"),
    (
        ({"capture": _plugin(required=("planning.capture",), accessible=("planning.capture",))}, True),
        ({"optional": _plugin(required=("planning.capture",), accessible=())}, False),
        ({"scene": _plugin(required=("scene.query",), accessible=("scene.query",))}, True),
        ({}, False),
    ),
)
def test_runtime_composition_projects_raw_planning_provider_iff_exact_demand(
    plan_factory,
    plugins: dict[str, object],
    expected: bool,
) -> None:
    plan = plan_factory(plugins=plugins)
    provider = _Provider()
    bundle = _bundle(plan, provider, run_id="planning-demand-composition")
    try:
        assert (bundle.planning_raw is not None) is expected
        assert (_PLANNING_PARTICIPANT in bundle._UniRoboSimRuntimeBundle__kernel.authority_participant_ids) is expected
    finally:
        bundle.close(timeout=2)


def test_application_normal_path_prepares_capture_only_demand_with_real_contract(
    plan_factory,
) -> None:
    async def scenario() -> None:
        plan = _with_locked_capture_plugin(
            plan_factory(
                plugins={"capture": _capture_control_plugin()},
                precedence=("capture",),
            )
        )
        provider = _Provider()
        bundles = []
        factory = _ApplicationCaptureFactory()
        registry = _ApplicationCaptureRegistry(factory)

        def runtime_bundle_factory(plan_arg, *, run_id):
            assert plan_arg is plan
            bundle = _bundle(plan_arg, provider, run_id=run_id)
            bundles.append(bundle)
            return bundle

        root = await CompositionRoot.open_plan(
            plan,
            run_id="capture-only-application",
            runtime_bundle_factory=runtime_bundle_factory,
            registry_factory=lambda: registry,
        )
        try:
            prepared = await root.prepare(timeout=2)
            assert prepared.runtime.generation == 1
            assert len(bundles) == 1
            assert bundles[0].planning_raw is not None
            assert provider.sessions[0].state is SessionState.READY
            assert len(factory.instances) == 1
            assert factory.instances[0].context is not None
        finally:
            await root.close(timeout=2)

    asyncio.run(scenario())


def test_demanded_bundle_publishes_one_exact_detached_initial_snapshot(plan_factory) -> None:
    plan = plan_factory(plugins={"reader": _plugin(required=_SERVICES, accessible=_SERVICES)})
    provider = _Provider()
    bundle = _bundle(plan, provider, run_id="raw-planning")
    root = bundle.planning_raw
    assert root is not None
    assert root.run_id == "raw-planning"
    assert root.plan_digest == plan.digest
    assert root.generation == 0
    with pytest.raises(_RawPlanningUnavailableError, match="unavailable"):
        root.snapshot()

    try:
        prepared = bundle.runtime.prepare(timeout=2)
        world = provider.sessions[0].returned_world
        assert type(world) is _PlanningWorldProxy
        assert isinstance(world, PlanningSceneWorld)
        assert prepared.generation == root.generation == 1
        assert world.catalog_captures == world.state_captures == 1
        assert world.delta_calls == world.resource_calls == 0

        snapshot = root.snapshot(generation=1)
        assert root.snapshot() is snapshot
        assert type(snapshot) is _RawPlanningSnapshot
        assert type(snapshot.catalog) is PlanningSceneCatalog
        assert type(snapshot.state) is PlanningSceneState
        assert tuple(item.name for item in fields(snapshot)) == (
            "run_id",
            "plan_digest",
            "provider_id",
            "world_id",
            "environment_index",
            "generation",
            "sim_tick",
            "sim_time_s",
            "sequence",
            "catalog_revision",
            "catalog_content_sha256",
            "world_revision",
            "geometry_revision",
            "transform_revision",
            "attachment_revision",
            "catalog",
            "state",
        )
        assert (
            snapshot.run_id,
            snapshot.plan_digest,
            snapshot.provider_id,
            snapshot.world_id,
            snapshot.environment_index,
            snapshot.generation,
            snapshot.sim_tick,
            snapshot.sim_time_s,
        ) == (
            "raw-planning",
            plan.digest,
            "bulletphysics.pybullet",
            f"fastsim-{plan.digest[:16]}",
            0,
            1,
            0,
            0.0,
        )
        assert snapshot.catalog_revision == snapshot.catalog.catalog_revision
        assert snapshot.catalog_content_sha256 == snapshot.catalog.content_sha256
        assert snapshot.world_revision == snapshot.state.world_revision
        assert snapshot.geometry_revision == snapshot.catalog.geometry_revision
        assert snapshot.transform_revision == snapshot.state.transform_revision
        assert snapshot.attachment_revision == snapshot.state.attachment_revision
        with pytest.raises(FrozenInstanceError):
            snapshot.sequence = 99
        with pytest.raises(_RawPlanningUnavailableError, match="unavailable"):
            root.snapshot(generation=2)

        adapter = bundle._UniRoboSimRuntimeBundle__adapter
        with pytest.raises(RuntimeInvariantError, match="authority thread rejected"):
            adapter._planning_capture()
        assert world.catalog_captures == world.state_captures == 1

        bundle.runtime.start(timeout=2)
        bundle.runtime.pause(timeout=2)
        assert root.snapshot() is snapshot
        assert world.catalog_captures == world.state_captures == 1
        assert world.delta_calls == world.resource_calls == 0
    finally:
        bundle.close(timeout=2)
    assert root.closed
    with pytest.raises(_RawPlanningUnavailableError, match="unavailable"):
        root.snapshot()
    bundle.close(timeout=2)


def test_reset_revokes_before_native_reset_and_republishes_one_new_generation(plan_factory) -> None:
    plan = plan_factory(plugins={"reader": _plugin(required=_SERVICES, accessible=_SERVICES)})
    provider = _Provider(block_reset=True)
    bundle = _bundle(plan, provider, run_id="raw-reset")
    root = bundle.planning_raw
    assert root is not None
    bundle.runtime.prepare(timeout=2)
    first = root.snapshot()
    world = provider.sessions[0].returned_world
    assert type(world) is _PlanningWorldProxy
    result: dict[str, object] = {}

    def reset() -> None:
        try:
            result["snapshot"] = bundle.runtime.reset(timeout=3)
        except BaseException as error:
            result["error"] = error

    thread = threading.Thread(target=reset)
    thread.start()
    assert world.reset_entered.wait(2)
    try:
        assert root.generation == 0
        with pytest.raises(_RawPlanningUnavailableError, match="unavailable"):
            root.snapshot()
    finally:
        world.reset_release.set()
        thread.join(3)
    assert not thread.is_alive()
    assert "error" not in result
    second = root.snapshot(generation=2)
    assert second is not first
    assert (second.generation, second.sim_tick, second.sim_time_s) == (2, 0, 0.0)
    assert world.catalog_captures == world.state_captures == 2
    assert world.delta_calls == world.resource_calls == 0
    bundle.close(timeout=2)


def test_hostile_non_exact_uni_value_fails_closed_without_native_leakage(plan_factory) -> None:
    services = ("scene.query",)
    plan = plan_factory(plugins={"reader": _plugin(required=services, accessible=services)})
    provider = _Provider(hostile_catalog=True)
    bundle = _bundle(plan, provider, run_id="raw-hostile")
    root = bundle.planning_raw
    assert root is not None

    with pytest.raises(RuntimeServiceError, match="PLANNING_SCENE_INCOMPLETE") as captured:
        bundle.runtime.prepare(timeout=2)
    assert "hostile planning value" not in str(captured.value)
    assert root.closed
    assert provider.sessions[0].state is SessionState.CLOSED
    with pytest.raises(_RawPlanningUnavailableError, match="unavailable"):
        root.snapshot()
    with suppress(RuntimeServiceError):
        bundle.close(timeout=2)


def test_raw_root_is_private_and_bundle_never_exposes_the_bridge(plan_factory) -> None:
    plan = plan_factory(plugins={"reader": _plugin(required=("scene.query",), accessible=("scene.query",))})
    bundle = _bundle(plan, _Provider(), run_id="raw-private")
    try:
        kernel = bundle._UniRoboSimRuntimeBundle__kernel
        assert kernel.authority_participant_ids == (
            "fastsim.control",
            _PLANNING_PARTICIPANT,
        )
        assert not hasattr(bundle, "planning_bridge")
        assert not hasattr(bundle, "planning_reads")
        assert "_RawPlanningRoot" not in import_module("fastsim.integrations.unirobosim").__all__
        root = bundle.planning_raw
        assert root is not None
        slots = frozenset(type(root).__slots__)
        assert not slots.intersection({"adapter", "world", "session", "native", "mapper", "scope", "query"})
    finally:
        bundle.close(timeout=2)
