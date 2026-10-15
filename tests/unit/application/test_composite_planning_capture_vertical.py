from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
import unirobosim.api as unisim_api
from tests.unit.application.test_application_planning_provider_live import (
    _at_runtime_snapshot,
    _EasyVerticalActuation,
    _EasyVerticalBackend,
    _LiveRawRoot,
    _multi_entity_publication,
    _planning_plan,
    _pose,
    _wait_until,
    create_planning_read_provider,
    planning_submission_record_count,
)
from tests.unit.application.test_service_broker import _plugin as _broker_plugin

from fastsim.application._planning_capture import _world_dependency
from fastsim.application.services import ServiceBroker
from fastsim.control import (
    ChunkStatus,
    ControlAuthorityDriver,
    ControlChunkExecutor,
    ControlService,
    ResourceCapability,
    default_passthrough_registry,
)
from fastsim.plan import content_digest, freeze, thaw
from fastsim.plugins import PluginBinding, PluginRuntimeContext
from fastsim.plugins.easy import PluginClient, PluginControlStatus
from fastsim.runtime import RuntimeKernel, RuntimeService

_RUN_ID = "run-1"


def _composite_plan():
    mission = _broker_plugin(
        "plugin://fastsim/mission",
        role="control_producer",
        bindings={"door": "articulations.fridge", "robot": "robots.arm"},
        control={"door": ["door"], "robot": ["arm"]},
        services=["control", "control.targets", "planning.capture"],
    )
    plan = _planning_plan(plugins={"mission": mission}, precedence=["mission"])
    entities = thaw(plan.entities)
    entities["environment"] = {
        "component": {"identity": "scene://test/composite", "version": "1.0.0"},
        "kind": "environment",
        "semantics": {"composite": {"schema": "fastsim-composite-scene/1"}},
    }
    entities["articulations.fridge"]["semantics"]["embedded_binding"] = {
        "schema": "fastsim-embedded-entity/1",
        "container_entity_id": "environment",
        "root_body_prim_path": "room/fridge/body",
        "link_prims": [
            {"name": "body", "prim_path": "room/fridge/body"},
            {"name": "door", "prim_path": "room/fridge/door"},
        ],
        "joint_prims": [{"name": "door_hinge", "prim_path": "room/fridge/hinge"}],
    }
    provisional = replace(plan, entities=freeze(entities))
    return replace(
        provisional,
        digest=content_digest(provisional.to_dict(include_digest=False, portable=True)),
    )


