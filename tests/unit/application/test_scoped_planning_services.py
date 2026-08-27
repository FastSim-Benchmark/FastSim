from __future__ import annotations

import asyncio
import gc
import hashlib
import statistics
import time
import weakref
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from tests.unit.application.test_composition_root_lifecycle import (
    _plan as _composition_plan,
)
from tests.unit.application.test_composition_root_lifecycle import (
    _TraceBundle,
    _TraceFactory,
    _TraceRegistry,
)
from tests.unit.application.test_service_broker import _plan, _plugin, _Provider, _roots

from fastsim.api.authority import ApplicationAuthority
from fastsim.api.frames import (
    FRAME_QUERY_SERVICE_ID,
    FrameCatalogSnapshot,
    FrameDescriptor,
    FrameKind,
    FrameQueryError,
    FrameQueryErrorCode,
    TransformStamped,
)
from fastsim.api.geometry import (
    SCENE_GEOMETRY_SERVICE_ID,
    CollisionFilterMetadata,
    GeometryCapabilities,
    GeometryCatalogEntry,
    GeometryCatalogSnapshot,
    GeometryMotionClass,
    GeometryPurpose,
    GeometryRepresentation,
    GeometryStorageKind,
    GeometryTransform,
    GeometryTransformSnapshot,
    InlineBox,
    SceneGeometryError,
    SceneGeometryErrorCode,
)
from fastsim.api.scene import (
    SCENE_QUERY_SERVICE_ID,
    EntityDescriptor,
    EntityState,
    Pose,
    SceneCatalogSnapshot,
    SceneQueryError,
    SceneQueryErrorCode,
    SceneStateSnapshot,
    Twist,
)
from fastsim.application._planning_services import planning_read_demand, planning_service_grants
from fastsim.application.composition import ApplicationLifecycleError, CompositionRoot
from fastsim.application.services import ServiceBroker
from fastsim.plan import FrozenDict, content_digest, freeze
from fastsim.plugins import (
    PLUGIN_PUBLIC_SERVICE_KEYS,
    PluginBinding,
    PluginServiceAccessError,
    PluginServiceRevokedError,
)
from fastsim.runtime import RuntimeState


def _application_control_plan(*, instance: str = "driver"):
    return _plan(
        {
            instance: _plugin(
                "plugin://example/application-authority-driver",
                role="control_producer",
                bindings={"robot": "robots.franka"},
                control={"robot": ["arm"]},
                services=["control", "control.targets"],
            )
        },
        precedence=[instance],
    )


def _pose(frame_id: str) -> Pose:
    return Pose(frame_id, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))


class _FakePlanningReadRoot:
    def __init__(self, *, run_id: str, plan_digest: str, generation: int = 1) -> None:
        self.run_id = run_id
        self.plan_digest = plan_digest
        self.generation = generation
        self.closed = False
        self.geometry_capabilities = GeometryCapabilities(
            representations=(GeometryRepresentation.BOX,),
            storage_kinds=(GeometryStorageKind.INLINE,),
            content_profiles=(),
            max_catalog_entries=8,
            max_subscription_capacity=8,
            max_resource_bytes=1024,
            max_decoded_resource_bytes=1024,
            supports_structural_deltas=True,
            supports_transform_deltas=True,
        )
        entity = EntityDescriptor(
            entity_id="objects.box",
            authored_name="box",
            kind="rigid",
            enabled=True,
            component_identity="object://test/box",
            component_version="1.0.0",
            frame_ids=("box.base",),
            geometry_ids=("box.collision",),
        )
        robot = EntityDescriptor(
            entity_id="robots.franka",
            authored_name="franka",
            kind="robot",
            enabled=True,
            component_identity="robot://test/franka",
            component_version="1.0.0",
            frame_ids=("franka.base",),
        )
        self._scene_catalog = SceneCatalogSnapshot(
            run_id,
            plan_digest,
            generation,
            1,
            "c" * 64,
            (entity, robot),
            (),
            (),
        )
        self._scene_state = SceneStateSnapshot(
            run_id,
            generation,
            0,
            0.0,
            1,
            1,
            1,
            1,
            "c" * 64,
            1,
            (
                EntityState("objects.box", _pose("world"), Twist("world", (0.0,) * 3, (0.0,) * 3)),
                EntityState("robots.franka", _pose("world"), Twist("world", (0.0,) * 3, (0.0,) * 3)),
            ),
            (),
            (),
            (),
        )
        frames = (
            FrameDescriptor("box.base", FrameKind.BASE, "world", owner_entity_id="objects.box"),
            FrameDescriptor("franka.base", FrameKind.BASE, "world", owner_entity_id="robots.franka"),
            FrameDescriptor("world", FrameKind.WORLD, None),
        )
        self._frame_catalog = FrameCatalogSnapshot(run_id, plan_digest, generation, 1, "f" * 64, frames)
        self._geometry_catalog = GeometryCatalogSnapshot(
            run_id,
            plan_digest,
            generation,
            1,
            1,
            1,
            "e" * 64,
            (
                GeometryCatalogEntry(
                    geometry_id="box.collision",
                    entity_id="objects.box",
                    link_id=None,
                    purpose=GeometryPurpose.COLLISION,
                    representation=GeometryRepresentation.BOX,
                    local_pose=_pose("box.base"),
                    scale_xyz=(1.0, 1.0, 1.0),
                    motion_class=GeometryMotionClass.STATIC,
                    collision_filter=CollisionFilterMetadata("objects", ("robot",)),
                    provenance_sha256="a" * 64,
                    inline=InlineBox((0.1, 0.1, 0.1)),
                ),
            ),
        )
        self._geometry_transforms = GeometryTransformSnapshot(
            run_id,
            generation,
            0,
            0.0,
            1,
            1,
            1,
            1,
            1,
            "e" * 64,
            1,
            1,
            "world",
            (GeometryTransform("box.collision", _pose("world")),),
            (),
        )

    def scene_catalog(self, query=None):
        del query
        return self._scene_catalog

    def scene_state(self, query=None):
        del query
        return self._scene_state

    def frame_catalog(self, query=None):
        del query
        return self._frame_catalog

    def frame_lookup(self, target_frame, source_frame, *, generation=None):
        del generation
        return TransformStamped(
            self.run_id,
            self.generation,
            0,
            0.0,
            1,
            1,
            1,
            1,
            "f" * 64,
            1,
            target_frame,
            source_frame,
            _pose(target_frame),
        )

    def geometry_catalog(self, query=None):
        del query
        return self._geometry_catalog

    def geometry_transforms(self, query=None):
        del query
        return self._geometry_transforms

    def capture_composite(self):
        return SimpleNamespace(
            provider_id="provider.test",
            world_id="world.test",
            environment_index=0,
            scene_catalog=self._scene_catalog,
            scene_state=self._scene_state,
            frame_catalog=self._frame_catalog,
            frame_transforms=(),
            geometry_catalog=self._geometry_catalog,
            geometry_transforms=self._geometry_transforms,
        )

    def subscribe_scene(self, query=None, capacity=16):
        raise AssertionError((query, capacity))

    def subscribe_frames(self, query=None, capacity=16):
        raise AssertionError((query, capacity))

    def subscribe_geometry(self, query=None, capacity=16):
        raise AssertionError((query, capacity))

    async def resolve_geometry(self, geometry_id, representation=None, query=None):
        raise AssertionError((geometry_id, representation, query))

    def synchronize_generation(self, generation, timeout=None):
        del timeout
        self.generation = generation

    def close(self):
        self.closed = True


