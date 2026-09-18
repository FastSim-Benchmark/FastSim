from __future__ import annotations

from types import SimpleNamespace

import pytest

from fastsim.plugins.easy import JointPath, PluginClientError
from fastsim.plugins.easy.client import _validate_paths


class _CaptureView:
    def __init__(
        self,
        *,
        current: tuple[float, ...],
        units: tuple[str, ...] = ("rad",),
        lower: tuple[float | None, ...] = (0.0,),
        upper: tuple[float | None, ...] = (1.0,),
    ) -> None:
        self._target = SimpleNamespace(
            entity_id="articulations.door",
            group="door",
            joint_ids=("hinge",),
            positions=current,
            position_units=units,
            lower_limits=lower,
            upper_limits=upper,
        )

    def target(self, actor: str, group: str) -> SimpleNamespace:
        assert (actor, group) == ("door", "door")
        return self._target


def _path(*positions: tuple[float, ...]) -> tuple[JointPath, ...]:
    return (JointPath("door", "door", positions, tuple(float(index) for index in range(len(positions)))),)


@pytest.mark.parametrize(
    ("unit", "current"),
    (
        ("rad", -2.4e-6),
        ("m", -2.4e-6),
    ),
)
def test_exact_captured_start_accepts_bounded_solver_noise(unit: str, current: float) -> None:
    source = _CaptureView(current=(current,), units=(unit,))

    _validate_paths(_path((current,), (0.45,)), source)  # type: ignore[arg-type]


def test_captured_start_outside_noise_tolerance_is_rejected() -> None:
    current = -3.0e-5
    source = _CaptureView(current=(current,))

    with pytest.raises(PluginClientError, match="physical joint limit") as caught:
        _validate_paths(_path((current,), (0.45,)), source)  # type: ignore[arg-type]

    assert caught.value.code == "LIMIT_EXCEEDED"


def test_only_the_exact_capture_value_can_use_start_tolerance() -> None:
    source = _CaptureView(current=(-2.4e-6,))

    with pytest.raises(PluginClientError) as caught:
        _validate_paths(_path((-2.3e-6,), (0.45,)), source)  # type: ignore[arg-type]

    assert caught.value.code == "LIMIT_EXCEEDED"


@pytest.mark.parametrize("waypoint", ((-1.0e-9,), (1.0 + 1.0e-9,)))
def test_user_waypoints_remain_strictly_limited(waypoint: tuple[float, ...]) -> None:
    source = _CaptureView(current=(0.0,))

    with pytest.raises(PluginClientError) as caught:
        _validate_paths(_path((0.0,), waypoint), source)  # type: ignore[arg-type]

    assert caught.value.code == "LIMIT_EXCEEDED"
