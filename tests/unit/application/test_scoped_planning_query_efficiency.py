"""Scope query efficiency must preserve admission, freshness and selection rules."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from tests.unit.application.test_application_planning_provider_live import (
    _LiveRawRoot,
    _multi_entity_publication,
    _planning_plan,
)
from tests.unit.application.test_planning_point_closures import _raw as _closure_raw

from fastsim.api.frames import FrameQuery, FrameQueryError
from fastsim.api.geometry import AxisAlignedBoundingBox, GeometryPurpose, GeometryQuery, SceneGeometryError
from fastsim.api.scene import LinkDescriptor, LinkState, SceneQuery, SceneQueryError, validate_scene_state_against
from fastsim.application import _planning_provider as mapping
from fastsim.application._planning_services import _FrameQueryGrant, _SceneGeometryGrant, _SceneQueryGrant


@pytest.fixture
def provider():
    plan = _planning_plan()
    raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
    provider = mapping.create_planning_read_provider(plan, raw)
    try:
        yield plan, raw, provider
    finally:
        provider.close()


@pytest.mark.parametrize("query", [None, SceneQuery(enabled=True)])
def test_scoped_state_reads_once_and_observes_same_tick_writes(provider, query):
    plan, raw, root = provider
    grant = _SceneQueryGrant(root, SimpleNamespace(require_active=lambda _: None), ("robots.arm",))
    first = grant.state(query)
    assert raw.capture_calls == 1
    updated = _multi_entity_publication(plan_digest=plan.digest, sequence=2, moving_x=0.4)
    updated = replace(
        updated, sim_tick=0, sim_time_s=0.0, state=replace(updated.state, tick=raw._publication.state.tick)
    )
    raw.publish(updated)
    second = grant.state(query)
    assert raw.capture_calls == 2
    assert second.sim_tick == first.sim_tick == 0 and second.sequence == 2
    assert next(item for item in second.link_states if item.link_id == "link.arm.hand").pose.xyz_m[0] == 0.4
    assert next(item for item in first.link_states if item.link_id == "link.arm.hand").pose.xyz_m[0] == 0.0


def test_scoped_frame_catalog_reads_once(provider):
    _, raw, root = provider
    grant = _FrameQueryGrant(root, SimpleNamespace(require_active=lambda _: None), ("robots.arm",))
    result = grant.catalog()
    assert raw.capture_calls == 1
    assert "frame.arm.hand" in {item.frame_id for item in result.frames}
    assert "frame.fridge.door" not in {item.frame_id for item in result.frames}


@pytest.mark.parametrize(
    "kind,query,code",
    [
        ("scene", SceneQuery(entity_ids=("unknown",)), "ENTITY_NOT_FOUND"),
        ("scene", SceneQuery(entity_ids=("objects.box",)), "ENTITY_OUT_OF_SCOPE"),
        ("scene", SceneQuery(link_ids=("link.fridge.door",)), "ENTITY_OUT_OF_SCOPE"),
        ("frame", FrameQuery(frame_ids=("unknown",)), "FRAME_NOT_FOUND"),
        ("frame", FrameQuery(entity_ids=("objects.box",)), "ENTITY_OUT_OF_SCOPE"),
        ("frame", FrameQuery(frame_ids=("frame.fridge.door",)), "ENTITY_OUT_OF_SCOPE"),
    ],
)
def test_explicit_ids_keep_existence_and_scope_checks(provider, kind, query, code):
    _, raw, root = provider
    cls = _SceneQueryGrant if kind == "scene" else _FrameQueryGrant
    grant = cls(root, SimpleNamespace(require_active=lambda _: None), ("robots.arm",))
    with pytest.raises((SceneQueryError, FrameQueryError)) as caught:
        grant.catalog(query)
    assert caught.value.code == code
    assert raw.capture_calls == 1


@pytest.mark.parametrize("kind", ["scene", "frame"])
@pytest.mark.parametrize("failure", ["generation", "revoked"])
def test_fast_scope_path_keeps_generation_and_revocation_checks(provider, kind, failure):
    _, raw, root = provider
    cls = _SceneQueryGrant if kind == "scene" else _FrameQueryGrant
    grant = cls(root, SimpleNamespace(require_active=lambda _: None), ("robots.arm",))
    if failure == "generation":
        raw.generation += 1
    else:
        root.close()
    with pytest.raises((SceneQueryError, FrameQueryError)) as caught:
        grant.catalog()
    assert caught.value.code == ("STALE_GENERATION" if failure == "generation" else "SERVICE_REVOKED")
    assert raw.capture_calls == 0


def test_catalog_only_does_not_materialize_transforms_and_preserves_attachments(provider):
    plan, raw, root = provider
    raw.publish(_multi_entity_publication(plan_digest=plan.digest, sequence=2, moving_x=0.1))
    query = GeometryQuery(entity_ids=("objects.box", "robots.arm"))
    catalog = root.geometry_catalog(query)
    current = root._current
    assert current._geometry_transforms.value is None
    assert current._geometry_transform_by_id.value is None
    transforms = root.geometry_transforms(query)
    assert transforms.catalog_content_sha256 == catalog.content_sha256
    assert tuple(item.geometry_id for item in transforms.transforms) == tuple(
        item.geometry_id for item in catalog.entries
    )
    assert tuple(item.attachment_id for item in transforms.attachments) == ("attachment.hand-box",)
    assert current._geometry_transform_by_id.value is None  # no AABB needs the index
    box_only = root.geometry_transforms(GeometryQuery(entity_ids=("objects.box",)))
    assert box_only.attachments == ()


def test_aabb_catalog_uses_new_world_pose_on_same_tick(provider):
    plan, raw, root = provider
    query = GeometryQuery(
        entity_ids=("robots.arm",), aabb=AxisAlignedBoundingBox("frame.world", (-1.0, -1.0, -1.0), (1.0, 1.0, 1.0))
    )
    assert root.geometry_catalog(query).entries
    updated = _multi_entity_publication(plan_digest=plan.digest, sequence=2, moving_x=10.0)
    updated = replace(
        updated, sim_tick=0, sim_time_s=0.0, state=replace(updated.state, tick=raw._publication.state.tick)
    )
    raw.publish(updated)
    assert root.geometry_catalog(query).entries == ()
    assert root._current._geometry_transform_by_id.value is not None
    with pytest.raises(SceneGeometryError) as caught:
        root.geometry_catalog(replace(query, aabb=replace(query.aabb, frame_id="missing.frame")))
    assert caught.value.code == "GEOMETRY_NOT_FOUND"
    with pytest.raises(SceneGeometryError) as caught:
        root.geometry_catalog(GeometryQuery(entity_ids=("missing.entity",)))
    assert caught.value.code == "ENTITY_NOT_FOUND"


def _branched_scene(current):
    catalog, state = current.scene_catalog, current.scene_state
    entity = next(item for item in catalog.entities if item.entity_id == "robots.arm")
    articulation = next(item for item in catalog.articulations if item.entity_id == "robots.arm")
    original = articulation.joints[0]
    branches = tuple(
        LinkDescriptor(f"link.arm.other{i}", "robots.arm", f"other{i}", f"frame.other{i}", "link.arm.base")
        for i in range(2)
    )
    joints = tuple(
        replace(original, joint_id=f"joint.other{i}", authored_name=f"other{i}", child_link_id=branches[i].link_id)
        for i in range(2)
    )
    # Deliberately non-lexical provider joint order, with distinct state values.
    articulation = replace(articulation, joints=(joints[1], original, joints[0]))
    entity = replace(
        entity,
        link_ids=(*entity.link_ids, *(item.link_id for item in branches)),
        frame_ids=(*entity.frame_ids, *(item.frame_id for item in branches)),
    )
    catalog = replace(
        catalog,
        entities=tuple(entity if item.entity_id == entity.entity_id else item for item in catalog.entities),
        links=tuple(sorted((*catalog.links, *branches), key=lambda item: item.link_id)),
        articulations=tuple(
            articulation if item.entity_id == entity.entity_id else item for item in catalog.articulations
        ),
    )
    reference = state.link_states[0]
    state = replace(
        state,
        link_states=tuple(
            sorted(
                (*state.link_states, *(LinkState(item.link_id, reference.pose, reference.twist) for item in branches)),
                key=lambda item: item.link_id,
            )
        ),
        articulation_states=tuple(
            replace(
                item,
                joint_ids=articulation.joint_ids,
                positions=(21.0, 11.0, 1.0),
                velocities=(22.0, 12.0, 2.0),
                position_units=("rad",) * 3,
                velocity_units=("rad/s",) * 3,
            )
            if item.entity_id == entity.entity_id
            else item
            for item in state.articulation_states
        ),
    )
    validate_scene_state_against(catalog, state)
    return catalog, state


def test_whole_values_are_reused_and_partial_joints_keep_provider_order(provider):
    _, _, root = provider
    catalog, state = _branched_scene(root.capture_composite())
    full_catalog, full_state = mapping._filter_scene(catalog, state, SceneQuery(entity_ids=("robots.arm",)))
    assert full_catalog.entities[0] is next(item for item in catalog.entities if item.entity_id == "robots.arm")
    assert full_catalog.articulations[0] is next(
        item for item in catalog.articulations if item.entity_id == "robots.arm"
    )
    assert full_state.articulation_states[0] is next(
        item for item in state.articulation_states if item.entity_id == "robots.arm"
    )
    partial_catalog, partial_state = mapping._filter_scene(
        catalog, state, SceneQuery(link_ids=("link.arm.hand", "link.arm.other0"))
    )
    assert partial_catalog.entities[0] is not full_catalog.entities[0]
    assert partial_catalog.articulations[0].joint_ids == ("joint.arm", "joint.other0")
    assert partial_state.articulation_states[0].positions == (11.0, 1.0)
    assert partial_state.articulation_states[0].velocities == (12.0, 2.0)
    assert partial_state.attachments == ()


def test_partial_closed_loop_read_retains_complete_tree_and_captured_coordinates():
    plan = _planning_plan()
    root = mapping.create_planning_read_provider(plan, _LiveRawRoot(_closure_raw(plan)))
    try:
        full = root.capture_composite()
        catalog, state = mapping._filter_scene(
            full.scene_catalog, full.scene_state, SceneQuery(link_ids=("link.arm.base",))
        )
        assert catalog.point_closures == full.scene_catalog.point_closures
        assert catalog.entities[0] is next(
            item for item in full.scene_catalog.entities if item.entity_id == "robots.arm"
        )
        assert catalog.entities[0].link_ids == ("link.arm.base", "link.arm.hand")
        assert state.articulation_states[0] is next(
            item for item in full.scene_state.articulation_states if item.entity_id == "robots.arm"
        )
    finally:
        root.close()


def test_native_patch_catalog_stays_lazy_and_aabb_reads_the_patch(provider):
    from fastsim.integrations.unirobosim._planning_raw import (
        _RawPlanningChangedUpdate,
        _RawPlanningStatePatch,
        _RawPlanningUpdateEnvelope,
    )

    _, raw, root = provider
    initial = raw._publication
    transform = next(item for item in initial.state.geometry_transforms if item.geometry_id == "geometry.arm.hand")
    update = _RawPlanningChangedUpdate(
        _RawPlanningUpdateEnvelope(
            initial.run_id,
            initial.plan_digest,
            initial.provider_id,
            initial.world_id,
            initial.environment_index,
            initial.generation,
            0,
            0.0,
            1,
            2,
            1,
            2,
            initial.catalog_revision,
            initial.catalog_revision,
            initial.catalog_content_sha256,
            initial.catalog_content_sha256,
            initial.geometry_revision,
            initial.geometry_revision,
            1,
            2,
            initial.attachment_revision,
            initial.attachment_revision,
        ),
        "state_patch",
        state_patch=_RawPlanningStatePatch(
            geometry_transforms=(
                replace(transform, world_pose=replace(transform.world_pose, position_m=(10.0, 0.0, 0.0))),
            )
        ),
        native_change_only=True,
    )
    unchanged = _RawPlanningChangedUpdate(
        replace(update.envelope, base_sequence=2, previous_world_revision=2, previous_transform_revision=2),
        "unchanged",
        native_change_only=True,
    )
    root._capture_update = lambda sequence, **_: update if sequence == 1 else unchanged
    catalog = root.geometry_catalog(GeometryQuery(entity_ids=("robots.arm",)))
    assert catalog.entries
    assert root._current.sequence == 2 and root._current.sim_tick == 0
    assert root._current._geometry_transforms_cache is None
    aabb = AxisAlignedBoundingBox("frame.world", (-1.0, -1.0, -1.0), (1.0, 1.0, 1.0))
    assert root.geometry_catalog(GeometryQuery(entity_ids=("robots.arm",), aabb=aabb)).entries == ()
    assert raw.capture_calls == 0


def test_geometry_filter_only_scope_keeps_one_capture_and_explicit_id_errors(provider):
    _, raw, root = provider
    grant = _SceneGeometryGrant(root, SimpleNamespace(require_active=lambda _: None), ("robots.arm",))
    result = grant.transforms(GeometryQuery(purposes=(GeometryPurpose.COLLISION,)))
    assert raw.capture_calls == 1
    assert tuple(item.geometry_id for item in result.transforms) == ("geometry.arm.hand",)
    for entity, code in (("missing.entity", "ENTITY_NOT_FOUND"), ("objects.box", "ENTITY_OUT_OF_SCOPE")):
        with pytest.raises(SceneGeometryError) as caught:
            grant.transforms(GeometryQuery(entity_ids=(entity,)))
        assert caught.value.code == code
    assert raw.capture_calls == 3