@contextmanager
def _prepared_roots(plan):
    _, runtime, control, _ = _roots(plan)
    runtime.prepare()
    try:
        yield runtime, control
    finally:
        runtime.close()
        control.close()


def _with_planning_demand(plan, services: list[str]):
    plugins = {
        instance: {
            **dict(record),
            "access": {**dict(record["access"]), "services": services},
            "requirements": {**dict(record["requirements"]), "services": services},
        }
        for instance, record in plan.plugins.items()
    }
    provisional = replace(plan, plugins=freeze(plugins))
    return replace(
        provisional,
        digest=content_digest(provisional.to_dict(include_digest=False, portable=True)),
    )


def _with_service_sets(*, required: tuple[str, ...], accessed: tuple[str, ...]):
    plugin = _plugin("plugin://example/demand-reader", services=list(accessed))
    plugin["requirements"]["services"] = list(required)
    return _plan({"reader": plugin})


@pytest.mark.parametrize("service_key", ("frame.query", "scene.geometry", "scene.query"))
@pytest.mark.parametrize(
    ("required", "accessed", "expected"),
    (
        (False, False, False),
        (False, True, False),
        (True, False, False),
        (True, True, True),
    ),
)
def test_planning_demand_is_exact_requirement_access_intersection(
    service_key: str,
    required: bool,
    accessed: bool,
    expected: bool,
) -> None:
    plan = _with_service_sets(
        required=((service_key,) if required else ()),
        accessed=((service_key,) if accessed else ()),
    )

    assert planning_read_demand(plan) is expected


def test_planning_demand_ignores_non_planning_requirement_access_intersection() -> None:
    plan = _with_service_sets(required=("run.info",), accessed=("run.info",))

    assert planning_read_demand(plan) is False


def test_geometry_grant_compiles_4247_item_scope_and_keeps_point_resolve_below_budget() -> None:
    class ActiveToken:
        def require_active(self, service_id: str) -> None:
            del service_id

    class Resolved:
        def __init__(self) -> None:
            self.descriptor = object()
            self.closed = False

        def read(self, offset=0, length=None):
            del offset, length
            return b""

        def close(self) -> None:
            self.closed = True

    count = 4_247
    geometry_ids = tuple(f"geometry.{index:05d}" for index in range(count))
    geometry_id_set = frozenset(geometry_ids)

    class LargeProvider(_FakePlanningReadRoot):
        def __init__(self, *, run_id: str, plan_digest: str) -> None:
            super().__init__(run_id=run_id, plan_digest=plan_digest)
            shared_pose = _pose("box.base")
            shared_filter = CollisionFilterMetadata("objects", ("objects",))
            entries = tuple(
                GeometryCatalogEntry(
                    geometry_id=geometry_id,
                    entity_id="objects.box",
                    link_id=None,
                    purpose=GeometryPurpose.COLLISION,
                    representation=GeometryRepresentation.BOX,
                    local_pose=shared_pose,
                    scale_xyz=(1.0, 1.0, 1.0),
                    motion_class=GeometryMotionClass.STATIC,
                    collision_filter=shared_filter,
                    provenance_sha256="a" * 64,
                    inline=InlineBox((0.1, 0.1, 0.1)),
                )
                for geometry_id in geometry_ids
            )
            self._geometry_catalog = GeometryCatalogSnapshot(
                run_id,
                plan_digest,
                1,
                1,
                1,
                1,
                "e" * 64,
                entries,
            )
            self.geometry_catalog_calls = 0
            self.filtered_geometry_catalog_calls = 0
            self.resolve_calls = 0

        def geometry_catalog(self, query=None):
            self.geometry_catalog_calls += 1
            if query is not None:
                self.filtered_geometry_catalog_calls += 1
            return self._geometry_catalog

        async def resolve_geometry(self, geometry_id, representation=None, query=None):
            del representation
            self.resolve_calls += 1
            assert query is not None
            assert query.entity_ids == ("objects.box",)
            assert geometry_id in geometry_id_set
            return Resolved()

    plugin = _plugin(
        "plugin://example/large-geometry-reader",
        bindings={"target": "objects.box"},
        services=["scene.geometry"],
    )
    plan = _plan({"reader": plugin})
    provider = LargeProvider(run_id="run-1", plan_digest=plan.digest)
    services = planning_service_grants(
        ("scene.geometry",),
        provider,
        ActiveToken(),
        PluginBinding.from_plan(plan, "reader"),
    )
    geometry = services["scene.geometry"]

    async def scenario() -> list[int]:
        warm = await geometry.resolve(geometry_ids[0])
        warm.close()
        samples: list[int] = []
        for geometry_id in geometry_ids:
            started = time.perf_counter_ns()
            resource = await geometry.resolve(geometry_id)
            samples.append(time.perf_counter_ns() - started)
            resource.close()
        return samples

    samples = asyncio.run(scenario())
    assert statistics.median(samples) < 950_000
    assert provider.filtered_geometry_catalog_calls == 0
    assert provider.resolve_calls == count + 1
    assert len(geometry._scope_geometry_ids) == count
    assert len(geometry._resources) == 1


