from __future__ import annotations

import asyncio
import threading
from dataclasses import replace

from tests.unit.application.test_composition_root_lifecycle import (
    _plan,
    _TraceBroker,
    _TraceBundle,
    _TraceFactory,
    _TraceRegistry,
)

from fastsim.application.composition import CompositionRoot
from fastsim.integrations.unirobosim._planning_raw import (
    _RawPlanningSnapshot,
    _RawPlanningSubscriptionClosedError,
    _RawPlanningUpdate,
)
from fastsim.plan import content_digest, freeze
from fastsim.runtime import RuntimeState


def _demanded_plan():
    plan = _plan({"reader": "extension"})
    plugin = dict(plan.plugins["reader"])
    plugin["access"] = {**dict(plugin["access"]), "services": ["scene.query"]}
    plugin["requirements"] = {
        **dict(plugin["requirements"]),
        "services": ["scene.query"],
    }
    provisional = replace(plan, plugins=freeze({"reader": plugin}))
    return replace(
        provisional,
        digest=content_digest(provisional.to_dict(include_digest=False, portable=True)),
    )


def _system_publication(*, run_id: str, plan_digest: str) -> _RawPlanningSnapshot:
    import unirobosim.api as api

    world_frame = api.PlanningFrameDescriptor(
        "frame.world",
        api.PlanningFrameKind.WORLD,
        None,
        None,
        None,
    )
    system_frame = api.PlanningFrameDescriptor(
        "frame.system",
        api.PlanningFrameKind.ENTITY,
        "frame.world",
        api.PLANNING_SYSTEM_ENTITY_ID,
        None,
    )
    entity = api.PlanningEntityDescriptor(
        api.PLANNING_SYSTEM_ENTITY_ID,
        api.PLANNING_SYSTEM_ENTITY_PATH,
        api.PlanningEntityKind.OTHER,
        True,
        "frame.system",
        (),
        ("frame.system",),
        ("geometry.ground",),
        (),
    )
    geometry = api.PlanningGeometryDescriptor(
        "geometry.ground",
        api.PLANNING_SYSTEM_ENTITY_ID,
        None,
        "frame.system",
        api.PlanningGeometryPurpose.COLLISION,
        api.PlanningGeometryRepresentation.HALFSPACE,
        api.PlanningGeometryLocalPose(),
        (1.0, 1.0, 1.0),
        api.PlanningGeometryMotionClass.STATIC,
        1,
        2**32 - 1,
        "a" * 64,
        api.PlanningHalfspaceGeometry(),
    )
    catalog = api.PlanningSceneCatalog.build(
        "provider.test",
        "world.test",
        1,
        0,
        1,
        1,
        (entity,),
        (),
        (),
        tuple(sorted((system_frame, world_frame), key=lambda item: item.frame_id)),
        (geometry,),
    )
    world_pose = api.PlanningPose(
        "frame.world",
        (0.0, 0.0, 0.0),
        (0.0, 0.0, 0.0, 1.0),
    )
    state = api.PlanningSceneState(
        "provider.test",
        "world.test",
        1,
        0,
        api.Tick(0, 0.0),
        1,
        1,
        1,
        1,
        catalog.content_sha256,
        1,
        1,
        "frame.world",
        (
            api.PlanningEntityState(
                api.PLANNING_SYSTEM_ENTITY_ID,
                world_pose,
                api.PlanningTwist("frame.world"),
            ),
        ),
        (),
        tuple(
            sorted(
                (
                    api.PlanningFrameState("frame.system", world_pose),
                    api.PlanningFrameState("frame.world", world_pose),
                ),
                key=lambda item: item.frame_id,
            )
        ),
        (),
        (api.PlanningGeometryTransform("geometry.ground", world_pose),),
        (),
    )
    state.validate_against(catalog)
    return _RawPlanningSnapshot(
        run_id=run_id,
        plan_digest=plan_digest,
        provider_id="provider.test",
        world_id="world.test",
        environment_index=0,
        generation=1,
        sim_tick=0,
        sim_time_s=0.0,
        sequence=1,
        catalog_revision=1,
        catalog_content_sha256=catalog.content_sha256,
        world_revision=1,
        geometry_revision=1,
        transform_revision=1,
        attachment_revision=1,
        catalog=catalog,
        state=state,
    )


