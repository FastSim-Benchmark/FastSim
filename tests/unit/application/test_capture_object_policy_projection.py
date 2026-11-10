"""Explicit object policies travel with their immutable capture authority."""
import asyncio
from dataclasses import FrozenInstanceError, replace
from types import SimpleNamespace

import pytest
from tests.unit.application.test_planning_capture_scaling import _control_targets
from tests.unit.application.test_planning_capture_tolerances import captured_world as captured_world

from fastsim.application._planning_capture import ScopedPlanningCaptureGrant
from fastsim.application._planning_capture_tolerances import ObjectCaptureTolerance, RobotCaptureTolerance
from fastsim.plugins.spi import PluginBinding


def _view(captured_world, profiles=()):
    plan, world = captured_world
    provider = SimpleNamespace(generation=1, capture_composite=lambda: world)
    target = replace(_control_targets(1)[0], entity_id="robots.arm", binding_role="robot", resource_group="arm")
    grant = ScopedPlanningCaptureGrant(provider, SimpleNamespace(require_active=lambda _: None),
        PluginBinding.from_plan(plan, "reader"), (target,), owns_session=lambda _: True,
        tolerance_profiles=profiles)

    async def capture():
        lease = await grant.capture(session_id="owned-session", timeout=1.0)
        try:
            fresh = await lease.revalidate(timeout=1.0)
            try:
                assert fresh.view.object_angular_tolerances == lease.view.object_angular_tolerances
            finally:
                await fresh.close()
            return lease.view
        finally:
            await lease.close()
            await grant._revoke(0.0)
    return asyncio.run(capture())


def test_explicit_object_projection_does_not_expose_robot_policy(captured_world):
    view = _view(captured_world, (RobotCaptureTolerance("robots.arm", .02, .001),
                                ObjectCaptureTolerance("objects.box", .008726646259971648)))
    assert view.object_angular_tolerances == (("objects.box", .008726646259971648),)
    with pytest.raises(FrozenInstanceError):
        view.object_angular_tolerances = ()
    with pytest.raises(TypeError):
        view.object_angular_tolerances[0][1] = .1


def test_default_projection_is_empty(captured_world):
    assert _view(captured_world).object_angular_tolerances == ()


def test_explicit_zero_is_retained(captured_world):
    view = _view(captured_world, (ObjectCaptureTolerance("objects.box", 0.),))
    assert view.object_angular_tolerances == (("objects.box", 0.),)


@pytest.mark.parametrize("policies", [
    [], {"objects.box": .01}, (["objects.box", .01],),
    (("objects.box",),), (("objects.box", .01, .02),),
    (("objects.box", True),), (("objects.box", 1),),
    (("objects.box", float("nan")),), (("objects.box", float("inf")),),
    (("objects.box", -.01),), (("robots.arm", .01),), (("objects.absent", .01),),
    (("objects.box", .01), ("objects.box", .02)),
])
def test_projection_rejects_malformed_or_foreign_policies(captured_world, policies):
    view = _view(captured_world)
    with pytest.raises((ValueError, TypeError)):
        replace(view, object_angular_tolerances=policies)