@pytest.mark.parametrize(
    ("required", "accessed"),
    (
        ("frame.query", "scene.geometry"),
        ("frame.query", "scene.query"),
        ("scene.geometry", "frame.query"),
        ("scene.geometry", "scene.query"),
        ("scene.query", "frame.query"),
        ("scene.query", "scene.geometry"),
    ),
)
def test_planning_demand_does_not_join_different_planning_keys(
    required: str,
    accessed: str,
) -> None:
    plan = _with_service_sets(required=(required,), accessed=(accessed,))

    assert planning_read_demand(plan) is False


def test_planning_demand_does_not_join_requirements_and_access_across_plugins() -> None:
    requirement_only = _plugin("plugin://example/requirement-only")
    requirement_only["requirements"]["services"] = ["scene.query"]
    access_only = _plugin("plugin://example/access-only", services=["scene.query"])
    access_only["requirements"]["services"] = []
    plan = _plan({"requirement_only": requirement_only, "access_only": access_only})

    assert planning_read_demand(plan) is False


class _HostileFrozenDict(FrozenDict):
    def get(self, key, default=None):
        raise AssertionError((key, default))


class _HostileStr(str):
    def __hash__(self):
        raise AssertionError("hostile service hash executed")

    def __eq__(self, other):
        raise AssertionError(other)


class _HostileTuple(tuple):
    def __iter__(self):
        raise AssertionError("hostile service tuple iteration executed")


@pytest.mark.parametrize(
    "plugins",
    (
        FrozenDict({"reader": "not-a-plugin-record"}),
        FrozenDict({"reader": _HostileFrozenDict()}),
        FrozenDict({"reader": FrozenDict({"access": FrozenDict({"services": ()})})}),
        FrozenDict({"reader": FrozenDict({"requirements": FrozenDict({"services": ()})})}),
        FrozenDict(
            {
                "reader": FrozenDict(
                    {
                        "access": FrozenDict(),
                        "requirements": FrozenDict({"services": ()}),
                    }
                )
            }
        ),
        FrozenDict(
            {
                "reader": FrozenDict(
                    {
                        "access": FrozenDict({"services": ()}),
                        "requirements": FrozenDict(),
                    }
                )
            }
        ),
        FrozenDict(
            {
                "reader": FrozenDict(
                    {
                        "access": _HostileFrozenDict({"services": ()}),
                        "requirements": FrozenDict({"services": ()}),
                    }
                )
            }
        ),
        FrozenDict(
            {
                "reader": FrozenDict(
                    {
                        "access": FrozenDict({"services": _HostileTuple(("scene.query",))}),
                        "requirements": FrozenDict({"services": ("scene.query",)}),
                    }
                )
            }
        ),
        FrozenDict(
            {
                "reader": FrozenDict(
                    {
                        "access": FrozenDict({"services": ("scene.query",)}),
                        "requirements": FrozenDict({"services": _HostileTuple(("scene.query",))}),
                    }
                )
            }
        ),
        FrozenDict(
            {
                "reader": FrozenDict(
                    {
                        "access": FrozenDict({"services": ()}),
                        "requirements": _HostileFrozenDict({"services": ()}),
                    }
                )
            }
        ),
        FrozenDict(
            {
                "reader": FrozenDict(
                    {
                        "access": FrozenDict({"services": ["scene.query"]}),
                        "requirements": FrozenDict({"services": ("scene.query",)}),
                    }
                )
            }
        ),
        FrozenDict(
            {
                "reader": FrozenDict(
                    {
                        "access": FrozenDict({"services": ("scene.query",)}),
                        "requirements": FrozenDict({"services": ["scene.query"]}),
                    }
                )
            }
        ),
        FrozenDict(
            {
                "reader": FrozenDict(
                    {
                        "access": FrozenDict({"services": (_HostileStr("scene.query"),)}),
                        "requirements": FrozenDict({"services": ("scene.query",)}),
                    }
                )
            }
        ),
        FrozenDict(
            {
                "reader": FrozenDict(
                    {
                        "access": FrozenDict({"services": ("scene.query",)}),
                        "requirements": FrozenDict({"services": (_HostileStr("scene.query"),)}),
                    }
                )
            }
        ),
    ),
    ids=(
        "non-record",
        "hostile-record",
        "missing-requirements",
        "missing-access",
        "access-missing-services",
        "requirements-missing-services",
        "hostile-access",
        "hostile-access-services-tuple",
        "hostile-requirements-services-tuple",
        "hostile-requirements",
        "access-services-list",
        "requirements-services-list",
        "hostile-access-service",
        "hostile-requirements-service",
    ),
)
def test_planning_demand_rejects_invalid_or_hostile_frozen_plugin_shapes(plugins) -> None:
    plan = _plan({"reader": _plugin("plugin://example/demand-reader")})

    with pytest.raises(TypeError):
        planning_read_demand(replace(plan, plugins=plugins))