def _composite_publication(
    *,
    plan_digest: str,
    generation: int = 1,
    sequence: int = 1,
    robot_position: float = 0.0,
    door_position: float = 0.0,
):
    base = _multi_entity_publication(
        plan_digest=plan_digest,
        generation=generation,
        sequence=sequence,
        moving_x=robot_position,
        attached=False,
    )
    environment = unisim_api.PlanningEntityDescriptor(
        "environment",
        "/environment",
        unisim_api.PlanningEntityKind.OTHER,
        True,
        "frame.environment",
        ("link.environment.counter", "link.environment.wall"),
        ("frame.environment", "frame.environment.counter", "frame.environment.wall"),
        (
            "geometry.environment.counter",
            "geometry.environment.floor",
            "geometry.environment.wall",
        ),
    )
    links = (
        unisim_api.PlanningLinkDescriptor(
            "link.environment.counter",
            "environment",
            "counter",
            "frame.environment.counter",
            None,
            ("geometry.environment.counter",),
        ),
        unisim_api.PlanningLinkDescriptor(
            "link.environment.wall",
            "environment",
            "wall",
            "frame.environment.wall",
            None,
            ("geometry.environment.wall",),
        ),
    )
    frames = (
        unisim_api.PlanningFrameDescriptor(
            "frame.environment",
            unisim_api.PlanningFrameKind.ENTITY,
            "frame.world",
            "environment",
            None,
        ),
        unisim_api.PlanningFrameDescriptor(
            "frame.environment.counter",
            unisim_api.PlanningFrameKind.LINK,
            "frame.environment",
            "environment",
            "link.environment.counter",
        ),
        unisim_api.PlanningFrameDescriptor(
            "frame.environment.wall",
            unisim_api.PlanningFrameKind.LINK,
            "frame.environment",
            "environment",
            "link.environment.wall",
        ),
    )

    def box(
        geometry_id: str,
        owner_link_id: str | None,
        parent_frame_id: str,
        dimensions_m: tuple[float, float, float],
        provenance: str,
    ):
        return unisim_api.PlanningGeometryDescriptor(
            geometry_id,
            "environment",
            owner_link_id,
            parent_frame_id,
            unisim_api.PlanningGeometryPurpose.COLLISION,
            unisim_api.PlanningGeometryRepresentation.BOX,
            unisim_api.PlanningGeometryLocalPose(),
            (1.0, 1.0, 1.0),
            unisim_api.PlanningGeometryMotionClass.STATIC,
            1,
            2**32 - 1,
            provenance * 64,
            unisim_api.PlanningPrimitiveGeometry(
                unisim_api.PlanningGeometryRepresentation.BOX,
                dimensions_m,
            ),
        )

    geometries = (
        box(
            "geometry.environment.counter",
            "link.environment.counter",
            "frame.environment.counter",
            (1.0, 0.5, 0.8),
            "e",
        ),
        box(
            "geometry.environment.floor",
            None,
            "frame.environment",
            (8.0, 8.0, 0.1),
            "f",
        ),
        box(
            "geometry.environment.wall",
            "link.environment.wall",
            "frame.environment.wall",
            (8.0, 0.1, 3.0),
            "1",
        ),
    )
    source_catalog = base.catalog
    catalog = unisim_api.PlanningSceneCatalog.build(
        source_catalog.provider_id,
        source_catalog.world_id,
        generation,
        source_catalog.environment_index,
        source_catalog.catalog_revision,
        source_catalog.geometry_revision,
        tuple(sorted((*source_catalog.entities, environment), key=lambda item: item.entity_id)),
        tuple(sorted((*source_catalog.links, *links), key=lambda item: item.link_id)),
        source_catalog.joints,
        tuple(sorted((*source_catalog.frames, *frames), key=lambda item: item.frame_id)),
        tuple(sorted((*source_catalog.geometries, *geometries), key=lambda item: item.geometry_id)),
    )

    def world(x: float = 0.0):
        return _pose(unisim_api, "frame.world", x)

    source_state = base.state
    articulation_states = tuple(
        replace(item, positions=(door_position,)) if item.entity_id == "articulations.fridge" else item
        for item in source_state.articulations
    )
    link_states = tuple(
        replace(item, pose=world(2.0 + door_position)) if item.link_id == "link.fridge.door" else item
        for item in source_state.links
    )
    frame_states = tuple(
        replace(item, world_pose=world(2.0 + door_position))
        if item.frame_id in {"frame.fridge.door", "frame.fridge.handle", "frame.fridge.hinge"}
        else item
        for item in source_state.frames
    )
    geometry_transforms = tuple(
        replace(item, world_pose=world(2.0 + door_position)) if item.geometry_id == "geometry.fridge.door" else item
        for item in source_state.geometry_transforms
    )
    state = replace(
        source_state,
        catalog_content_sha256=catalog.content_sha256,
        entities=tuple(
            sorted(
                (
                    *source_state.entities,
                    unisim_api.PlanningEntityState(
                        "environment",
                        world(),
                        unisim_api.PlanningTwist("frame.world"),
                    ),
                ),
                key=lambda item: item.entity_id,
            )
        ),
        links=tuple(
            sorted(
                (
                    *link_states,
                    unisim_api.PlanningLinkState(
                        "link.environment.counter",
                        world(4.0),
                        unisim_api.PlanningTwist("frame.world"),
                    ),
                    unisim_api.PlanningLinkState(
                        "link.environment.wall",
                        world(5.0),
                        unisim_api.PlanningTwist("frame.world"),
                    ),
                ),
                key=lambda item: item.link_id,
            )
        ),
        frames=tuple(
            sorted(
                (
                    *frame_states,
                    unisim_api.PlanningFrameState("frame.environment", world()),
                    unisim_api.PlanningFrameState("frame.environment.counter", world(4.0)),
                    unisim_api.PlanningFrameState("frame.environment.wall", world(5.0)),
                ),
                key=lambda item: item.frame_id,
            )
        ),
        articulations=articulation_states,
        geometry_transforms=tuple(
            sorted(
                (
                    *geometry_transforms,
                    unisim_api.PlanningGeometryTransform("geometry.environment.counter", world(4.0)),
                    unisim_api.PlanningGeometryTransform("geometry.environment.floor", world()),
                    unisim_api.PlanningGeometryTransform("geometry.environment.wall", world(5.0)),
                ),
                key=lambda item: item.geometry_id,
            )
        ),
    )
    state.validate_against(catalog)
    return replace(
        base,
        catalog_content_sha256=catalog.content_sha256,
        catalog=catalog,
        state=state,
    )


class _CompositeCapabilities:
    def resolve(self, resource):
        axes = {
            ("articulations.fridge", "door"): ("door_hinge",),
            ("robots.arm", "arm"): ("arm_joint",),
        }[(resource.entity_id.value, resource.group.value)]
        return ResourceCapability(
            resource,
            frozenset({"joint.position@1"}),
            frozenset({"joint.passthrough@1"}),
            100.0,
            axis_units={"joint.position@1": {axis: frozenset({"rad"}) for axis in axes}},
            ordered_axes={"joint.position@1": axes},
        )


