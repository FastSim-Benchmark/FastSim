"""Full publications keep fresh clocks while retaining unchanged immutable poses."""

from dataclasses import replace

import pytest
from tests.unit.application.test_application_planning_provider_live import _multi_entity_publication, _planning_plan

from fastsim.application._planning_provider import (
    _locked_planning_frame_intents,
    _map_geometry_transform,
    _map_planning_snapshot,
)


def test_full_publication_reuses_only_unchanged_geometry_and_resets_on_generation():
    plan = _planning_plan()
    first = _map_planning_snapshot(
        _multi_entity_publication(plan_digest=plan.digest), plan, _locked_planning_frame_intents(plan)
    )
    raw = _multi_entity_publication(plan_digest=plan.digest, sequence=2, moving_x=0.25)
    second = _map_planning_snapshot(raw, plan, _locked_planning_frame_intents(plan), previous=first)
    fresh = _map_planning_snapshot(raw, plan, _locked_planning_frame_intents(plan))
    assert second.geometry_transforms.transforms == fresh.geometry_transforms.transforms
    assert second.geometry_transforms.sim_tick == 1
    assert second.geometry_transforms.sequence == 2
    for geometry_id in ("geometry.ground", "geometry.fridge.door"):
        assert second.geometry_transform_by_id[geometry_id] is first.geometry_transform_by_id[geometry_id]
    for geometry_id in ("geometry.arm.hand", "geometry.box.mesh"):
        assert second.geometry_transform_by_id[geometry_id] is not first.geometry_transform_by_id[geometry_id]
        assert second.geometry_transform_by_id[geometry_id].world_pose.xyz_m[0] == 0.25
    reset = _map_planning_snapshot(
        _multi_entity_publication(plan_digest=plan.digest, generation=2),
        plan,
        _locked_planning_frame_intents(plan),
        previous=second,
    )
    for geometry_id in reset.geometry_transform_by_id:
        assert reset.geometry_transform_by_id[geometry_id] is not second.geometry_transform_by_id[geometry_id]


def test_reuse_does_not_accept_wrong_world_frame():
    plan = _planning_plan()
    raw = _multi_entity_publication(plan_digest=plan.digest)
    first = _map_planning_snapshot(raw, plan, _locked_planning_frame_intents(plan))
    item = raw.state.geometry_transforms[0]
    invalid = replace(item, world_pose=replace(item.world_pose, frame_id="frame.wrong"))
    with pytest.raises(RuntimeError, match="non-world frame"):
        _map_geometry_transform(invalid, first.world_frame_id, first.geometry_transform_by_id)