def test_planning_demand_rejects_non_exact_plan_and_plugins_container() -> None:
    plan = _plan({"reader": _plugin("plugin://example/demand-reader")})

    with pytest.raises(TypeError):
        planning_read_demand(object())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        planning_read_demand(replace(plan, plugins=_HostileFrozenDict(plan.plugins)))


@pytest.mark.parametrize(
    ("authority", "expected_rank"),
    (
        (ApplicationAuthority.OPERATOR, (0, 1)),
        (ApplicationAuthority.BACKGROUND, (2, 0)),
    ),
)
def test_application_authority_maps_to_fixed_core_policy(authority, expected_rank) -> None:
    async def scenario() -> None:
        plan = _application_control_plan()
        _, runtime, control, executor = _roots(plan)
        control.start(timeout=1.0)
        runtime.prepare(timeout=1.0)
        provider = _FakePlanningReadRoot(run_id="run-1", plan_digest=plan.digest)
        broker = ServiceBroker(
            plan,
            runtime,
            control,
            planning_reads=provider,
            application_enabled=True,
            application_planning_reads=True,
        )
        try:
            grant = broker.grant_application(authority)
            assert grant.authority is authority
            assert grant.control is not None
            assert grant.targets is not None
            assert tuple((item.entity_id, item.resource_group) for item in grant.descriptors) == (
                ("robots.franka", "arm"),
            )
            session = await grant.control.open_session(1.0)
            assert (executor.open_policies[-1].precedence_tier, executor.open_policies[-1].priority) == expected_rank
            await session.close(1.0)
        finally:
            await broker.close("application authority policy cleanup")
            runtime.close(timeout=1.0)
            control.close(timeout=1.0)

    asyncio.run(scenario())


def test_application_without_planning_opt_in_starts_and_every_planning_read_fails_typed() -> None:
    async def scenario() -> None:
        plan = _plan({})
        with _prepared_roots(plan) as (runtime, control):
            broker = ServiceBroker(
                plan,
                runtime,
                control,
                application_enabled=True,
                application_planning_reads=False,
            )
            try:
                grant = broker.grant_application(ApplicationAuthority.READ_ONLY)
                with pytest.raises(SceneQueryError) as scene:
                    grant.scene.catalog()
                with pytest.raises(FrameQueryError) as frame:
                    grant.frames.catalog()
                with pytest.raises(SceneGeometryError) as geometry:
                    grant.geometry.catalog()
                with pytest.raises(SceneGeometryError) as capabilities:
                    _ = grant.geometry.capabilities

                for error in (scene.value, frame.value, geometry.value, capabilities.value):
                    assert error.code == "SERVICE_ACCESS_DENIED"
                    assert error.run_id == "run-1"
                    assert error.generation == 1
                    assert "planning_reads=True" in error.message
            finally:
                await broker.close("disabled application planning cleanup")

    asyncio.run(scenario())


def test_exclusive_application_rejects_overlap_but_read_only_preserves_catalog() -> None:
    async def scenario() -> None:
        plan = _application_control_plan()
        _, runtime, control, _ = _roots(plan)
        control.start(timeout=1.0)
        runtime.prepare(timeout=1.0)
        provider = _FakePlanningReadRoot(run_id="run-1", plan_digest=plan.digest)
        broker = ServiceBroker(
            plan,
            runtime,
            control,
            planning_reads=provider,
            application_enabled=True,
            application_planning_reads=True,
        )
        try:
            with pytest.raises(PluginServiceAccessError, match="overlaps configured control producers"):
                broker.grant_application(ApplicationAuthority.EXCLUSIVE)
            grant = broker.grant_application(ApplicationAuthority.READ_ONLY)
            assert grant.control is None
            assert grant.targets is not None
            assert len(grant.descriptors) == 1
        finally:
            await broker.close("application authority overlap cleanup")
            runtime.close(timeout=1.0)
            control.close(timeout=1.0)

    asyncio.run(scenario())


