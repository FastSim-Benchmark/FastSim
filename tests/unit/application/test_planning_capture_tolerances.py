from __future__ import annotations

import asyncio
import math
from dataclasses import replace
from types import SimpleNamespace

import pytest
from tests.unit.application import test_application_planning_provider_live as live
from tests.unit.application.test_planning_capture_scaling import _control_targets, _LargeComposite

from fastsim.api.planning import PlanningCaptureError
from fastsim.api.scene import LinkDescriptor, Pose
from fastsim.application._planning_capture import ScopedPlanningCaptureGrant, _planning_world_equivalent
from fastsim.application._planning_capture_tolerances import (
    RobotCaptureTolerance,
    planning_capture_tolerances_from_plan,
    resolve_capture_tolerances,
)
from fastsim.application._planning_provider import create_planning_read_provider
from fastsim.plan import content_digest, freeze, thaw
from fastsim.plugins.spi import PluginBinding

_ANGLE = 0.005236
_PROFILES = (RobotCaptureTolerance("robots.arm", _ANGLE, 0.001),)


@pytest.fixture
def captured_world():
    plan = live._planning_plan()
    provider = create_planning_read_provider(
        plan, live._LiveRawRoot(live._multi_entity_publication(plan_digest=plan.digest))
    )
    try:
        mapped = provider.capture_composite()
        # Synthetic publications must not retain the provider's private token:
        # that token certifies immutable physical identity and skips comparison.
        yield plan, _LargeComposite(**{name: getattr(mapped, name) for name in _LargeComposite.__dataclass_fields__})
    finally:
        provider.close()


def _resolve(world, profiles=_PROFILES):
    return resolve_capture_tolerances(profiles, world.scene_catalog, world.frame_catalog, world.geometry_catalog)


def _rotate(pose, angle, x=0.0):
    assert pose.quat_xyzw == (0.0, 0.0, 0.0, 1.0)
    return Pose(
        pose.frame_id,
        (pose.xyz_m[0] + x, *pose.xyz_m[1:]),
        (0.0, 0.0, math.sin(angle / 2), math.cos(angle / 2)),
    )


def _move(world, angle, *, x=0.0, entity="robots.arm", link="link.arm.hand"):
    relevant_frames = {item.frame_id for item in world.frame_catalog.frames if item.owner_link_id == link}
    relevant_geometry = {item.geometry_id for item in world.geometry_catalog.entries if item.link_id == link}
    return replace(
        world,
        scene_state=replace(
            world.scene_state,
            articulation_states=tuple(
                replace(item, positions=tuple(value + angle for value in item.positions))
                if item.entity_id == entity
                else item
                for item in world.scene_state.articulation_states
            ),
            link_states=tuple(
                replace(item, pose=_rotate(item.pose, angle, x)) if item.link_id == link else item
                for item in world.scene_state.link_states
            ),
        ),
        frame_transforms=tuple(
            replace(item, target_T_source=_rotate(item.target_T_source, angle, x))
            if item.source_frame in relevant_frames
            else item
            for item in world.frame_transforms
        ),
        geometry_transforms=replace(
            world.geometry_transforms,
            transforms=tuple(
                replace(item, world_pose=_rotate(item.world_pose, angle, x))
                if item.geometry_id in relevant_geometry
                else item
                for item in world.geometry_transforms.transforms
            ),
        ),
    )


@pytest.mark.parametrize("degrees", [0.146, 0.181])
def test_measured_angles_require_profile_and_accept_descendant_poses(captured_world, degrees):
    _, world = captured_world
    changed = _move(world, math.radians(degrees))
    assert not _planning_world_equivalent(world, changed, profile="collision-aware")
    assert _planning_world_equivalent(world, changed, profile="collision-aware", tolerances=_resolve(world))


