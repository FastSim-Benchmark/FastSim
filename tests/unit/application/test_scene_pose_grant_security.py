import pytest
from tests.unit.application.test_scoped_planning_services import _FakePlanningReadRoot

from fastsim.api.scene import ScenePoseSnapshot, SceneQuery, SceneQueryError, SceneQueryErrorCode
from fastsim.application._planning_services import _SceneQueryGrant
from fastsim.application.services import _RevocationToken


class _PoseProvider(_FakePlanningReadRoot):
    def __init__(self):
        super().__init__(run_id="pose-scope", plan_digest="a" * 64)
        self.pose_reads = 0
        self.during_read = lambda: None

    def scene_pose_state(self, query=None):
        self.pose_reads += 1
        state = self._scene_state
        selected = tuple(item for item in state.entity_states
                         if query is None or item.entity_id in query.entity_ids)
        result = ScenePoseSnapshot(
            state.run_id, state.generation, state.sim_tick, state.sim_time_s, state.captured_monotonic_ns,
            state.catalog_revision, state.catalog_content_sha256, selected, (),
        )
        self.during_read()
        return result


def test_pose_grant_applies_locked_scope_and_rejects_explicit_foreign_entities():
    provider = _PoseProvider()
    token = _RevocationToken("pose-reader")
    grant = _SceneQueryGrant(provider, token, ("objects.box",))
    result = grant.pose_state()
    assert tuple(item.entity_id for item in result.entity_states) == ("objects.box",)
    assert provider.pose_reads == 1
    with pytest.raises(SceneQueryError) as caught:
        grant.pose_state(SceneQuery(entity_ids=("robots.franka",)))
    assert caught.value.code == SceneQueryErrorCode.ENTITY_OUT_OF_SCOPE
    assert provider.pose_reads == 1
    with pytest.raises(SceneQueryError) as caught:
        grant.pose_state(SceneQuery(entity_ids=("objects.unknown",)))
    assert caught.value.code == SceneQueryErrorCode.ENTITY_NOT_FOUND
    assert provider.pose_reads == 1


@pytest.mark.parametrize("when", ["before", "during"])
def test_pose_grant_rejects_revocation_before_or_during_authority_read(when):
    provider = _PoseProvider()
    token = _RevocationToken("pose-reader")
    grant = _SceneQueryGrant(provider, token, ("objects.box",))
    if when == "before":
        token.begin("test revocation")
    else:
        provider.during_read = lambda: token.begin("test revocation")
    with pytest.raises(SceneQueryError) as caught:
        grant.pose_state()
    assert caught.value.code == SceneQueryErrorCode.SERVICE_REVOKED
    assert provider.pose_reads == (0 if when == "before" else 1)


def test_pose_grant_rejects_generation_change_during_authority_read():
    provider = _PoseProvider()
    token = _RevocationToken("pose-reader")
    grant = _SceneQueryGrant(provider, token, ("objects.box",))
    provider.during_read = lambda: setattr(provider, "generation", 2)
    with pytest.raises(SceneQueryError) as caught:
        grant.pose_state()
    assert caught.value.code == SceneQueryErrorCode.STALE_GENERATION


def test_pose_grant_rejects_old_result_when_provider_and_grant_synchronize_during_read():
    provider = _PoseProvider()
    grant = _SceneQueryGrant(provider, _RevocationToken("pose-reader"), ("objects.box",))

    def synchronize():
        provider.generation = 2
        grant._synchronize_generation(2, 0.0)

    provider.during_read = synchronize
    with pytest.raises(SceneQueryError) as caught:
        grant.pose_state()
    assert caught.value.code == SceneQueryErrorCode.STALE_GENERATION
    assert provider.pose_reads == 1


def test_pose_grant_rejects_provider_response_outside_locked_scope():
    provider = _PoseProvider()
    original = provider.scene_pose_state
    provider.scene_pose_state = lambda query=None: original(None)
    grant = _SceneQueryGrant(provider, _RevocationToken("pose-reader"), ("objects.box",))
    with pytest.raises(SceneQueryError) as caught:
        grant.pose_state()
    assert caught.value.code == SceneQueryErrorCode.ENTITY_OUT_OF_SCOPE