def test_application_principal_record_is_separate_from_plugin_namespace() -> None:
    async def scenario() -> None:
        plan = _application_control_plan(instance="application")
        _, runtime, control, _ = _roots(plan)
        control.start(timeout=1.0)
        runtime.prepare(timeout=1.0)
        provider = _FakePlanningReadRoot(run_id="run-1", plan_digest=plan.digest)
        broker = ServiceBroker(
            plan,
            runtime,
            control,
            planning_reads=provider,
            application_enabled=True,
            application_planning_reads=True,
        )
        try:
            application_grant = broker.grant_application(ApplicationAuthority.OPERATOR)
            plugin_grant = broker.grant(PluginBinding.from_plan(plan, "application"))
            assert application_grant.control is not None
            assert plugin_grant.require("control") is not application_grant.control
            assert broker._application_record is not None
            assert tuple(broker._records) == ("application",)
        finally:
            await broker.close("application identity isolation cleanup")
            runtime.close(timeout=1.0)
            control.close(timeout=1.0)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "precedence",
    (
        ["driver", "driver"],
        [],
        ["not-a-producer"],
    ),
)
def test_application_authority_fails_closed_on_invalid_precedence(precedence) -> None:
    async def scenario() -> None:
        base = _application_control_plan()
        plan = replace(base, control=freeze({"default_robot": None, "precedence": precedence}))
        _, runtime, control, _ = _roots(plan)
        runtime.prepare(timeout=1.0)
        provider = _FakePlanningReadRoot(run_id="run-1", plan_digest=plan.digest)
        broker = ServiceBroker(
            plan,
            runtime,
            control,
            planning_reads=provider,
            application_enabled=True,
            application_planning_reads=True,
        )
        try:
            with pytest.raises(PluginServiceAccessError, match=r"control\.precedence"):
                broker.grant_application(ApplicationAuthority.READ_ONLY)
        finally:
            await broker.close("invalid application precedence cleanup")
            runtime.close(timeout=1.0)
            control.close(timeout=1.0)

    asyncio.run(scenario())


def test_application_authority_rejects_numeric_priority_surface() -> None:
    async def scenario() -> None:
        plan = _application_control_plan()
        _, runtime, control, _ = _roots(plan)
        runtime.prepare(timeout=1.0)
        provider = _FakePlanningReadRoot(run_id="run-1", plan_digest=plan.digest)
        broker = ServiceBroker(
            plan,
            runtime,
            control,
            planning_reads=provider,
            application_enabled=True,
            application_planning_reads=True,
        )
        try:
            with pytest.raises(TypeError, match="ApplicationAuthority"):
                broker.grant_application(1)  # type: ignore[arg-type]
        finally:
            await broker.close("invalid application authority cleanup")
            runtime.close(timeout=1.0)
            control.close(timeout=1.0)

    asyncio.run(scenario())


def test_planning_demand_validates_every_plugin_before_returning_true() -> None:
    valid = _plugin("plugin://example/valid-reader", services=["scene.query"])
    plan = _plan({"alpha": valid})
    invalid = FrozenDict({"requirements": FrozenDict({"services": ()})})
    plugins = FrozenDict({"alpha": plan.plugins["alpha"], "zeta": invalid})

    with pytest.raises(TypeError, match="access"):
        planning_read_demand(replace(plan, plugins=plugins))


def test_broker_provider_gate_uses_intersection_before_grant_access_validation() -> None:
    access_only = _with_service_sets(required=(), accessed=("scene.query",))
    with _prepared_roots(access_only) as (runtime, control):
        broker = ServiceBroker(access_only, runtime, control, planning_reads=None)
        with pytest.raises(PluginServiceAccessError, match="exceeds the locked Plugin requirements"):
            broker.grant(PluginBinding.from_plan(access_only, "reader"))
        asyncio.run(broker.close("intersection negative cleanup"))

    requirement_only = _with_service_sets(required=("scene.query",), accessed=())
    with _prepared_roots(requirement_only) as (runtime, control):
        broker = ServiceBroker(requirement_only, runtime, control, planning_reads=None)
        services = broker.grant(PluginBinding.from_plan(requirement_only, "reader"))
        assert tuple(services) == ()
        asyncio.run(broker.close("intersection control cleanup"))


def test_exact_planning_demand_requires_one_matching_prepared_provider() -> None:
    demanded = _plan({"reader": _plugin("plugin://example/reader", services=["scene.query"])})
    no_demand = _plan({"reader": _plugin("plugin://example/reader")})
    provider = _FakePlanningReadRoot(run_id="run-1", plan_digest=demanded.digest)

    with _prepared_roots(demanded) as (runtime, control), pytest.raises(ValueError, match="exposed no provider"):
        ServiceBroker(demanded, runtime, control, planning_reads=None)
    with (
        _prepared_roots(no_demand) as (runtime, control),
        pytest.raises(ValueError, match="without locked service demand"),
    ):
        ServiceBroker(
            no_demand,
            runtime,
            control,
            planning_reads=_FakePlanningReadRoot(run_id="run-1", plan_digest=no_demand.digest),
        )

    provider.run_id = "other-run"
    with _prepared_roots(demanded) as (runtime, control), pytest.raises(ValueError, match="run_id"):
        ServiceBroker(demanded, runtime, control, planning_reads=provider)
    provider.run_id = "run-1"
    provider.plan_digest = "0" * 64
    with _prepared_roots(demanded) as (runtime, control), pytest.raises(ValueError, match="plan_digest"):
        ServiceBroker(demanded, runtime, control, planning_reads=provider)
    provider.plan_digest = demanded.digest
    provider.generation = 2
    with _prepared_roots(demanded) as (runtime, control), pytest.raises(ValueError, match="generation"):
        ServiceBroker(demanded, runtime, control, planning_reads=provider)
    provider.generation = 1
    provider.closed = True
    with _prepared_roots(demanded) as (runtime, control), pytest.raises(ValueError, match="must be open"):
        ServiceBroker(demanded, runtime, control, planning_reads=provider)