@pytest.mark.parametrize("angle,x", [(_ANGLE + 0.000001, 0.0), (0.002, 0.001001)])
def test_joint_angle_and_all_translations_remain_bounded(captured_world, angle, x):
    _, world = captured_world
    assert not _planning_world_equivalent(
        world, _move(world, angle, x=x), profile="collision-aware", tolerances=_resolve(world)
    )


@pytest.mark.parametrize("kind", ["link", "frame", "geometry", "root"])
def test_pose_checks_are_not_bypassed_when_joint_positions_are_unchanged(captured_world, kind):
    _, world = captured_world
    changed = _move(world, _ANGLE + 0.00001)
    fields = {}
    if kind == "link":
        fields["scene_state"] = replace(world.scene_state, link_states=changed.scene_state.link_states)
    elif kind == "frame":
        fields["frame_transforms"] = changed.frame_transforms
    elif kind == "geometry":
        fields["geometry_transforms"] = changed.geometry_transforms
    else:
        fields["scene_state"] = replace(
            world.scene_state,
            entity_states=tuple(
                replace(item, pose=_rotate(item.pose, 0.002)) if item.entity_id == "robots.arm" else item
                for item in world.scene_state.entity_states
            ),
        )
    assert not _planning_world_equivalent(
        world, replace(world, **fields), profile="collision-aware", tolerances=_resolve(world)
    )


def test_other_robot_and_unknown_frame_ownership_keep_default(captured_world):
    _, world = captured_world
    catalog = replace(
        world.scene_catalog,
        entities=tuple(
            replace(item, kind="robot") if item.entity_id == "articulations.fridge" else item
            for item in world.scene_catalog.entities
        ),
    )
    world = replace(world, scene_catalog=catalog)
    tolerances = _resolve(world)
    changed = _move(world, 0.002, entity="articulations.fridge", link="link.fridge.door")
    assert not _planning_world_equivalent(world, changed, profile="collision-aware", tolerances=tolerances)
    assert tolerances.frame_angle("frame.unknown", "frame.arm.hand") == 0.001
    assert tolerances.frame_angle("frame.fridge.door", "frame.arm.hand") == 0.001


def test_joint_override_has_priority_and_descendants_inherit_its_bound(captured_world):
    _, world = captured_world
    profiles = (RobotCaptureTolerance("robots.arm", _ANGLE, 0.001, (("arm_joint", "rad", 0.0015),)),)
    tolerances = _resolve(world, profiles)
    assert tolerances.link_angles["link.arm.hand"] == 0.0015
    assert _planning_world_equivalent(world, _move(world, 0.0014), profile="collision-aware", tolerances=tolerances)
    assert not _planning_world_equivalent(world, _move(world, 0.0016), profile="collision-aware", tolerances=tolerances)


@pytest.mark.parametrize(
    "overrides,match",
    [((("missing", "rad", 0.01),), "unknown joint"), ((("arm_joint", "m", 0.01),), "wrong position unit")],
)
def test_catalog_binding_rejects_unknown_joint_and_wrong_unit(captured_world, overrides, match):
    _, world = captured_world
    with pytest.raises(ValueError, match=match):
        _resolve(world, (RobotCaptureTolerance("robots.arm", _ANGLE, 0.001, overrides),))


def test_prismatic_joint_stays_linear_and_cannot_relax_angular_descendants(captured_world):
    _, world = captured_world
    catalog = replace(
        world.scene_catalog,
        articulations=tuple(
            replace(
                item, joints=tuple(replace(joint, position_unit="m", joint_type="prismatic") for joint in item.joints)
            )
            if item.entity_id == "robots.arm"
            else item
            for item in world.scene_catalog.articulations
        ),
    )
    scene = replace(
        world.scene_state,
        articulation_states=tuple(
            replace(item, position_units=("m",), velocity_units=("m/s",)) if item.entity_id == "robots.arm" else item
            for item in world.scene_state.articulation_states
        ),
    )
    world = replace(world, scene_catalog=catalog, scene_state=scene)
    tolerances = _resolve(world)
    assert tolerances.joint_values[("robots.arm", "joint.arm", "m")] == 0.001
    assert "link.arm.hand" not in tolerances.link_angles
    assert not _planning_world_equivalent(world, _move(world, 0.0011), profile="static", tolerances=tolerances)


