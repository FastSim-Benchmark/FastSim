from __future__ import annotations

import asyncio
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest
from tests.unit.application import test_application_planning_provider_live as live
from tests.unit.application.test_planning_capture_scaling import _control_targets, _LargeComposite

from fastsim.api import PointClosureDescriptor
from fastsim.api.scene import SceneQuery
from fastsim.api.services import ControlAxisDescriptor
from fastsim.application._planning_capture import ScopedPlanningCaptureGrant, _planning_world_equivalent
from fastsim.application._planning_closures import closure_submission_validator
from fastsim.application._planning_provider import _scene_delta, create_planning_read_provider
from fastsim.control import ControlFrame, ControlProvenance, ControlValidationError
from fastsim.control._planning_submission import consume_planning_submission
from fastsim.plugins.spi import PluginBinding


def _closure(**changes):
    value = dict(closure_id="closure.arm", entity_id="robots.arm", authored_name="closure",
                 link_a_id="link.arm.base", link_b_id="link.arm.hand", anchor_a_m=(0., 0., 0.),
                 anchor_b_m=(0., 0., 0.), constraint_sha256="a" * 64, coupled_joint_ids=("joint.arm",))
    return PointClosureDescriptor(**(value | changes))


def _raw(plan, *, closures=True):
    import unirobosim.api as api
    raw = live._multi_entity_publication(plan_digest=plan.digest)
    if not closures:
        return raw
    closure = api.PlanningPointClosureDescriptor(**asdict(_closure()))
    catalog = replace(raw.catalog, point_closures=(closure,), content_sha256="",
                      schema_version=api.PLANNING_POINT_CLOSURES_SCHEMA_VERSION)
    return replace(raw, catalog=catalog, catalog_content_sha256=catalog.content_sha256,
                   state=replace(raw.state, catalog_content_sha256=catalog.content_sha256))


@pytest.fixture
def world():
    plan = live._planning_plan()
    provider = create_planning_read_provider(plan, live._LiveRawRoot(_raw(plan)))
    try:
        mapped = provider.capture_composite()
        public = _LargeComposite(**{name: getattr(mapped, name) for name in _LargeComposite.__dataclass_fields__})
        yield plan, provider, public
    finally:
        provider.close()


def _target():
    target = _control_targets(1)[0]
    space = replace(target.command_spaces[0], axes=(ControlAxisDescriptor("arm_joint", ("rad",)),))
    return replace(target, entity_id="robots.arm", binding_role="robot", resource_group="arm",
                   command_spaces=(space,))


def _chunk(value=0.):
    baseline = live._broker_chunk()
    track = replace(baseline.tracks[0], resource=("robots.arm", "arm"), controller="joint.passthrough@1",
                    command_space="joint.position@1", frames=(ControlFrame(0., ("arm_joint",), (value,), ("rad",)),))
    return replace(baseline, tracks=(track,))


def test_mapping_preserves_separate_closure_facts_hash_and_joint_tree(world):
    plan, _, mapped = world
    raw = _raw(plan)
    assert mapped.scene_catalog.point_closures == (_closure(),)
    assert mapped.scene_catalog.point_closures[0].content_sha256 == raw.catalog.point_closures[0].content_sha256
    articulation = next(a for a in mapped.scene_catalog.articulations if a.entity_id == "robots.arm")
    assert articulation.joint_ids == ("joint.arm",)
    assert asdict(mapped.scene_catalog)["point_closures"][0]["constraint_sha256"] == "a" * 64


def test_no_closure_catalog_remains_supported():
    plan = live._planning_plan()
    provider = create_planning_read_provider(plan, live._LiveRawRoot(_raw(plan, closures=False)))
    try:
        assert provider.capture_composite().scene_catalog.point_closures == ()
    finally:
        provider.close()


@pytest.mark.parametrize("query", [SceneQuery(entity_ids=("robots.arm",)), SceneQuery(link_ids=("link.arm.hand",)),
                                    SceneQuery(link_ids=("link.arm.base",))])
def test_partial_scene_query_retains_complete_closure_owned_tree(world, query):
    _, provider, _ = world
    catalog = provider.scene_catalog(query)
    assert catalog.point_closures == (_closure(),)
    assert tuple(link.link_id for link in catalog.links) == ("link.arm.base", "link.arm.hand")


