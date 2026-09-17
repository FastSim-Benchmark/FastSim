from dataclasses import replace

import pytest
from tests.unit.application.test_application_planning_provider import (
    _demanded_plan,
    _StrictRawRoot,
    _system_publication,
)
from tests.unit.application.test_application_planning_provider_live import _multi_entity_publication, _planning_plan
from unirobosim.api import PlanningScenePoseState, Tick

from fastsim.api.scene import ScenePoseSnapshot, SceneQuery, SceneQueryError, SceneQueryErrorCode
from fastsim.application._planning_provider import create_planning_read_provider
from fastsim.integrations.unirobosim._planning_raw import _RawScenePoseSnapshot


class _PoseRoot(_StrictRawRoot):
    def __init__(self, publication):
        super().__init__(publication)
        state = publication.state
        self.pose = PlanningScenePoseState(
            state.provider_id,
            state.world_id,
            state.generation,
            state.environment_index,
            Tick(12, 0.2),
            state.catalog_revision,
            state.catalog_content_sha256,
            state.world_frame_id,
            state.entities,
            state.links,
        )
        self.reads = 0
        self.during_read = lambda: None

    def capture_poses(self, *, generation, timeout=None):
        assert generation == self.generation
        self.reads += 1
        result = _RawScenePoseSnapshot(
            self.run_id, generation, self.pose.tick.step_index, self.pose.tick.sim_time_seconds, 100, self.pose
        )
        self.during_read()
        return result


def test_fresh_poses_do_not_capture_full_planning_and_keep_scope():
    plan = _planning_plan()
    raw = _PoseRoot(_multi_entity_publication(plan_digest=plan.digest))
    provider = create_planning_read_provider(plan, raw)
    try:
        raw.capture = lambda **kwargs: pytest.fail("pose-only read refreshed full planning")
        first = provider.scene_pose_state()
        assert type(first) is ScenePoseSnapshot
        assert (first.sim_tick, first.sim_time_s) == (12, 0.2)
        assert "environment.__simulator_effective__" in {item.entity_id for item in first.entity_states}
        # A same-tick pose write must remain visible; no tick-only cache is allowed.
        original = next(item for item in raw.pose.entities if item.entity_id == "objects.box")
        moved = replace(original, pose=replace(original.pose, position_m=(1.0, 0.0, 0.0)))
        raw.pose = replace(
            raw.pose, entities=tuple(moved if item.entity_id == "objects.box" else item for item in raw.pose.entities)
        )
        second = provider.scene_pose_state(SceneQuery(entity_ids=("objects.box",)))
        assert second.entity_states[0].pose.xyz_m == (1.0, 0.0, 0.0)
        assert raw.reads == 2
        with pytest.raises(SceneQueryError):
            provider.scene_pose_state(SceneQuery(entity_ids=("unknown",)))
        raw.pose = replace(raw.pose, catalog_revision=2)
        with pytest.raises(SceneQueryError, match="catalog changed"):
            provider.scene_pose_state()
    finally:
        provider.close()
    with pytest.raises(SceneQueryError, match="closed"):
        provider.scene_pose_state()


@pytest.mark.parametrize(
    "transition,code",
    [
        ("raw_generation", SceneQueryErrorCode.STALE_GENERATION),
        ("mapped_generation", SceneQueryErrorCode.STALE_GENERATION),
        ("catalog", SceneQueryErrorCode.STALE_GENERATION),
        ("closed", SceneQueryErrorCode.SERVICE_REVOKED),
        ("failed", SceneQueryErrorCode.SERVICE_REVOKED),
    ],
)
def test_pose_provider_rechecks_identity_and_availability_after_authority_read(transition, code):
    plan = _demanded_plan()
    raw = _PoseRoot(_system_publication(run_id="pose-transition", plan_digest=plan.digest))
    provider = create_planning_read_provider(plan, raw)

    def change():
        if transition == "raw_generation":
            raw.generation = 2
        elif transition == "closed":
            provider.close()
        elif transition == "failed":
            provider._fail_worker()
        else:
            with provider._condition:
                current = provider._current
                values = {"generation": 2} if transition == "mapped_generation" else {"catalog_revision": 2}
                provider._current = replace(current, scene_catalog=replace(current.scene_catalog, **values))

    raw.during_read = change
    try:
        with pytest.raises(SceneQueryError) as caught:
            provider.scene_pose_state()
        assert caught.value.code == code
        assert raw.reads == 1
    finally:
        provider.close()


def test_pose_provider_does_not_read_authority_after_mapper_failure():
    plan = _demanded_plan()
    raw = _PoseRoot(_system_publication(run_id="pose-failed", plan_digest=plan.digest))
    provider = create_planning_read_provider(plan, raw)
    try:
        provider._fail_worker()
        with pytest.raises(SceneQueryError) as caught:
            provider.scene_pose_state()
        assert caught.value.code == SceneQueryErrorCode.SERVICE_REVOKED
        assert raw.reads == 0
    finally:
        provider.close()


@pytest.mark.parametrize(
    "field,value",
    [
        ("provider_id", "wrong-provider"),
        ("world_id", "wrong-world"),
        ("environment_index", 1),
        ("generation", 2),
    ],
)
def test_pose_provider_rejects_foreign_identity_before_mapping(field, value):
    plan = _demanded_plan()
    raw = _PoseRoot(_system_publication(run_id="pose-identity", plan_digest=plan.digest))
    provider = create_planning_read_provider(plan, raw)
    raw.pose = replace(raw.pose, **{field: value})
    try:
        with pytest.raises(SceneQueryError) as caught:
            provider.scene_pose_state()
        assert caught.value.code == SceneQueryErrorCode.STALE_GENERATION
    finally:
        provider.close()


def test_scoped_explicit_pose_query_never_refreshes_full_planning():
    from fastsim.application._planning_services import _SceneQueryGrant
    from fastsim.application.services import _RevocationToken

    plan = _planning_plan()
    raw = _PoseRoot(_multi_entity_publication(plan_digest=plan.digest))
    provider = create_planning_read_provider(plan, raw)
    grant = _SceneQueryGrant(provider, _RevocationToken("poses"), ("robots.arm",))
    try:
        raw.capture = lambda **kwargs: pytest.fail("pose authorization refreshed full planning")
        result = grant.pose_state(SceneQuery(link_ids=("link.arm.hand",)))
        assert tuple(item.entity_id for item in result.entity_states) == ("robots.arm",)
        assert tuple(item.link_id for item in result.link_states) == ("link.arm.base", "link.arm.hand")
        assert raw.reads == 1
        with pytest.raises(SceneQueryError) as caught:
            grant.pose_state(SceneQuery(entity_ids=("objects.box",)))
        assert caught.value.code == SceneQueryErrorCode.ENTITY_OUT_OF_SCOPE
        assert raw.reads == 1
    finally:
        provider.close()
