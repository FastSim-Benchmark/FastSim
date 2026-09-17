from dataclasses import replace

import pytest
from tests.unit.integrations.unirobosim.test_planning_raw_live import _demanded_bundle
from unirobosim.api import PlanningScenePoseState

from fastsim.integrations.unirobosim._planning_raw import _RawPlanningUnavailableError


@pytest.mark.parametrize("field,value", [
    ("provider_id", "other-provider"), ("world_id", "other-world"),
    ("generation", 2), ("environment_index", 1),
])
def test_self_consistent_foreign_pose_catalog_cannot_be_relabelled_as_current_run(plan_factory, field, value):
    bundle, root, world = _demanded_bundle(plan_factory, run_id="pose-foreign-identity")
    original_catalog = world.planning_scene_catalog

    def pose_state(environment_index=0):
        state = world.inner.planning_scene_state(environment_index)
        return replace(PlanningScenePoseState(
            state.provider_id, state.world_id, state.generation, state.environment_index,
            state.tick, state.catalog_revision, state.catalog_content_sha256,
            state.world_frame_id, state.entities, state.links,
        ), **{field: value})

    world.planning_scene_pose_state = pose_state
    world.planning_scene_catalog = lambda environment_index=0: replace(
        original_catalog(environment_index), **{field: value},
    )
    try:
        with pytest.raises(_RawPlanningUnavailableError):
            root.capture_poses(generation=root.generation, timeout=2)
    finally:
        bundle.runtime.close(timeout=2)