class _StrictRawSubscription:
    def __init__(self, publication: _RawPlanningSnapshot) -> None:
        self._condition = threading.Condition()
        self._closed = False
        self._initial = _RawPlanningUpdate(publication, 1, 1, False, False, "publication")

    def next(self, timeout: float | None = None) -> _RawPlanningUpdate:
        with self._condition:
            if self._initial is not None:
                result = self._initial
                self._initial = None
                return result
            if not self._closed:
                self._condition.wait(timeout)
            if self._closed:
                raise _RawPlanningSubscriptionClosedError("raw planning subscription is closed")
        raise TimeoutError("raw planning subscription wait timed out")

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()


class _StrictRawRoot:
    def __init__(self, publication: _RawPlanningSnapshot) -> None:
        self.run_id = publication.run_id
        self.plan_digest = publication.plan_digest
        self.generation = publication.generation
        self.closed = False
        self._publication = publication
        self.subscriptions: list[_StrictRawSubscription] = []

    def snapshot(self, *, generation: int | None = None) -> _RawPlanningSnapshot:
        if generation is not None and generation != self.generation:
            raise RuntimeError("unavailable")
        return self._publication

    def capture(
        self,
        *,
        generation: int | None = None,
        timeout: float | None = None,
    ) -> _RawPlanningSnapshot:
        del timeout
        return self.snapshot(generation=generation)

    def subscribe(self, *, capacity: int) -> _StrictRawSubscription:
        assert capacity > 0
        subscription = _StrictRawSubscription(self._publication)
        self.subscriptions.append(subscription)
        return subscription

    def open_resource(self, *args, **kwargs):
        raise AssertionError((args, kwargs))

    def read_resource(self, *args, **kwargs):
        raise AssertionError((args, kwargs))

    def close_resource(self, *args, **kwargs):
        raise AssertionError((args, kwargs))


def test_composition_maps_planning_raw_after_prepare_before_broker_and_closes_mapper() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _demanded_plan()
        raw = _StrictRawRoot(_system_publication(run_id="composition-test-run", plan_digest=plan.digest))

        class RawOnlyBundle(_TraceBundle):
            @property
            def planning_raw(self):
                trace.append("bundle.planning_raw")
                assert self.runtime.state is RuntimeState.READY
                return raw

        bundle = RawOnlyBundle("composition-test-run", trace)
        broker = _TraceBroker(trace)
        registry = _TraceRegistry(
            trace,
            {"reader": _TraceFactory("plugin://test/reader", trace)},
        )
        mapped = None

        def broker_factory(plan_arg, runtime, control, *, planning_reads):
            nonlocal mapped
            assert plan_arg is plan
            assert runtime is bundle.runtime
            assert control is bundle.control
            assert planning_reads is not raw
            mapped = planning_reads
            catalog = planning_reads.scene_catalog()
            assert tuple(item.entity_id for item in catalog.entities) == ("environment.__simulator_effective__",)
            trace.append("broker.create")
            return broker

        root = await CompositionRoot.open_plan(
            plan,
            run_id="composition-test-run",
            runtime_bundle_factory=lambda plan, *, run_id: bundle,
            broker_factory=broker_factory,
            registry_factory=lambda: registry,
        )
        assert "bundle.planning_raw" not in trace

        await root.prepare()
        assert trace.index("runtime.prepare") < trace.index("bundle.planning_raw")
        assert trace.index("bundle.planning_raw") < trace.index("broker.create")
        assert trace.index("broker.create") < trace.index("grant:reader")
        await root.close()

        assert mapped is not None
        assert mapped.closed is True
        assert raw.closed is False
        assert raw.subscriptions == []

    asyncio.run(scenario())
