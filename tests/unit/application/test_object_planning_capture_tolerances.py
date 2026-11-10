from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from tests.unit.application.test_planning_capture_tolerances import _resolve, _rotate
from tests.unit.application.test_planning_capture_tolerances import captured_world as captured_world

from fastsim.application._planning_capture import _planning_world_equivalent
from fastsim.application._planning_capture_tolerances import (
    ObjectCaptureTolerance,
    planning_capture_tolerances_from_plan,
    resolve_capture_tolerances,
)

_OBJECT = ObjectCaptureTolerance("objects.box", 0.005236)


def _move_object(world, angle, x=0.0):
    frames = {f.frame_id for f in world.frame_catalog.frames if f.owner_entity_id == "objects.box"}
    ids = {g.geometry_id for g in world.geometry_catalog.entries if g.entity_id == "objects.box"}
    links = {link.link_id for link in world.scene_catalog.links if link.entity_id == "objects.box"}
    return replace(world, scene_state=replace(world.scene_state,
        entity_states=tuple(replace(e, pose=_rotate(e.pose, angle, x)) if e.entity_id == "objects.box" else e
                            for e in world.scene_state.entity_states),
        link_states=tuple(replace(e, pose=_rotate(e.pose, angle, x)) if e.link_id in links else e
                          for e in world.scene_state.link_states)),
        frame_transforms=tuple(replace(f, target_T_source=_rotate(f.target_T_source, angle, x))
                               if f.source_frame in frames else f for f in world.frame_transforms),
        geometry_transforms=replace(world.geometry_transforms, transforms=tuple(
            replace(g, world_pose=_rotate(g.world_pose, angle, x)) if g.geometry_id in ids else g
            for g in world.geometry_transforms.transforms)))


def test_plate_angle_requires_explicit_object_policy(captured_world):
    _, world = captured_world
    changed = _move_object(world, 0.0036711918079804463, 0.00033402442932128906)
    assert not _planning_world_equivalent(world, changed, profile="collision-aware")
    assert not _planning_world_equivalent(world, changed, profile="collision-aware", tolerances=_resolve(world))
    policy = _resolve(world, (_OBJECT,))
    assert _planning_world_equivalent(world, changed, profile="collision-aware", tolerances=policy)


@pytest.mark.parametrize("angle,x", [(0.005237, 0.0), (0.002, 0.001001)])
def test_object_policy_preserves_angle_bound_and_one_mm_translation(captured_world, angle, x):
    _, world = captured_world
    assert not _planning_world_equivalent(world, _move_object(world, angle, x), profile="collision-aware",
                                         tolerances=_resolve(world, (_OBJECT,)))


def test_object_policy_is_per_entity_and_does_not_relax_robot_root(captured_world):
    _, world = captured_world
    policy = _resolve(world, (_OBJECT,))
    assert policy.entity_angles == {"objects.box": 0.005236}
    assert policy.frame_angle("frame.world", "frame.arm") == 0.001
    assert policy.frame_angle("frame.arm", "frame.box") == 0.001
    with pytest.raises(ValueError, match="ownership"):
        resolve_capture_tolerances((ObjectCaptureTolerance("robots.arm", 0.005236),),
                                   world.scene_catalog, world.frame_catalog, world.geometry_catalog)


def test_object_compiled_policy_requires_canonical_angle_only():
    def plan(profile):
        return SimpleNamespace(entities={"objects.box": {"kind": "object", "params": {
            "planning_capture_tolerances": profile}}})
    assert planning_capture_tolerances_from_plan(plan({"angular_rad": 0.005236})) == (_OBJECT,)
    for profile in ({"angular_rad": 1}, {"angular_rad": 0.005236, "linear_m": 0.001},
                    {"angular_rad": float("nan")}, {}):
        with pytest.raises(ValueError):
            planning_capture_tolerances_from_plan(plan(profile))


@pytest.mark.parametrize("dependency", ["scene_state", "frame_transforms", "geometry_transforms"])
@pytest.mark.parametrize("angle,x,accepted", [(0.00367, 0.000334, True),
                                              (0.005237, 0.0, False), (0.002, 0.001001, False)])
def test_each_object_dependency_enforces_its_own_unchanged_translation_boundary(
    captured_world, dependency, angle, x, accepted
):
    _, world = captured_world
    changed = _move_object(world, angle, x)
    isolated = replace(world, **{dependency: getattr(changed, dependency)})
    assert _planning_world_equivalent(world, isolated, profile="collision-aware",
                                      tolerances=_resolve(world, (_OBJECT,))) is accepted
