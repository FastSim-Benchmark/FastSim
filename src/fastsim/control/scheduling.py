"""Deterministic compilation of authored control times onto physics ticks.

The compiler is deliberately pure.  It does not inspect wall time, Runtime
state, controller state, or a simulator backend.  A chunk is first compiled to
relative integer tick offsets and is bound to one shared absolute start tick
only when the authority-side executor schedules it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from itertools import pairwise

from .contracts import ActuatorResource, ControlChunk, ControlTrack
from .errors import ControlValidationError

_RATIONAL_DENOMINATOR_LIMIT = 1_000_000_000_000


class ScheduleRatePolicy(StrEnum):
    """How authored simulation times are mapped to the physics tick grid."""

    EXACT = "exact"
    ACCUMULATE = "accumulate"


@dataclass(frozen=True, slots=True)
class ScheduledTrackFrame:
    """One authored frame assigned to a relative physics tick."""

    track_id: str
    resource: ActuatorResource
    frame_index: int
    authored_time_s: float
    tick_offset: int


@dataclass(frozen=True, slots=True)
class ScheduledControlTick:
    """All authored frames due at one shared relative chunk tick."""

    tick_offset: int
    frames: tuple[ScheduledTrackFrame, ...]


@dataclass(frozen=True, slots=True)
class CompiledTrackSchedule:
    """The deterministic per-track mapping retained for tracing and execution."""

    track: ControlTrack
    due_tick_offsets: tuple[int, ...]

    def __post_init__(self) -> None:
        if len(self.due_tick_offsets) != len(self.track.frames):
            raise ControlValidationError("track schedule must map every authored frame exactly once")
        if not self.due_tick_offsets or self.due_tick_offsets[0] != 0:
            raise ControlValidationError("track schedule must begin at relative tick zero")
        if any(current <= previous for previous, current in pairwise(self.due_tick_offsets)):
            raise ControlValidationError("track schedule tick offsets must be strictly increasing")

    @property
    def final_tick_offset(self) -> int:
        return self.due_tick_offsets[-1]


@dataclass(frozen=True, slots=True)
class BoundChunkSchedule:
    """A compiled schedule bound atomically to one upcoming authority tick."""

    compiled: CompiledChunkSchedule
    start_tick: int

    def __post_init__(self) -> None:
        if not isinstance(self.start_tick, int) or isinstance(self.start_tick, bool) or self.start_tick <= 0:
            raise ControlValidationError("chunk schedule start_tick must be a positive integer")

    @property
    def final_tick(self) -> int:
        return self.start_tick + self.compiled.final_tick_offset

    def absolute_tick(self, tick_offset: int) -> int:
        if not isinstance(tick_offset, int) or isinstance(tick_offset, bool) or tick_offset < 0:
            raise ControlValidationError("relative tick offset must be a non-negative integer")
        return self.start_tick + tick_offset

    def at_tick(self, absolute_tick: int) -> ScheduledControlTick | None:
        if not isinstance(absolute_tick, int) or isinstance(absolute_tick, bool):
            raise ControlValidationError("absolute tick must be an integer")
        return self.compiled.at_offset(absolute_tick - self.start_tick)


@dataclass(frozen=True, slots=True)
class CompiledChunkSchedule:
    """Immutable relative schedule for every track in one composite chunk."""

    chunk_id: str
    physics_dt_seconds: float
    rate_policy: ScheduleRatePolicy
    tracks: tuple[CompiledTrackSchedule, ...]
    control_ticks: tuple[ScheduledControlTick, ...]

    def __post_init__(self) -> None:
        if not self.tracks:
            raise ControlValidationError("compiled chunk schedule requires at least one track")
        if not self.control_ticks or self.control_ticks[0].tick_offset != 0:
            raise ControlValidationError("compiled chunk schedule must begin at relative tick zero")
        offsets = tuple(item.tick_offset for item in self.control_ticks)
        if any(current <= previous for previous, current in pairwise(offsets)):
            raise ControlValidationError("compiled chunk control ticks must be strictly increasing")

    @property
    def final_tick_offset(self) -> int:
        return self.control_ticks[-1].tick_offset

    def bind(self, start_tick: int) -> BoundChunkSchedule:
        return BoundChunkSchedule(self, start_tick)

    def at_offset(self, tick_offset: int) -> ScheduledControlTick | None:
        if tick_offset < 0:
            return None
        # Chunk sizes are bounded by ControlLimits.  A linear scan keeps the
        # public value deeply immutable and lets the executor hold its own O(1)
        # cursor without embedding a mutable lookup table here.
        for control_tick in self.control_ticks:
            if control_tick.tick_offset == tick_offset:
                return control_tick
            if control_tick.tick_offset > tick_offset:
                return None
        return None


def compile_track_schedule(
    track: ControlTrack,
    *,
    physics_dt_seconds: float,
    rate_policy: ScheduleRatePolicy | str = ScheduleRatePolicy.ACCUMULATE,
) -> CompiledTrackSchedule:
    """Compile one explicit track timeline into relative integer tick offsets."""

    if not isinstance(track, ControlTrack):
        raise TypeError("track must be ControlTrack")
    policy = _rate_policy(rate_policy)
    physics_dt = _positive_seconds_fraction(physics_dt_seconds, "physics_dt_seconds")
    authored_times = tuple(_seconds_fraction(frame.time_from_start_s) for frame in track.frames)

    for previous, current in pairwise(authored_times):
        if current - previous < physics_dt:
            raise ControlValidationError(
                f"track {track.track_id!r} has a control interval shorter than one physics tick"
            )

    offsets = tuple(
        _map_time_to_tick(time_value, physics_dt=physics_dt, policy=policy, track_id=track.track_id)
        for time_value in authored_times
    )
    if len(set(offsets)) != len(offsets):
        raise ControlValidationError(f"track {track.track_id!r} maps multiple authored frames to one physics tick")
    return CompiledTrackSchedule(track=track, due_tick_offsets=offsets)


def compile_chunk_schedule(
    chunk: ControlChunk,
    *,
    physics_dt_seconds: float,
    rate_policy: ScheduleRatePolicy | str = ScheduleRatePolicy.ACCUMULATE,
) -> CompiledChunkSchedule:
    """Compile all tracks against one physics clock and shared time origin."""

    if not isinstance(chunk, ControlChunk):
        raise TypeError("chunk must be ControlChunk")
    policy = _rate_policy(rate_policy)
    physics_dt = _positive_seconds_fraction(physics_dt_seconds, "physics_dt_seconds")
    canonical_tracks = tuple(sorted(chunk.tracks, key=_track_sort_key))
    track_schedules = tuple(
        compile_track_schedule(
            track,
            physics_dt_seconds=float(physics_dt),
            rate_policy=policy,
        )
        for track in canonical_tracks
    )

    by_tick: dict[int, list[ScheduledTrackFrame]] = {}
    for track_schedule in track_schedules:
        for frame_index, tick_offset in enumerate(track_schedule.due_tick_offsets):
            authored = track_schedule.track.frames[frame_index]
            by_tick.setdefault(tick_offset, []).append(
                ScheduledTrackFrame(
                    track_id=track_schedule.track.track_id,
                    resource=track_schedule.track.resource,
                    frame_index=frame_index,
                    authored_time_s=authored.time_from_start_s,
                    tick_offset=tick_offset,
                )
            )

    control_ticks = tuple(
        ScheduledControlTick(
            tick_offset=tick_offset,
            frames=tuple(sorted(frames, key=_scheduled_frame_sort_key)),
        )
        for tick_offset, frames in sorted(by_tick.items())
    )
    return CompiledChunkSchedule(
        chunk_id=chunk.chunk_id,
        physics_dt_seconds=float(physics_dt),
        rate_policy=policy,
        tracks=track_schedules,
        control_ticks=control_ticks,
    )


def _rate_policy(value: ScheduleRatePolicy | str) -> ScheduleRatePolicy:
    try:
        return value if isinstance(value, ScheduleRatePolicy) else ScheduleRatePolicy(value)
    except (TypeError, ValueError) as error:
        choices = ", ".join(item.value for item in ScheduleRatePolicy)
        raise ControlValidationError(f"rate_policy must be one of [{choices}]") from error


def _positive_seconds_fraction(value: float, label: str) -> Fraction:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ControlValidationError(f"{label} must be finite")
    try:
        converted = float(value)
    except (OverflowError, TypeError, ValueError) as error:
        raise ControlValidationError(f"{label} must be finite") from error
    if not math.isfinite(converted):
        raise ControlValidationError(f"{label} must be finite")
    if converted <= 0.0:
        raise ControlValidationError(f"{label} must be positive")
    return _seconds_fraction(converted)


def _seconds_fraction(value: float) -> Fraction:
    # Inputs cross an immutable float contract.  Recovering the compact decimal
    # rational removes representational noise such as 1/30 versus 4*(1/120),
    # while all subsequent grid decisions use exact integer arithmetic.
    return Fraction(str(float(value))).limit_denominator(_RATIONAL_DENOMINATOR_LIMIT)


def _map_time_to_tick(
    authored_time: Fraction,
    *,
    physics_dt: Fraction,
    policy: ScheduleRatePolicy,
    track_id: str,
) -> int:
    ratio = authored_time / physics_dt
    quotient, remainder = divmod(ratio.numerator, ratio.denominator)
    if policy is ScheduleRatePolicy.EXACT:
        if remainder:
            raise ControlValidationError(
                f"track {track_id!r} authored time {float(authored_time):.17g}s is not on the physics tick grid"
            )
        return quotient
    return quotient if remainder == 0 else quotient + 1


def _track_sort_key(track: ControlTrack) -> tuple[str, str, str]:
    return (str(track.resource.entity_id), str(track.resource.group), track.track_id)


def _scheduled_frame_sort_key(frame: ScheduledTrackFrame) -> tuple[str, str, str, int]:
    return (str(frame.resource.entity_id), str(frame.resource.group), frame.track_id, frame.frame_index)


__all__ = (
    "BoundChunkSchedule",
    "CompiledChunkSchedule",
    "CompiledTrackSchedule",
    "ScheduleRatePolicy",
    "ScheduledControlTick",
    "ScheduledTrackFrame",
    "compile_chunk_schedule",
    "compile_track_schedule",
)