class _CompositeDependency:
    def __init__(self, provider) -> None:
        self.provider = provider

    def current(self, *, generation, scopes):
        expected_scopes, dependency = _world_dependency(
            self.provider.capture_composite(),
            profile="collision-aware",
        )
        requested = tuple(scopes)
        assert generation == dependency.generation
        assert set(requested).issubset(expected_scopes)
        return type(dependency)(
            dependency.generation,
            dependency.scene_revision,
            dependency.collision_revision,
            tuple(item for item in dependency.scoped_revisions if item[0] in requested),
        )


def _vertical(expected_motion_objects=()):
    plan = _composite_plan()
    if expected_motion_objects:
        plugins = thaw(plan.plugins)
        plugins["mission"]["access"]["planning"] = {"expected_motion_entities": list(expected_motion_objects)}
        plan = replace(plan, plugins=freeze(plugins))
    raw = _LiveRawRoot(_composite_publication(plan_digest=plan.digest))
    provider = create_planning_read_provider(plan, raw)
    backend = _EasyVerticalBackend()
    actuation = _EasyVerticalActuation()
    holder: dict[str, RuntimeKernel] = {}
    executor = ControlChunkExecutor(
        _RUN_ID,
        controller_registry=default_passthrough_registry(),
        dependency_provider=_CompositeDependency(provider),
        plan_digest=plan.digest,
        capability_provider=_CompositeCapabilities(),
        authority_submitter=lambda command, **kwargs: holder["kernel"].submit_authority(command, **kwargs),
    )
    kernel = RuntimeKernel(
        plan,
        backend,
        run_id=_RUN_ID,
        authority_participants=(ControlAuthorityDriver(executor, actuation).participant_spec(),),
    )
    holder["kernel"] = kernel
    runtime = RuntimeService(kernel)
    control = ControlService(executor)
    control.start(timeout=1.0)
    runtime.prepare(timeout=1.0)
    runtime.start(timeout=1.0)
    runtime.pause(timeout=1.0)
    publication = _at_runtime_snapshot(raw.snapshot(), runtime.snapshot)
    raw.publish(publication)
    _wait_until(lambda: provider.capture_composite().scene_state.sequence == publication.sequence)
    broker = ServiceBroker(plan, runtime, control, planning_reads=provider)
    binding = PluginBinding.from_plan(plan, "mission")
    client = PluginClient(PluginRuntimeContext(_RUN_ID, plan.digest, binding, broker.grant(binding)))
    return {
        "actuation": actuation,
        "broker": broker,
        "client": client,
        "control": control,
        "executor": executor,
        "plan": plan,
        "provider": provider,
        "raw": raw,
        "runtime": runtime,
    }


async def _wait_for_queued(executor, task) -> None:
    for _ in range(1_000):
        if executor.queued_chunk_count == 1:
            return
        if task.done():
            raise AssertionError(f"control task completed before admission: {task.result()!r}")
        await asyncio.sleep(0.001)
    raise AssertionError("control chunk was not admitted before the deadline")


async def _close_vertical(vertical) -> None:
    await vertical["client"].close()
    await vertical["broker"].close("composite vertical cleanup")
    vertical["runtime"].close(timeout=1.0)
    vertical["control"].close(timeout=1.0)


def _articulation_positions(capture) -> dict[str, tuple[float, ...]]:
    return {item.entity_id: item.positions for item in capture.view.planning.scene_state.articulation_states}


def _geometry_positions(capture) -> dict[str, tuple[float, float, float]]:
    assert capture.view.planning.geometry_transforms is not None
    return {item.geometry_id: item.world_pose.xyz_m for item in capture.view.planning.geometry_transforms.transforms}


