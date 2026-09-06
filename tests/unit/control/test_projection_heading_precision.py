from __future__ import annotations

import math
import random

import pytest
from tests.unit.control.test_projection import binding, trajectory

from fastsim.control import BaseKinematicModel, ControlValidationError, ProjectionOptions, VirtualJointProjection


@pytest.mark.parametrize("delta", [-1e-6, 1e-6])
def test_tiny_arc_at_exact_steering_limit_is_not_changed_by_heading_unwrap(delta: float) -> None:
    radius = 0.5 / math.tan(0.6)
    path = trajectory(
        (
            (0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            (0.1, radius * math.sin(delta), 2 * radius * math.sin(delta / 2) ** 2, delta, 0.0, 0.0),
        )
    )
    options = ProjectionOptions(
        BaseKinematicModel.ACKERMANN,
        feasibility_tolerance_m=1e-12,
        wheelbase_m=0.5,
        max_steering_angle_rad=0.6,
    )
    result = VirtualJointProjection(binding(), options).project(path)
    assert result.unwrapped_yaw_rad == (0.0, delta)


@pytest.mark.parametrize(
    "headings, expected",
    [
        ((0.0, 1e-12, -1e-12, 0.0), (0.0, 1e-12, -1e-12, 0.0)),
        ((0.0, math.pi, 0.0, -math.pi, 0.0), (0.0, math.pi, 0.0, -math.pi, 0.0)),
        ((0.0, 3 * math.pi), (0.0, math.pi)),
        ((0.0, -3 * math.pi), (0.0, -math.pi)),
        ((math.pi - 0.1, -math.pi + 0.1, math.pi - 0.1), (math.pi - 0.1, math.pi + 0.1, math.pi - 0.1)),
        ((-math.pi + 0.1, math.pi - 0.1, -math.pi + 0.1), (-math.pi + 0.1, -math.pi - 0.1, -math.pi + 0.1)),
    ],
)
def test_shortest_heading_changes_keep_tiny_delta_and_signed_half_turn_semantics(headings, expected) -> None:
    path = trajectory(tuple((index * 0.1, 0.0, 0.0, yaw, 0.0, 0.0) for index, yaw in enumerate(headings)))
    result = VirtualJointProjection(binding()).project(path)
    assert result.unwrapped_yaw_rad == pytest.approx(expected, rel=1e-15, abs=1e-25)


def test_unrepresentable_heading_difference_is_rejected_as_control_validation() -> None:
    path = trajectory(((0.0, 0.0, 0.0, -1e308, 0.0, 0.0), (0.1, 0.0, 0.0, 1e308, 0.0, 0.0)))
    with pytest.raises(ControlValidationError):
        VirtualJointProjection(binding()).project(path)


@pytest.mark.parametrize("seed", [20260907, 92317])
def test_seeded_multisegment_wraps_preserve_rotation_and_shortest_changes(seed: int) -> None:
    randomizer = random.Random(seed)
    headings = tuple(randomizer.uniform(-math.pi, math.pi) + randomizer.randint(-5, 5) * math.tau for _ in range(1000))
    path = trajectory(tuple((index * 0.1, 0.0, 0.0, yaw, 0.0, 0.0) for index, yaw in enumerate(headings)))
    result = VirtualJointProjection(binding()).project(path)
    for previous, current in zip(result.unwrapped_yaw_rad, result.unwrapped_yaw_rad[1:], strict=False):
        assert abs(current - previous) <= math.pi + 2e-14
    for authored, unwrapped, frame in zip(headings, result.unwrapped_yaw_rad, result.base_track.frames, strict=True):
        assert math.sin(unwrapped) == pytest.approx(math.sin(authored), abs=5e-14)
        assert math.cos(unwrapped) == pytest.approx(math.cos(authored), abs=5e-14)
        expected_quaternion = (math.sin(authored / 2), math.cos(authored / 2))
        dot = frame.values[-2] * expected_quaternion[0] + frame.values[-1] * expected_quaternion[1]
        assert abs(dot) == pytest.approx(1.0, abs=5e-14)