def test_scene_query_other_entity_excludes_unrelated_constraint(world):
    assert world[1].scene_catalog(SceneQuery(entity_ids=("objects.box",))).point_closures == ()


@pytest.mark.parametrize("field,value", [("link_b_id", "link.fridge.door"), ("coupled_joint_ids", ()),
                                        ("coupled_joint_ids", ("joint.fridge.hinge",))])
def test_public_catalog_rejects_unowned_or_wrong_coupling(world, field, value):
    with pytest.raises(ValueError):
        replace(world[2].scene_catalog, point_closures=(_closure(**{field: value}),))


@pytest.mark.parametrize("changes", [{"anchor_a_m": (0.1, 0., 0.)}, {"constraint_sha256": "b" * 64},
                                     {"authored_name": "changed"}])
def test_closure_facts_rehash_and_capture_revalidation_rejects_change(world, changes):
    original = world[2]
    altered = _closure(**changes)
    assert altered.content_sha256 != _closure().content_sha256
    modified = replace(original, scene_catalog=replace(original.scene_catalog, point_closures=(altered,)))
    assert not _planning_world_equivalent(original, modified, profile="static")


def test_content_digest_cannot_be_forged():
    with pytest.raises(ValueError, match="digest"):
        _closure(content_sha256="f" * 64)


def test_closure_change_requires_scene_subscription_resync(world):
    original = world[2]
    modified = replace(original, scene_catalog=replace(original.scene_catalog, point_closures=()),
                       scene_state=replace(original.scene_state, sequence=original.scene_state.sequence + 1))
    assert _scene_delta(original, modified, None).kind.value == "resync"


def test_capture_coupled_joint_position_drift_is_not_ignored(world):
    original = world[2]
    state = replace(original.scene_state, articulation_states=tuple(
        replace(item, positions=(0.01,)) if item.entity_id == "robots.arm" else item
        for item in original.scene_state.articulation_states))
    assert not _planning_world_equivalent(original, replace(original, scene_state=state), profile="static")


def test_submission_accepts_exact_captured_position(world):
    public = world[2]
    closure_submission_validator(public.scene_catalog, public.scene_state, (_target(),))(_chunk())


@pytest.mark.parametrize("value", [1e-12, 0.001, 0.1])
def test_submission_does_not_use_physics_tolerance_to_allow_closure_motion(world, value):
    public = world[2]
    validate = closure_submission_validator(public.scene_catalog, public.scene_state, (_target(),))
    with pytest.raises(ControlValidationError, match="PLANNING_CLOSURE_MOTION_UNSUPPORTED"):
        validate(_chunk(value))


@pytest.mark.parametrize("space,controller", [("joint.velocity@1", "joint.passthrough@1"),
                                               ("gripper.position@1", "gripper.passthrough@1"),
                                               ("joint.position@1", "custom.controller@1")])
def test_sealed_submission_rejects_nonposition_or_opaque_closure_commands(world, space, controller):
    public = world[2]
    chunk = _chunk()
    chunk = replace(chunk, tracks=(replace(chunk.tracks[0], command_space=space, controller=controller),))
    with pytest.raises(ControlValidationError, match="PLANNING_CLOSURE_UNSUPPORTED"):
        closure_submission_validator(public.scene_catalog, public.scene_state, (_target(),))(chunk)


def test_omitted_passive_coordinates_need_no_invented_actuator(world):
    public = world[2]
    # A track on another entity need not invent a passive closure-joint resource.
    chunk = _chunk(0.1)
    chunk = replace(chunk, tracks=(replace(chunk.tracks[0], resource=("articulations.fridge", "door")),))
    closure_submission_validator(public.scene_catalog, public.scene_state, (_target(),))(chunk)


