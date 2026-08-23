from __future__ import annotations

import pytest

from fastsim.control.contracts import (
    ActuatorResource,
    CommandSpaceId,
    ControlChunk,
    ControlFrame,
    ControllerId,
    ControlObservationRef,
    ControlTrack,
    ResourceGroupId,
    WorldDependencyStamp,
)
from fastsim.control.errors import ControlValidationError
from fastsim.control.scheduling import (
    ScheduleRatePolicy,
    compile_chunk_schedule,
    compile_track_schedule,
)
from fastsim.runtime import EntityId


def track(
    track_id: str,
    *,
    entity: str = "robots.franka",
    group: str = "arm",
    times: tuple[float, ...],
) -> ControlTrack:
    return ControlTrack(
        track_id=track_id,
        resource=ActuatorResource(EntityId(entity), ResourceGroupId(group)),
        controller=ControllerId("joint.passthrough@1"),
        command_space=CommandSpaceId("joint.position@1"),
        frames=tuple(
            ControlFrame(
                time_from_start_s=authored_time,
                axes=("joint1",),
                values=(float(index),),
                units=("rad",),
            )
            for index, authored_time in enumerate(times)
        ),
    )


def chunk(*tracks: ControlTrack) -> ControlChunk:
    return ControlChunk(
        run_id="run-1",
        chunk_id="chunk-1",
        session_id="session-1",
        generation=1,
        dependency=WorldDependencyStamp(1, "scene-a", "collision-a"),
        observation=ControlObservationRef("run-1", 1, 0, 0.0, 1, 1, "fastsim-observation/1"),
        tracks=tracks,
    )


def test_exact_30_hz_track_on_120_hz_physics_has_expected_ticks() -> None:
    value = track("arm", times=tuple(index / 30 for index in range(8)))
    compiled = compile_track_schedule(
        value,
        physics_dt_seconds=1 / 120,
        rate_policy=ScheduleRatePolicy.EXACT,
    )
    assert compiled.due_tick_offsets == (0, 4, 8, 12, 16, 20, 24, 28)


def test_exact_policy_rejects_an_authored_time_off_the_physics_grid() -> None:
    value = track("arm", times=(0.0, 0.015))
    with pytest.raises(ControlValidationError, match="not on the physics tick grid"):
        compile_track_schedule(
            value,
            physics_dt_seconds=0.01,
            rate_policy="exact",
        )


def test_accumulate_policy_uses_deterministic_ceiling_phase_mapping() -> None:
    value = track("arm", times=tuple(index / 30 for index in range(6)))
    first = compile_track_schedule(value, physics_dt_seconds=0.01, rate_policy="accumulate")
    second = compile_track_schedule(value, physics_dt_seconds=0.01, rate_policy="accumulate")
    assert first == second
    assert first.due_tick_offsets == (0, 4, 7, 10, 14, 17)
    errors = tuple(
        due_tick * 0.01 - frame.time_from_start_s
        for due_tick, frame in zip(first.due_tick_offsets, value.frames, strict=True)
    )
    assert all(0.0 <= error < 0.01 for error in errors)


def test_control_rate_above_physics_is_rejected_before_tick_mapping() -> None:
    value = track("too-fast", times=(0.0, 0.005, 0.02))
    with pytest.raises(ControlValidationError, match="interval shorter than one physics tick"):
        compile_track_schedule(value, physics_dt_seconds=0.01)


def test_composite_schedule_has_canonical_track_order_and_one_shared_start_tick() -> None:
    # Reverse caller order deliberately.  Runtime application order is based on
    # canonical entity/group identity rather than caller container order.
    arm = track("arm-track", entity="robots.mobile", group="arm", times=(0.0, 0.02))
    base = track("base-track", entity="robots.mobile", group="base", times=(0.0, 0.01, 0.03))
    compiled = compile_chunk_schedule(
        chunk(base, arm),
        physics_dt_seconds=0.01,
        rate_policy="exact",
    )
    assert tuple(item.track.track_id for item in compiled.tracks) == ("arm-track", "base-track")
    assert tuple(item.tick_offset for item in compiled.control_ticks) == (0, 1, 2, 3)
    assert tuple(frame.track_id for frame in compiled.control_ticks[0].frames) == (
        "arm-track",
        "base-track",
    )

    bound = compiled.bind(41)
    assert bound.start_tick == 41
    assert bound.final_tick == 44
    assert bound.at_tick(41) == compiled.control_ticks[0]
    assert bound.at_tick(42) == compiled.control_ticks[1]
    assert bound.at_tick(40) is None


@pytest.mark.parametrize("physics_dt", [0.0, -0.01, float("nan"), float("inf"), True])
def test_invalid_physics_dt_is_rejected(physics_dt: float) -> None:
    with pytest.raises(ControlValidationError):
        compile_track_schedule(track("arm", times=(0.0,)), physics_dt_seconds=physics_dt)


def test_invalid_rate_policy_and_start_tick_are_rejected() -> None:
    value = chunk(track("arm", times=(0.0,)))
    with pytest.raises(ControlValidationError, match="rate_policy"):
        compile_chunk_schedule(value, physics_dt_seconds=0.01, rate_policy="nearest")
    compiled = compile_chunk_schedule(value, physics_dt_seconds=0.01)
    with pytest.raises(ControlValidationError, match="start_tick"):
        compiled.bind(0)
