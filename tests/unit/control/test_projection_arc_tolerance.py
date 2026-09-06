from __future__ import annotations

import math

import pytest
from tests.unit.control.test_projection import binding, trajectory

from fastsim.control import (
    BaseKinematicModel,
    ControlValidationError,
    ProjectionOptions,
    VirtualJointProjection,
)


def options(model: BaseKinematicModel) -> ProjectionOptions:
    if model is BaseKinematicModel.ACKERMANN:
        return ProjectionOptions(model, wheelbase_m=0.5, max_steering_angle_rad=0.6)
    return ProjectionOptions(model)


@pytest.mark.parametrize("model", [BaseKinematicModel.DIFFERENTIAL, BaseKinematicModel.ACKERMANN])
@pytest.mark.parametrize("angle", [-1e-6, -1e-8, 0.0, 1e-8, 1e-6, 0.1])
def test_tiny_heading_change_cannot_approve_one_meter_lateral_motion(model, angle) -> None:
    projection = VirtualJointProjection(binding(), options(model))
    path = trajectory(((0.0, 0.0, 0.0, 0.0, 0.0, 0.0), (0.1, 0.0, 1.0, angle, 0.0, 0.0)))
    with pytest.raises(ControlValidationError, match=r"lateral|unicycle"):
        projection.project(path)


@pytest.mark.parametrize("angle", [-math.pi, -0.2, -1e-8, 1e-8, 0.2, math.pi])
@pytest.mark.parametrize("direction", [-1.0, 1.0])
def test_constant_curvature_chords_remain_feasible(angle, direction) -> None:
    radius = direction * 2.0
    x = radius * math.sin(angle)
    # Half-angle form keeps the exact valid lateral component for tiny angles.
    y = radius * 2.0 * math.sin(angle / 2.0) ** 2
    projection = VirtualJointProjection(binding(), ProjectionOptions(BaseKinematicModel.DIFFERENTIAL))
    path = trajectory(((0.0, 0.0, 0.0, 0.0, 0.0, 0.0), (0.1, x, y, angle, 0.0, 0.0)))
    result = projection.project(path)
    assert result.base_track.frames[-1].values[:2] == pytest.approx((x, y))


@pytest.mark.parametrize("angle", [-math.pi, -0.2, -1e-8, 0.0, 1e-8, 0.2, math.pi])
@pytest.mark.parametrize("noise_in_tolerances", [0.5, 2.0])
@pytest.mark.parametrize("radius", [2.0, 50000.0])
@pytest.mark.parametrize("heading", [-1.2, 0.0, 1.2])
def test_feasibility_tolerance_is_an_absolute_perpendicular_distance(
    angle, noise_in_tolerances, radius, heading
) -> None:
    tolerance = 1e-5
    half = angle / 2.0
    error = noise_in_tolerances * tolerance
    forward = radius * math.sin(angle) - error * math.sin(half)
    lateral = radius * 2.0 * math.sin(half) ** 2 + error * math.cos(half)
    x = forward * math.cos(heading) - lateral * math.sin(heading)
    y = forward * math.sin(heading) + lateral * math.cos(heading)
    projection = VirtualJointProjection(binding(), ProjectionOptions(BaseKinematicModel.DIFFERENTIAL))
    path = trajectory(((0.0, 0.0, 0.0, heading, 0.0, 0.0), (0.1, x, y, heading + angle, 0.0, 0.0)))
    if noise_in_tolerances < 1.0:
        projection.project(path)
    else:
        with pytest.raises(ControlValidationError, match=r"unicycle|lateral"):
            projection.project(path)


@pytest.mark.parametrize("model", [BaseKinematicModel.DIFFERENTIAL, BaseKinematicModel.ACKERMANN])
@pytest.mark.parametrize("kind", ["subtraction", "rotation"])
def test_finite_coordinates_cannot_approve_nonfinite_segment_arithmetic(model, kind) -> None:
    if kind == "subtraction":
        rows = ((0.0, -1e308, 0.0, 0.0, 0.0, 0.0), (0.1, 1e308, 1.0, 1e-7, 0.0, 0.0))
    else:
        rows = ((0.0, 0.0, 0.0, math.pi / 4, 0.0, 0.0), (0.1, 1.5e308, 1.5e308, math.pi / 4 + 0.1, 0.0, 0.0))
    with pytest.raises(ControlValidationError, match=r"finite|representable"):
        VirtualJointProjection(binding(), options(model)).project(trajectory(rows))


@pytest.mark.parametrize("model", [BaseKinematicModel.DIFFERENTIAL, BaseKinematicModel.ACKERMANN])
def test_large_but_representable_straight_chord_remains_legal(model) -> None:
    rows = ((0.0, -1e150, 0.0, 0.0, 0.0, 0.0), (0.1, 1e150, 0.0, 0.0, 0.0, 0.0))
    result = VirtualJointProjection(binding(), options(model)).project(trajectory(rows))
    assert result.base_track.frames[-1].values[0] == 1e150
