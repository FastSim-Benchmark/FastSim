import threading

import pytest
from tests.unit.integrations.unirobosim.test_planning_raw_live import _demanded_bundle
from unirobosim.api import PlanningScenePoseState

from fastsim.integrations.unirobosim._planning_raw import _RawPlanningUnavailableError


def test_pose_reads_are_authority_atomic_do_not_publish_and_reject_stale_generation(plan_factory):
    bundle, root, world = _demanded_bundle(plan_factory, run_id="pose-authority")
    calls = []

    def pose_state(environment_index=0):
        calls.append(threading.get_ident())
        state = world.inner.planning_scene_state(environment_index)
        return PlanningScenePoseState(
            state.provider_id, state.world_id, state.generation, state.environment_index,
            state.tick, state.catalog_revision, state.catalog_content_sha256, state.world_frame_id,
            state.entities, state.links,
        )

    world.planning_scene_pose_state = pose_state
    try:
        publication = root.snapshot()
        value = root.capture_poses(generation=publication.generation, timeout=2)
        assert value.sim_tick == bundle.runtime.snapshot.tick
        assert calls and calls[0] != threading.get_ident()
        assert root.snapshot() is publication
        assert world.state_captures == 1
        root.capture_poses(generation=publication.generation, timeout=2)
        assert len(calls) == 2
        bundle.runtime.reset(timeout=2)
        with pytest.raises(_RawPlanningUnavailableError):
            root.capture_poses(generation=publication.generation, timeout=2)
    finally:
        bundle.runtime.close(timeout=2)
