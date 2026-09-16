"""Scene-only full publications defer DTOs, while preserving query/patch closure."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from tests.unit.application.test_application_planning_provider_live import (
    _LiveRawRoot,
    _multi_entity_publication,
    _planning_plan,
)

import fastsim.application._planning_provider as mapping
from fastsim.integrations.unirobosim._planning_raw import (
    _RawPlanningChangedUpdate,
    _RawPlanningStatePatch,
    _RawPlanningUpdateEnvelope,
)


def _same_tick(raw, *, sequence, x):
    changed = _multi_entity_publication(plan_digest=raw.plan_digest, sequence=sequence, moving_x=x)
    return replace(
        changed, sim_tick=raw.sim_tick, sim_time_s=raw.sim_time_s, state=replace(changed.state, tick=raw.state.tick)
    )


def test_scene_only_full_publications_defer_projection_and_later_queries_are_coherent(monkeypatch):
    plan = _planning_plan()
    initial = _multi_entity_publication(plan_digest=plan.digest)
    raw = _LiveRawRoot(initial)
    provider = mapping.create_planning_read_provider(plan, raw)
    calls = {"mapping": 0, "geometry": 0, "frames": 0, "dynamic": 0}
    for name, key in (
        ("_map_planning_snapshot", "mapping"),
        ("GeometryTransform", "geometry"),
        ("TransformStamped", "frames"),
        ("_dynamic_store_from_mapped", "dynamic"),
    ):
        original = getattr(mapping, name)

        def count(*args, _key=key, _original=original, **kwargs):
            calls[_key] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(mapping, name, count)
    try:
        for sequence in range(2, 6):
            raw.publish(_same_tick(initial, sequence=sequence, x=sequence / 10))
            state = provider.scene_state()
            assert state.sequence == sequence and state.sim_tick == 0
            assert (
                next(item for item in state.entity_states if item.entity_id == "objects.box").pose.xyz_m[0]
                == sequence / 10
            )
            assert provider.scene_state() is state
        assert calls == {"mapping": 4, "geometry": 0, "frames": 0, "dynamic": 0}
        composite = provider.capture_composite()
        assert mapping._composite_transform_revision(composite) == 5
        assert calls["geometry"] == 0
        lookup = provider.frame_lookup("frame.world", "frame.box")
        assert lookup.sequence == 5 and lookup.target_T_source.xyz_m[0] == 0.5
        assert calls["geometry"] == 0 and calls["frames"] == 1
        with ThreadPoolExecutor(max_workers=4) as pool:
            snapshots = list(pool.map(lambda _: provider.geometry_transforms(), range(8)))
        assert all(item is snapshots[0] for item in snapshots)
        assert snapshots[0].sequence == 5 and snapshots[0].transform_revision == 5
        assert calls["geometry"] == len(initial.state.geometry_transforms)
        assert (
            next(item for item in snapshots[0].transforms if item.geometry_id == "geometry.box.mesh").world_pose.xyz_m[
                0
            ]
            == 0.5
        )
        raw.publish(_same_tick(initial, sequence=6, x=0.6))
        assert provider.scene_state().sequence == 6
        assert composite.geometry_transforms.sequence == 5
        assert composite.frame_transforms[0].sequence == 5
    finally:
        provider.close()


@pytest.mark.parametrize("field", ["frames", "geometry_transforms"])
def test_scene_read_still_rejects_non_world_projection_before_materialization(field):
    plan = _planning_plan()
    initial = _multi_entity_publication(plan_digest=plan.digest)
    raw = _LiveRawRoot(initial)
    provider = mapping.create_planning_read_provider(plan, raw)
    try:
        invalid = _same_tick(initial, sequence=2, x=0.1)
        item = getattr(invalid.state, field)[0]
        object.__setattr__(item, "world_pose", replace(item.world_pose, frame_id="wrong.world"))
        raw.publish(invalid)
        with pytest.raises(Exception, match="planning publication could not be refreshed"):
            provider.scene_state()
        assert provider._current.scene_state.sequence == 1
    finally:
        provider.close()


def test_full_then_native_patch_seeds_from_latest_lazy_publication():
    plan = _planning_plan()
    initial = _multi_entity_publication(plan_digest=plan.digest)
    raw = _LiveRawRoot(initial)
    provider = mapping.create_planning_read_provider(plan, raw)
    try:
        second = _same_tick(initial, sequence=2, x=0.2)
        raw.publish(second)
        provider.scene_state()
        assert provider._dynamic is None
        previous = provider._current
        assert previous._geometry_transforms.value is None
        box = next(item for item in second.state.geometry_transforms if item.geometry_id == "geometry.box.mesh")
        update = _RawPlanningChangedUpdate(
            _RawPlanningUpdateEnvelope(
                second.run_id,
                second.plan_digest,
                second.provider_id,
                second.world_id,
                second.environment_index,
                second.generation,
                second.sim_tick,
                second.sim_time_s,
                2,
                3,
                2,
                3,
                second.catalog_revision,
                second.catalog_revision,
                second.catalog_content_sha256,
                second.catalog_content_sha256,
                second.geometry_revision,
                second.geometry_revision,
                2,
                3,
                second.attachment_revision,
                second.attachment_revision,
            ),
            "state_patch",
            state_patch=_RawPlanningStatePatch(
                geometry_transforms=(replace(box, world_pose=replace(box.world_pose, position_m=(0.3, 0.0, 0.0))),)
            ),
            native_change_only=True,
        )
        third = provider._consume_changed_update(update, previous)
        assert third.scene_state.sequence == 3
        assert (
            next(item for item in third.scene_state.entity_states if item.entity_id == "objects.box").pose.xyz_m[0]
            == 0.2
        )
        transforms = {item.geometry_id: item for item in third.geometry_transforms.transforms}
        assert transforms["geometry.box.mesh"].world_pose.xyz_m[0] == 0.3
        assert transforms["geometry.arm.hand"].world_pose.xyz_m[0] == 0.2
        assert third.frame_world_poses["frame.box"].xyz_m[0] == 0.2
        assert previous.geometry_transforms.sequence == 2
        assert provider._dynamic is not None
    finally:
        provider.close()
