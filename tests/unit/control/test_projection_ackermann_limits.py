from __future__ import annotations

import math

import pytest
from tests.unit.control.test_projection import binding, trajectory

from fastsim.control import BaseKinematicModel, ControlValidationError, ProjectionOptions, VirtualJointProjection


def _arc(delta, steering, *, heading=0.0, direction=1.0, wheelbase=0.5):
    end_heading = heading + delta
    # Build geometry from the actual representable authored heading pair.
    turn = end_heading - heading
    radius = direction * wheelbase / math.tan(steering)
    forward = radius * math.sin(turn)
    lateral = radius * (2.0 * math.sin(turn / 2.0) ** 2)
    x = forward * math.cos(heading) - lateral * math.sin(heading)
    y = forward * math.sin(heading) + lateral * math.cos(heading)
    return trajectory(((0.0, 0.0, 0.0, heading, 0.0, 0.0), (0.1, x, y, end_heading, 0.0, 0.0)))


def _projection(*, tolerance=1e-5, wheelbase=0.5):
    return VirtualJointProjection(
        binding(),
        ProjectionOptions(
            BaseKinematicModel.ACKERMANN,
            feasibility_tolerance_m=tolerance,
            wheelbase_m=wheelbase,
            max_steering_angle_rad=0.6,
        ),
    )


@pytest.mark.parametrize("tolerance", [1e-5, 0.1])
def test_spatial_tolerance_does_not_increase_maximum_steering(tolerance) -> None:
    curvature = math.tan(0.6) / 0.5 + tolerance / 2.0
    path = _arc(0.4, math.atan(curvature * 0.5))
    with pytest.raises(ControlValidationError, match="steering"):
        _projection(tolerance=tolerance).project(path)


@pytest.mark.parametrize("delta", [-1e-6, 1e-6])
@pytest.mark.parametrize("heading", [-1.2, 1.2])
def test_short_feasible_arc_is_not_misclassified_as_rotation_in_place(delta, heading) -> None:
    path = _arc(delta, 0.3, heading=heading)
    result = _projection().project(path)
    assert result.base_track.frames[-1].values[:2] == path.points[-1].positions[:2]


@pytest.mark.parametrize("delta", [0.0, -1e-12, 1e-12, -0.1, 0.1, -math.pi, math.pi])
def test_only_true_zero_motion_is_stationary_not_ackermann_rotation_in_place(delta) -> None:
    path = trajectory(((0.0, 0.0, 0.0, 0.0, 0.0, 0.0), (0.1, 0.0, 0.0, delta, 0.0, 0.0)))
    if delta == 0.0:
        _projection().project(path)
    else:
        with pytest.raises(ControlValidationError, match="rotate in place"):
            _projection().project(path)


@pytest.mark.parametrize("delta", [-1e-12, 1e-6, 0.4, math.pi])
@pytest.mark.parametrize("direction", [-1.0, 1.0])
@pytest.mark.parametrize("heading", [0.0, 1.2])
@pytest.mark.parametrize("offset", [-1e-10, 0.0, 1e-10])
def test_exact_steering_bound_and_clear_excess_use_angular_units(delta, direction, heading, offset) -> None:
    path = _arc(delta, 0.6 + offset, direction=direction, heading=heading)
    if offset <= 0.0:
        _projection().project(path)
    else:
        with pytest.raises(ControlValidationError, match="steering"):
            _projection().project(path)


def test_first_representable_steering_outside_documented_roundoff_guard_is_rejected() -> None:
    guarded_limit = 0.6 + 8 * math.ulp(0.6)
    outside = math.nextafter(guarded_limit, math.inf)
    with pytest.raises(ControlValidationError, match="steering"):
        _projection().project(_arc(math.pi, outside))


@pytest.mark.parametrize("steering", [0.6, 0.7])
def test_large_wheelbase_uses_scaled_steering_arithmetic(steering) -> None:
    path = _arc(1e-308, steering, wheelbase=1e308)
    if steering == 0.6:
        _projection(wheelbase=1e308).project(path)
    else:
        with pytest.raises(ControlValidationError, match="steering"):
            _projection(wheelbase=1e308).project(path)


@pytest.mark.parametrize("steering", [0.6, 0.7])
def test_subnormal_heading_does_not_underflow_both_scaled_steering_operands(steering) -> None:
    path = _arc(math.ulp(0.0), steering, wheelbase=1e308)
    if steering == 0.6:
        _projection(wheelbase=1e308).project(path)
    else:
        with pytest.raises(ControlValidationError, match="steering"):
            _projection(wheelbase=1e308).project(path)