@pytest.mark.parametrize("expected_motion_objects", [(), ("objects.box",)])
def test_composite_capture_projects_forest_static_root_geometry_motion_reset_and_control_order(
    expected_motion_objects,
) -> None:
    async def scenario() -> None:
        vertical = _vertical(expected_motion_objects)
        capture = None
        moved = None
        reset = None
        try:
            capture = await vertical["client"].capture(
                "robot",
                "arm",
                ee="ee",
                geometry=True,
                timeout=0.5,
            )
            planning = capture.view.planning
            environment = next(item for item in planning.scene_catalog.entities if item.entity_id == "environment")
            roots = tuple(
                item.link_id
                for item in planning.scene_catalog.links
                if item.entity_id == "environment" and item.parent_link_id is None
            )
            geometry_by_id = {item.geometry_id: item for item in planning.geometry_catalog.entries}

            assert environment.kind == "environment"
            assert roots == ("link.environment.counter", "link.environment.wall")
            assert geometry_by_id["geometry.environment.floor"].link_id is None
            assert geometry_by_id["geometry.environment.floor"].entity_id == "environment"
            assert "geometry.fridge.door" not in environment.geometry_ids
            assert (
                next(item for item in planning.scene_catalog.entities if item.entity_id == "articulations.fridge").kind
                == "articulation"
            )
            assert capture.view.target("robot", "arm").positions == (0.0,)
            assert _articulation_positions(capture)["articulations.fridge"] == (0.0,)
            assert _geometry_positions(capture)["geometry.environment.wall"] == (5.0, 0.0, 0.0)
            assert {item.geometry_id for item in planning.geometry_resources} == {"geometry.box.mesh"}

            control_task = asyncio.create_task(
                vertical["client"].control.joints(
                    ((0.0,), (0.4,)),
                    source=capture,
                    dt=0.01,
                    expected_motion_entities=tuple(sorted((*expected_motion_objects, "robots.arm"))),
                    timeout=2.0,
                )
            )
            capture = None
            await _wait_for_queued(vertical["executor"], control_task)
            vertical["runtime"].single_step(timeout=1.0)
            vertical["runtime"].single_step(timeout=1.0)
            control_result = await asyncio.wait_for(control_task, 1.0)
            assert control_result.status is PluginControlStatus.SUCCEEDED
            assert control_result.raw.admission is not None
            assert control_result.raw.terminal is not None
            assert control_result.raw.terminal.status is ChunkStatus.SUCCEEDED
            assert control_result.raw.admission.chunk_id == control_result.raw.terminal.chunk_id
            assert control_result.raw.admission.accepted_tick <= control_result.raw.terminal.started_tick
            assert control_result.raw.terminal.started_tick <= control_result.raw.terminal.finished_tick

            publication = _composite_publication(
                plan_digest=vertical["plan"].digest,
                sequence=vertical["runtime"].snapshot.tick + 1,
                robot_position=0.4,
                door_position=0.35,
            )
            vertical["raw"].publish(publication)
            _wait_until(lambda: vertical["provider"].capture_composite().scene_state.sequence == publication.sequence)
            moved = await vertical["client"].capture(
                "robot",
                "arm",
                ee="ee",
                geometry=True,
                timeout=0.5,
            )
            moved_planning = moved.view.planning
            assert moved.view.target("robot", "arm").positions == (0.4,)
            assert _articulation_positions(moved)["articulations.fridge"] == (0.35,)
            assert _geometry_positions(moved)["geometry.fridge.door"] == (2.35, 0.0, 0.0)
            assert _geometry_positions(moved)["geometry.environment.wall"] == (5.0, 0.0, 0.0)
            assert moved_planning.scene_state.world_revision > planning.scene_state.world_revision
            assert (
                moved_planning.geometry_transforms.transform_revision > planning.geometry_transforms.transform_revision
            )
            assert moved_planning.scene_catalog.content_sha256 == planning.scene_catalog.content_sha256
            await moved.close()
            moved = None

            reset_publication = _composite_publication(
                plan_digest=vertical["plan"].digest,
                generation=2,
            )
            vertical["raw"].reset_to(reset_publication)
            runtime_reset = vertical["runtime"].reset(timeout=1.0)
            assert runtime_reset.generation == 2
            vertical["broker"].synchronize_planning_generation(2, 1.0)
            reset = await vertical["client"].capture(
                "robot",
                "arm",
                ee="ee",
                geometry=True,
                timeout=0.5,
            )
            assert reset.view.planning.scene_state.generation == 2
            assert reset.view.target("robot", "arm").positions == (0.0,)
            assert _articulation_positions(reset)["articulations.fridge"] == (0.0,)
            assert _geometry_positions(reset)["geometry.fridge.door"] == (2.0, 0.0, 0.0)
            assert _geometry_positions(reset)["geometry.environment.wall"] == (5.0, 0.0, 0.0)
            assert reset.view.planning.scene_catalog.entities == planning.scene_catalog.entities
            assert reset.view.planning.scene_catalog.links == planning.scene_catalog.links
            assert reset.view.planning.scene_catalog.articulations == planning.scene_catalog.articulations
            assert reset.view.planning.geometry_catalog.entries == planning.geometry_catalog.entries
        finally:
            for retained in (capture, moved, reset):
                if retained is not None:
                    await retained.close()
            await _close_vertical(vertical)

        assert vertical["executor"].live_session_count == 0
        assert vertical["executor"].queued_chunk_count == 0
        assert vertical["executor"].active_chunk_count == 0
        assert vertical["raw"].opened == {}
        assert planning_submission_record_count() == 0

    asyncio.run(asyncio.wait_for(scenario(), 6.0))