def test_zero_is_exact_and_drift_is_compared_to_original_capture(captured_world):
    _, world = captured_world
    exact = _resolve(world, (RobotCaptureTolerance("robots.arm", 0.0, 0.0),))
    assert not _planning_world_equivalent(world, _move(world, 1e-9), profile="collision-aware", tolerances=exact)
    tolerances = _resolve(world)
    assert _planning_world_equivalent(world, _move(world, 0.003), profile="collision-aware", tolerances=tolerances)
    assert not _planning_world_equivalent(world, _move(world, 0.006), profile="collision-aware", tolerances=tolerances)


def test_catalog_and_attachment_changes_are_still_exact(captured_world):
    _, world = captured_world
    tolerances = _resolve(world)
    changed = replace(world, scene_catalog=replace(world.scene_catalog, catalog_revision=2))
    assert not _planning_world_equivalent(world, changed, profile="static", tolerances=tolerances)
    assert world.scene_state.attachments
    changed = replace(world, scene_state=replace(world.scene_state, attachments=()))
    assert not _planning_world_equivalent(world, changed, profile="collision-aware", tolerances=tolerances)


def _plan_with_profile(plan):
    entities = thaw(plan.entities)
    entities["robots.arm"]["params"] = {
        "planning_capture_tolerances": {"angular_rad": _ANGLE, "linear_m": 0.001, "joints": {}}
    }
    provisional = replace(plan, entities=freeze(entities))
    return replace(provisional, digest=content_digest(provisional.to_dict(include_digest=False, portable=True)))


def test_plan_policy_is_immutable_and_absent_policy_is_empty(captured_world):
    plan, _ = captured_world
    assert planning_capture_tolerances_from_plan(plan) == ()
    assert planning_capture_tolerances_from_plan(_plan_with_profile(plan)) == _PROFILES


def test_disabled_configured_robot_does_not_require_catalog_presence(captured_world):
    plan, world = captured_world
    configured = _plan_with_profile(plan)
    entities = thaw(configured.entities)
    entities["robots.disabled"] = {**entities["robots.arm"], "enabled": False}
    configured = replace(configured, entities=freeze(entities))
    profiles = planning_capture_tolerances_from_plan(configured)
    assert profiles == _PROFILES
    assert _resolve(world, profiles).link_angles["link.arm.hand"] == _ANGLE


@pytest.mark.parametrize("profile", [{"angular_rad": 1}, {"angular_rad": 1, "linear_m": 0.001, "joints": {}}])
def test_service_extractor_rejects_noncanonical_locked_profiles(captured_world, profile):
    plan, _ = captured_world
    entities = thaw(plan.entities)
    entities["robots.arm"]["params"] = {"planning_capture_tolerances": profile}
    with pytest.raises(ValueError, match="compiled planning_capture_tolerances"):
        planning_capture_tolerances_from_plan(replace(plan, entities=freeze(entities)))