def test_scene_frame_and_geometry_grants_have_exact_ids_and_revoke_independently() -> None:
    async def scenario() -> None:
        requested = ["frame.query", "scene.geometry", "scene.query"]
        plan = _plan({"reader": _plugin("plugin://example/reader", services=requested)})
        provider = _FakePlanningReadRoot(run_id="run-1", plan_digest=plan.digest)
        with _prepared_roots(plan) as (runtime, control):
            broker = ServiceBroker(plan, runtime, control, planning_reads=provider)
            try:
                services = broker.grant(PluginBinding.from_plan(plan, "reader"))
                scene = services.require("scene.query")
                frames = services.require("frame.query")
                geometry = services.require("scene.geometry")

                assert scene.service_id == SCENE_QUERY_SERVICE_ID
                assert frames.service_id == FRAME_QUERY_SERVICE_ID
                assert geometry.service_id == SCENE_GEOMETRY_SERVICE_ID
                assert scene.catalog() is provider._scene_catalog
                assert scene.state() is provider._scene_state
                assert frames.catalog() is provider._frame_catalog
                assert geometry.catalog() is provider._geometry_catalog
                assert geometry.transforms() is provider._geometry_transforms

                await broker.revoke("reader", "focused planning service test")
                with pytest.raises(SceneQueryError) as scene_error:
                    scene.catalog()
                with pytest.raises(FrameQueryError) as frame_error:
                    frames.catalog()
                with pytest.raises(SceneGeometryError) as geometry_error:
                    geometry.catalog()
                assert scene_error.value.code == SceneQueryErrorCode.SERVICE_REVOKED.value
                assert frame_error.value.code == FrameQueryErrorCode.SERVICE_REVOKED.value
                assert geometry_error.value.code == SceneGeometryErrorCode.SERVICE_REVOKED.value
                assert scene_error.value.message == "scene query service grant is revoked"
                assert frame_error.value.message == "frame query service grant is revoked"
                assert geometry_error.value.message == "scene geometry service grant is revoked"
                for public_error in (scene_error.value, frame_error.value, geometry_error.value):
                    assert public_error.__cause__ is None
                    assert public_error.__context__ is None
                    assert "focused planning service test" not in str(public_error)
                assert provider.closed is False
            finally:
                await broker.close("focused test cleanup")

    asyncio.run(scenario())


def test_revoked_planning_grants_detach_nested_private_errors_and_live_tracebacks() -> None:
    private_reason = "other-plugin at /private/plugin.sock"
    sidecars: list[weakref.ReferenceType[object]] = []
    hostile_class_reads = 0

    class Sidecar:
        pass

    class ForgedExceptionSidecar:
        @property
        def __class__(self):
            nonlocal hostile_class_reads
            hostile_class_reads += 1
            return PluginServiceRevokedError

    class RaisingClassSidecar:
        @property
        def __class__(self):
            nonlocal hostile_class_reads
            hostile_class_reads += 1
            raise AssertionError("containment executed hostile __class__")

    class PoisonToken:
        def require_active(self, service_id: str) -> None:
            sidecar = Sidecar()
            forged = ForgedExceptionSidecar()
            raising = RaisingClassSidecar()
            sidecars.append(weakref.ref(sidecar))
            sidecars.extend((weakref.ref(forged), weakref.ref(raising)))
            nested = RuntimeError(private_reason, sidecar, forged, raising)
            error = PluginServiceRevokedError(
                service_id=service_id,
                instance="private-other-plugin",
                reason=private_reason,
            )
            error.sidecar = sidecar
            error.forged_exception_sidecar = forged
            error.raising_class_sidecar = raising
            error.__cause__ = nested
            raise error

    def capture(service, operation):
        captured = None
        caller_sidecar = Sidecar()
        sidecars.append(weakref.ref(caller_sidecar))
        caller = RuntimeError("CALLER_SECRET_/private/caller.sock", caller_sidecar)
        caller.marker = caller_sidecar
        caller.add_note("caller-owned note")
        try:
            try:
                raise caller
            except RuntimeError as active:
                caller_cause = LookupError("caller-owned cause")
                caller_context = ArithmeticError("caller-owned context")
                active.__cause__ = caller_cause
                active.__context__ = caller_context
                before = (
                    active.args,
                    active.__traceback__,
                    active.__cause__,
                    active.__context__,
                    tuple(active.__notes__),
                    active.__dict__.get("marker"),
                )
                try:
                    operation()
                finally:
                    after = (
                        active.args,
                        active.__traceback__,
                        active.__cause__,
                        active.__context__,
                        tuple(active.__notes__),
                        active.__dict__.get("marker"),
                    )
                    assert after == before
        except (SceneQueryError, FrameQueryError, SceneGeometryError) as error:
            captured = error
        caller = None
        caller_sidecar = None
        caller_cause = caller_context = before = after = None
        del service, operation
        assert captured is not None
        return captured

    requested = ("frame.query", "scene.geometry", "scene.query")
    plan = _plan({"reader": _plugin("plugin://example/reader", services=list(requested))})
    provider = _FakePlanningReadRoot(run_id="run-1", plan_digest=plan.digest)
    services = planning_service_grants(
        requested,
        provider,
        PoisonToken(),
        PluginBinding.from_plan(plan, "reader"),
    )
    scene = services["scene.query"]
    frame = services["frame.query"]
    geometry = services["scene.geometry"]
    errors = (
        capture(scene, scene.catalog),
        capture(frame, frame.catalog),
        capture(geometry, geometry.catalog),
    )
    scene = frame = geometry = services = None
    gc.collect()

    assert hostile_class_reads == 0
    assert all(reference() is None for reference in sidecars)
    expected = (
        (SceneQueryErrorCode.SERVICE_REVOKED.value, "scene query service grant is revoked"),
        (FrameQueryErrorCode.SERVICE_REVOKED.value, "frame query service grant is revoked"),
        (SceneGeometryErrorCode.SERVICE_REVOKED.value, "scene geometry service grant is revoked"),
    )
    for public_error, (code, message) in zip(errors, expected, strict=True):
        assert (public_error.code, public_error.message) == (code, message)
        assert public_error.__cause__ is None
        assert public_error.__context__ is None
        assert private_reason not in repr(public_error.args)
        traceback = public_error.__traceback__
        while traceback is not None:
            values = tuple(traceback.tb_frame.f_locals.values())
            assert not any(value is provider for value in values)
            assert not any(isinstance(value, PluginServiceRevokedError) for value in values)
            traceback = traceback.tb_next