@pytest.mark.parametrize("value,accepted", [(0., True), (0.1, False)])
def test_real_grant_sealed_submission_runs_closure_guard(world, value, accepted):
    plan, _, public = world
    provider = SimpleNamespace(generation=1, capture_composite=lambda: public)
    grant = ScopedPlanningCaptureGrant(provider, SimpleNamespace(require_active=lambda _: None),
        PluginBinding.from_plan(plan, "reader"), (_target(),), owns_session=lambda _: True)

    async def scenario():
        lease = await grant.capture(session_id="owned-session", timeout=1.)
        revalidation = None
        try:
            revalidation = await lease.revalidate(timeout=1.)
            result = revalidation.result
            chunk = replace(_chunk(value), run_id=lease.view.run_id, session_id="owned-session",
                            generation=lease.view.generation, dependency=result.dependency,
                            observation=result.validated_observation_ref,
                            provenance=ControlProvenance("tests", "v1", "closure-check",
                                      {"fastsim.planning_dependency": result.provenance_details}))
            if accepted:
                consume_planning_submission(revalidation.submission, chunk, plan_digest=plan.digest)
            else:
                with pytest.raises(ControlValidationError, match="PLANNING_CLOSURE_MOTION_UNSUPPORTED"):
                    consume_planning_submission(revalidation.submission, chunk, plan_digest=plan.digest)
        finally:
            if revalidation:
                await revalidation.close()
            await lease.close()
            await grant._revoke(0.)
    asyncio.run(scenario())


def test_other_tree_joint_of_same_entity_can_move(world):
    from fastsim.api.scene import LinkDescriptor
    public = world[2]
    articulation = next(a for a in public.scene_catalog.articulations if a.entity_id == "robots.arm")
    joint = replace(articulation.joints[0], joint_id="joint.other", authored_name="other_joint",
                    child_link_id="link.arm.other")
    catalog = replace(public.scene_catalog,
        entities=tuple(replace(e, link_ids=(*e.link_ids, "link.arm.other"),
                               frame_ids=(*e.frame_ids, "frame.other")) if e.entity_id == "robots.arm" else e
                       for e in public.scene_catalog.entities),
        links=tuple(sorted((*public.scene_catalog.links,
                            LinkDescriptor("link.arm.other", "robots.arm", "other", "frame.other", "link.arm.base")),
                           key=lambda link: link.link_id)),
        articulations=tuple(replace(a, joints=(*a.joints, joint)) if a.entity_id == "robots.arm" else a
                            for a in public.scene_catalog.articulations))
    target = _target()
    target = replace(target, command_spaces=(replace(target.command_spaces[0],
                               axes=(ControlAxisDescriptor("other_joint", ("rad",)),)),))
    chunk = _chunk(0.5)
    chunk = replace(chunk, tracks=(replace(chunk.tracks[0], frames=(
        replace(chunk.tracks[0].frames[0], axes=("other_joint",)),)),))
    closure_submission_validator(catalog, public.scene_state, (target,))(chunk)


@pytest.mark.parametrize("value,accepted", [(0., True), (0.0005, False)])
def test_revalidation_settling_does_not_rebase_captured_closure_commands(world, value, accepted):
    plan, _, public = world
    current = [public]
    provider = SimpleNamespace(generation=1, capture_composite=lambda: current[0])
    grant = ScopedPlanningCaptureGrant(provider, SimpleNamespace(require_active=lambda _: None),
        PluginBinding.from_plan(plan, "reader"), (_target(),), owns_session=lambda _: True)

    async def scenario():
        lease = await grant.capture(session_id="owned-session", timeout=1.)
        validated = None
        try:
            current[0] = replace(public, scene_state=replace(public.scene_state, articulation_states=tuple(
                replace(a, positions=(0.0005,)) if a.entity_id == "robots.arm" else a
                for a in public.scene_state.articulation_states)))
            validated = await lease.revalidate(timeout=1.)
            result = validated.result
            chunk = replace(_chunk(value), run_id=lease.view.run_id, session_id="owned-session",
                            generation=lease.view.generation, dependency=result.dependency,
                            observation=result.validated_observation_ref,
                            provenance=ControlProvenance("tests", "v1", "closure-check",
                                      {"fastsim.planning_dependency": result.provenance_details}))
            if accepted:
                consume_planning_submission(validated.submission, chunk, plan_digest=plan.digest)
            else:
                with pytest.raises(ControlValidationError, match="PLANNING_CLOSURE_MOTION_UNSUPPORTED"):
                    consume_planning_submission(validated.submission, chunk, plan_digest=plan.digest)
        finally:
            if validated:
                await validated.close()
            await lease.close()
            await grant._revoke(0.)
    asyncio.run(scenario())