def test_descendant_bound_never_sums_joints_and_each_joint_keeps_own_limit(captured_world):
    _, world = captured_world
    first = next(item for item in world.scene_catalog.articulations if item.entity_id == "robots.arm")
    second_joint = replace(
        first.joints[0],
        joint_id="joint.arm.tip",
        authored_name="tip_joint",
        parent_link_id="link.arm.hand",
        child_link_id="link.arm.tip",
    )
    catalog = replace(
        world.scene_catalog,
        entities=tuple(
            replace(item, link_ids=(*item.link_ids, "link.arm.tip"), frame_ids=(*item.frame_ids, "frame.arm.tip"))
            if item.entity_id == "robots.arm" else item
            for item in world.scene_catalog.entities
        ),
        links=tuple(
            sorted(
                (
                    *world.scene_catalog.links,
                    LinkDescriptor("link.arm.tip", "robots.arm", "tip", "frame.arm.tip", "link.arm.hand"),
                ),
                key=lambda item: item.link_id,
            )
        ),
        articulations=tuple(
            replace(item, joints=(*item.joints, second_joint)) if item.entity_id == "robots.arm" else item
            for item in world.scene_catalog.articulations
        ),
    )
    state = replace(
        world.scene_state,
        articulation_states=tuple(
            replace(
                item,
                joint_ids=(*item.joint_ids, second_joint.joint_id),
                positions=(*item.positions, 0.0),
                velocities=(*item.velocities, 0.0),
                position_units=(*item.position_units, "rad"),
                velocity_units=(*item.velocity_units, "rad/s"),
            )
            if item.entity_id == "robots.arm"
            else item
            for item in world.scene_state.articulation_states
        ),
    )
    world = replace(world, scene_catalog=catalog, scene_state=state)
    profiles = (RobotCaptureTolerance("robots.arm", _ANGLE, 0.001, (("tip_joint", "rad", 0.003),)),)
    tolerances = _resolve(world, profiles)
    assert tolerances.link_angles["link.arm.tip"] == _ANGLE
    changed = replace(
        world,
        scene_state=replace(
            state,
            articulation_states=tuple(
                replace(item, positions=(item.positions[0], 0.0031)) if item.entity_id == "robots.arm" else item
                for item in state.articulation_states
            ),
        ),
    )
    assert not _planning_world_equivalent(world, changed, profile="static", tolerances=tolerances)


def test_public_grant_accepts_measured_drift_then_reports_capture_stale_and_caches_topology(
    captured_world, monkeypatch
):
    import fastsim.application._planning_capture as capture_module

    plan, world = captured_world
    current = [world]
    provider = SimpleNamespace(generation=1, capture_composite=lambda: current[0])
    binding = PluginBinding.from_plan(plan, "reader")
    target = replace(_control_targets(1)[0], entity_id="robots.arm", binding_role="robot", resource_group="arm")
    calls = []
    original = capture_module.resolve_capture_tolerances

    def counted(*args):
        calls.append(1)
        return original(*args)

    monkeypatch.setattr(capture_module, "resolve_capture_tolerances", counted)
    grant = ScopedPlanningCaptureGrant(
        provider,
        SimpleNamespace(require_active=lambda _: None),
        binding,
        (target,),
        owns_session=lambda _: True,
        tolerance_profiles=_PROFILES,
    )

    async def scenario():
        lease = await grant.capture(session_id="owned-session", timeout=1.0)
        try:
            current[0] = _move(world, math.radians(0.181))
            accepted = await lease.revalidate(timeout=1.0)
            await accepted.close()
            assert lease.view.scene_state is world.scene_state
            current[0] = _move(world, 0.006)
            with pytest.raises(PlanningCaptureError) as error:
                await lease.revalidate(timeout=1.0)
            assert error.value.code == "CAPTURE_STALE"
            assert len(calls) == 1
        finally:
            await lease.close()
            await grant._revoke(0.0)
            assert grant._tolerance_catalogs == ()
            assert grant._resolved_tolerances is None

    asyncio.run(scenario())


def test_service_broker_supplies_compiled_robot_profile(monkeypatch):
    original = live._planning_plan
    monkeypatch.setattr(live, "_planning_plan", lambda **kwargs: _plan_with_profile(original(**kwargs)))

    async def scenario():
        vertical = live._easy_vertical()
        capture = None
        try:
            capture = await vertical["client"].capture("robot", "arm", geometry=True, timeout=1.0)
            grant = capture._lease._grant
            assert grant._tolerance_profiles == _PROFILES
            assert grant._resolved_tolerances.link_angles["link.arm.hand"] == _ANGLE
        finally:
            if capture is not None:
                await capture.close()
            await live._close_easy_vertical(vertical)

    asyncio.run(scenario())