@pytest.mark.parametrize(
    ("field", "malformed"),
    (
        ("code", "PRIVATE_NATIVE_/private/vendor/mesh.usd"),
        ("message", "invalid\x00message"),
        ("run_id", "invalid\x00run"),
        ("generation", 0),
    ),
)
def test_planning_grants_replace_malformed_public_errors_with_typed_fallbacks(
    field: str,
    malformed: str | int,
) -> None:
    class MalformedProvider(_FakePlanningReadRoot):
        def _raise(self, error):
            setattr(error, field, malformed)
            raise error

        def scene_catalog(self, query=None):
            del query
            self._raise(
                SceneQueryError(
                    SceneQueryErrorCode.SERVICE_REVOKED,
                    "bounded scene failure",
                    run_id=self.run_id,
                    generation=self.generation,
                )
            )

        def frame_catalog(self, query=None):
            del query
            self._raise(
                FrameQueryError(
                    FrameQueryErrorCode.SERVICE_REVOKED,
                    "bounded frame failure",
                    run_id=self.run_id,
                    generation=self.generation,
                )
            )

        def geometry_catalog(self, query=None):
            del query
            self._raise(
                SceneGeometryError(
                    SceneGeometryErrorCode.SERVICE_REVOKED,
                    "bounded geometry failure",
                    run_id=self.run_id,
                    generation=self.generation,
                )
            )

    class ActiveToken:
        def require_active(self, service_id: str) -> None:
            del service_id

    requested = ("frame.query", "scene.geometry", "scene.query")
    plan = _plan({"reader": _plugin("plugin://example/reader", services=list(requested))})
    provider = MalformedProvider(run_id="run-1", plan_digest=plan.digest)
    services = planning_service_grants(
        requested,
        provider,
        ActiveToken(),
        PluginBinding.from_plan(plan, "reader"),
    )
    cases = (
        (services["scene.query"].catalog, SceneQueryError),
        (services["frame.query"].catalog, FrameQueryError),
        (services["scene.geometry"].catalog, SceneGeometryError),
    )
    caller = RuntimeError("caller-owned active error")
    caller.marker = object()
    caller.add_note("caller-owned note")
    try:
        raise caller
    except RuntimeError as active:
        before = (active.args, active.__traceback__, tuple(active.__notes__), active.marker)
        for operation, error_type in cases:
            with pytest.raises(error_type) as captured:
                operation()
            public = captured.value
            assert public.code == "SERVICE_ACCESS_DENIED"
            assert public.message == "planning service returned an invalid public error"
            assert public.run_id is None
            assert public.generation is None
            assert public.__cause__ is None
            assert public.__context__ is None
            assert (active.args, active.__traceback__, tuple(active.__notes__), active.marker) == before


def test_exact_v2_eleven_service_catalog_is_fully_consumable(tmp_path) -> None:
    async def scenario() -> None:
        artifact = tmp_path / "policy.bin"
        payload = b"exact-eleven-service-catalog"
        artifact.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        # Keep this gate scoped to the original role-neutral v2 catalog.  New
        # public services may be role-restricted (for example run.output is
        # data_consumer-only), so PLUGIN_PUBLIC_SERVICE_KEYS is intentionally
        # not equivalent to "grant every key to one interface plugin".
        expected_ids = {
            "artifact.read": "fastsim.artifact.read@1",
            "control": "fastsim.control@1",
            "control.targets": "fastsim.control.targets@1",
            "event.publish": "fastsim.event.publish@1",
            "frame.query": "fastsim.frame.query@3",
            "observations": "fastsim.observations@1",
            "planning.capture": "fastsim.planning.capture@1",
            "run.info": "fastsim.run.info@1",
            "scenario.read": "fastsim.scenario.read@1",
            "scene.geometry": "fastsim.scene.geometry@2",
            "scene.query": "fastsim.scene.query@3",
        }
        requested = sorted(expected_ids)
        plugin = _plugin(
            "plugin://example/all-services",
            role="interface",
            bindings={"robot": "robots.franka"},
            control={"robot": ["arm"]},
            observe=["sensor.allowed"],
            services=requested,
            artifacts={
                "policy": {
                    "cache_hit": True,
                    "format": "bin",
                    "local_path": str(artifact),
                    "requested_uri": "policy.bin",
                    "resolved_uri": artifact.as_uri(),
                    "sha256": digest,
                }
            },
            scenario_inputs={"behavior": "none", "evaluation": "none", "scene": "required"},
        )
        plan = _plan({"all_services": plugin}, precedence=["all_services"])
        kernel, runtime, control, _ = _roots(plan)
        kernel.observations.register(_Provider("sensor.allowed", 1.0))
        runtime.prepare()
        broker = ServiceBroker(
            plan,
            runtime,
            control,
            planning_reads=_FakePlanningReadRoot(run_id="run-1", plan_digest=plan.digest),
        )
        try:
            services = broker.grant(PluginBinding.from_plan(plan, "all_services"))
            assert frozenset(services) == frozenset(expected_ids)
            assert frozenset(expected_ids) < PLUGIN_PUBLIC_SERVICE_KEYS
            assert {key: services.require(key).service_id for key in services} == expected_ids

            resolved = await services.require("artifact.read").resolve("policy")
            assert (resolved.sha256, resolved.size_bytes) == (digest, len(payload))
            session = await services.require("control").open_session()
            capture = await services.require("planning.capture").capture(session_id=session.session_id)
            assert capture.view.session_id == session.session_id
            await capture.close()
            await session.close(0.1)
            assert services.require("control.targets").get("robot", "arm").entity_id == "robots.franka"
            assert [item.key.value for item in services.require("observations").descriptors] == ["sensor.allowed"]
            assert services.require("run.info").get().plan_digest == plan.digest
            assert services.require("event.publish").publish("gate.ready", {"count": 11}).sequence == 1
            assert services.require("scenario.read").get("scene") == FrozenDict()
            assert services.require("scene.query").catalog().run_id == "run-1"
            assert services.require("frame.query").catalog().run_id == "run-1"
            assert services.require("scene.geometry").catalog().run_id == "run-1"
        finally:
            await broker.close("exact eleven-service gate cleanup")
            runtime.close()
            control.close()

    asyncio.run(scenario())


