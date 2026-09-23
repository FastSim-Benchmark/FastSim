from dataclasses import replace
from math import sqrt
from types import SimpleNamespace as NS

import pytest
from unirobosim import EntityPath, KinematicState, Pose, Tick

from fastsim.integrations.unirobosim.adapter import _PlanningStaticView, _UniRoboSimAdapter
from fastsim.runtime import AuthorityGuard, RigidRenderState, RuntimeInvariantError, RuntimeSnapshot, RuntimeState


def _fixture():
    robot_path, box_path = EntityPath("/robots/arm"), EntityPath("/objects/box")
    body = NS(link_id="link.arm", entity_id="entity.arm", authored_name="tip")
    box = NS(link_id="link.box", entity_id="entity.box", authored_name="box")
    entries = tuple(NS(
        geometry_id=name, owner_link_id=link,
        parent_frame_T_geometry=NS(position_m=(1., 0., 0.), orientation_xyzw=(0., 0., 0., 1.)),
    ) for name, link in (("geometry.arm-a", body.link_id), ("geometry.arm-b", body.link_id),
                        ("geometry.box", box.link_id)))
    catalog = NS(generation=1, catalog_revision=1, geometry_revision=1, content_sha256="a" * 64,
                 links=(body, box), entities=(
        NS(entity_id=body.entity_id, path=robot_path.value, link_ids=(body.link_id,)),
        NS(entity_id=box.entity_id, path=box_path.value, link_ids=(box.link_id,)),
    ))
    reads = []
    world = NS(generation=1, tick=Tick(10, 1.), planning_scene_catalog=lambda environment: catalog)

    def read(targets, environment):
        reads.append((targets, environment))
        return tuple(KinematicState(target.target_id, target.entity_path, target.link_name, world.tick,
                                    Pose((1., 2., 3.), (0., 0., sqrt(.5), sqrt(.5))),
                                    (0., 0., 0.), (0., 0., 0.)) for target in targets)

    world.read_selected_kinematics = read
    adapter = object.__new__(_UniRoboSimAdapter)
    adapter._frame_observation_offsets = {}
    adapter._frame_observation_cache = {}
    adapter._guard = AuthorityGuard()
    adapter._guard.bind()
    adapter._state = "prepared"
    adapter._generation = 1
    adapter._native_origin_time = 0.0
    adapter._native_origin_step = 0
    adapter._local_tick = 10
    adapter._world = world
    adapter._projection = NS(physics_dt_seconds=0.1, backend=NS(alias="isaaclab"), entities=(
        NS(entity_id="robots.arm", path=robot_path), NS(entity_id="objects.box", path=box_path)))
    adapter._live = {"robots.arm": NS(projected=NS(path=robot_path))}
    adapter._live_rigids = {"objects.box": NS()}
    adapter._declared_capabilities = {"state.kinematics.selected@1"}
    adapter._planning_static_view = _PlanningStaticView((1, 1, 1, "a" * 64), catalog,
                                                        {item.geometry_id: item for item in entries})
    adapter._recorded_geometry_layout = None
    rigid = RigidRenderState("objects.box", (4., 5., 6.), (0., 0., 0., 1.), (0., 0., 0.), (0., 0., 0.))
    context = RuntimeSnapshot("run", RuntimeState.RUNNING, 10, 1., 1., 1)
    return adapter, context, (rigid,), tuple(item.geometry_id for item in entries), reads


def test_recorded_geometry_deduplicates_actual_links_and_reuses_same_frame_rigid():
    adapter, context, rigids, ids, reads = _fixture()
    actual = adapter._capture_recorded_geometry(context, ids, rigids)
    assert len(reads) == 1 and len(reads[0][0]) == 1
    assert tuple(item.geometry_id for item in actual) == ids
    assert actual[0].position_m == pytest.approx((1., 3., 3.))
    assert actual[1] == replace(actual[0], geometry_id=ids[1])
    assert actual[2].position_m == (5., 5., 6.)
    # Cached ownership never freezes physical values or re-reads rigid state.
    changed = (replace(rigids[0], position_m=(7., 8., 9.)),)
    assert adapter._capture_recorded_geometry(context, ids, changed)[2].position_m == (8., 8., 9.)
    assert len(reads) == 2


@pytest.mark.parametrize("failure", ["generation", "tick", "selection", "capability", "native_identity"])
def test_recorded_geometry_fails_closed_for_stale_or_unsupported_capture(failure):
    adapter, context, rigids, ids, reads = _fixture()
    if failure == "generation":
        context = replace(context, generation=2)
    elif failure == "tick":
        context = replace(context, tick=11)
    elif failure == "selection":
        ids = ("geometry.missing",)
    elif failure == "capability":
        adapter._declared_capabilities = set()
    else:
        read = adapter._world.read_selected_kinematics
        adapter._world.read_selected_kinematics = lambda targets, env: tuple(
            replace(item, target_id="changed") for item in read(targets, env))
    with pytest.raises(RuntimeInvariantError):
        adapter._capture_recorded_geometry(context, ids, rigids)
    if failure != "native_identity":
        assert reads == []


def test_recorded_geometry_catalog_change_invalidates_layout_before_native_read():
    adapter, context, rigids, ids, reads = _fixture()
    adapter._capture_recorded_geometry(context, ids, rigids)
    assert len(reads) == 1
    adapter._world.planning_scene_catalog = lambda environment: NS(
        generation=1, catalog_revision=2, geometry_revision=1, content_sha256="b" * 64,
    )
    with pytest.raises(RuntimeInvariantError, match="catalog is stale"):
        adapter._capture_recorded_geometry(context, ids, rigids)
    assert len(reads) == 1
    assert adapter._recorded_geometry_layout is None


def test_recorded_geometry_same_tick_native_parent_mutation_is_not_cached():
    adapter, context, rigids, ids, reads = _fixture()
    original = adapter._world.read_selected_kinematics
    first = adapter._capture_recorded_geometry(context, ids, rigids)
    adapter._world.read_selected_kinematics = lambda targets, environment: tuple(
        replace(item, pose=Pose((4., 5., 6.), item.pose.orientation_xyzw))
        for item in original(targets, environment)
    )
    second = adapter._capture_recorded_geometry(context, ids, rigids)
    assert second[0].position_m == pytest.approx((4., 6., 6.))
    assert second[0] != first[0]
    assert second[2] == first[2]
    assert len(reads) == 2