def test_each_plugin_receives_only_requested_planning_services_and_broker_owns_mapped_root() -> None:
    async def scenario() -> None:
        plan = _plan(
            {
                "scene_reader": _plugin("plugin://example/scene-reader", services=["scene.query"]),
                "geometry_reader": _plugin("plugin://example/geometry-reader", services=["scene.geometry"]),
                "no_reader": _plugin("plugin://example/no-reader"),
            }
        )
        provider = _FakePlanningReadRoot(run_id="run-1", plan_digest=plan.digest)
        with _prepared_roots(plan) as (runtime, control):
            broker = ServiceBroker(plan, runtime, control, planning_reads=provider)
            scene_services = broker.grant(PluginBinding.from_plan(plan, "scene_reader"))
            geometry_services = broker.grant(PluginBinding.from_plan(plan, "geometry_reader"))
            no_services = broker.grant(PluginBinding.from_plan(plan, "no_reader"))
            scene = scene_services.require("scene.query")
            geometry = geometry_services.require("scene.geometry")

            assert tuple(scene_services) == ("scene.query",)
            assert tuple(geometry_services) == ("scene.geometry",)
            assert tuple(no_services) == ()
            assert scene is not geometry

            await broker.revoke("scene_reader", "independent grant test")
            with pytest.raises(SceneQueryError):
                scene.catalog()
            assert geometry.catalog() is provider._geometry_catalog

            await broker.close("focused test cleanup")
            assert provider.closed is True

    asyncio.run(scenario())


def test_composition_rejects_legacy_public_provider_property() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _with_planning_demand(_composition_plan({"reader": "extension"}), ["scene.query"])
        provider = _FakePlanningReadRoot(run_id="composition-test-run", plan_digest=plan.digest)

        class PreparedOnlyBundle(_TraceBundle):
            @property
            def planning_reads(self):
                trace.append("bundle.planning_reads")
                assert self.runtime.state is RuntimeState.READY
                return provider

        bundle = PreparedOnlyBundle("composition-test-run", trace)
        registry = _TraceRegistry(
            trace,
            {"reader": _TraceFactory("plugin://test/reader", trace)},
        )

        def broker_factory(plan_arg, runtime, control, *, planning_reads):
            raise AssertionError((plan_arg, runtime, control, planning_reads))

        root = await CompositionRoot.open_plan(
            plan,
            run_id="composition-test-run",
            runtime_bundle_factory=lambda plan, *, run_id: bundle,
            broker_factory=broker_factory,
            registry_factory=lambda: registry,
        )
        assert "bundle.planning_reads" not in trace
        assert "broker.create" not in trace

        with pytest.raises(ApplicationLifecycleError, match="exposed no raw provider"):
            await root.prepare()
        assert "bundle.planning_reads" not in trace
        assert "broker.create" not in trace

    asyncio.run(scenario())


def test_composition_rejects_missing_demanded_provider_before_broker_or_grant() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _with_planning_demand(_composition_plan({"reader": "extension"}), ["scene.query"])
        bundle = _TraceBundle("composition-test-run", trace)
        registry = _TraceRegistry(
            trace,
            {"reader": _TraceFactory("plugin://test/reader", trace)},
        )

        def forbidden_broker_factory(plan, runtime, control, *, planning_reads):
            raise AssertionError((plan, runtime, control, planning_reads))

        root = await CompositionRoot.open_plan(
            plan,
            run_id="composition-test-run",
            runtime_bundle_factory=lambda plan, *, run_id: bundle,
            broker_factory=forbidden_broker_factory,
            registry_factory=lambda: registry,
        )
        with pytest.raises(ApplicationLifecycleError, match="planning-read services are demanded"):
            await root.prepare()
        assert not any(item.startswith("grant:") for item in trace)
        assert trace.count("runtime.close") == 1
        assert trace.count("control.close") == 1
        assert "broker.close" not in trace

    asyncio.run(scenario())
