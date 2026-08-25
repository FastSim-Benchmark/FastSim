"""Immutable, source-neutral control values.

The values in this module deliberately describe generic entities and semantic
actuator resources.  They contain neither simulator handles nor physical DOF
indices.  A complete chunk is finite and uses one shared simulation timeline.
"""

from __future__ import annotations

import hashlib
import math
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import pairwise
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from fastsim.runtime import EntityId, ObservationSnapshot, WorldStateSnapshot

from .errors import ControlValidationError, _bounded_type_name

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
_VERSIONED_ID = re.compile(r"^[a-z][a-z0-9_.-]*@[1-9][0-9]*$")
_UNIT = re.compile(r"^[A-Za-z][A-Za-z0-9*/^_.-]*$")
_HARD_MAX_METADATA_DEPTH = 32
_HARD_MAX_METADATA_ENTRIES = 65_536
_HARD_MAX_STRING_BYTES = 1_048_576
CONTROL_COMPLETION_BOUNDARY_SCHEMA_VERSION = "fastsim-control-completion-boundary/1"


def _identifier(value: object, label: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ControlValidationError(f"{label} must be a stable non-empty identifier")
    return value


def _versioned_identifier(value: object, label: str) -> str:
    if not isinstance(value, str) or not _VERSIONED_ID.fullmatch(value):
        raise ControlValidationError(f"{label} must use a versioned identifier such as 'joint.position@1'")
    return value


def _finite(value: object, label: str, *, minimum: float | None = None) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ControlValidationError(f"{label} must be finite")
    try:
        converted = float(value)
    except (OverflowError, TypeError, ValueError) as error:
        raise ControlValidationError(f"{label} must be finite") from error
    if not math.isfinite(converted):
        raise ControlValidationError(f"{label} must be finite")
    result = 0.0 if converted == 0.0 else converted
    if minimum is not None and result < minimum:
        raise ControlValidationError(f"{label} must be at least {minimum}")
    return result


def _optional_finite(value: object | None, label: str, *, minimum: float | None = None) -> float | None:
    return None if value is None else _finite(value, label, minimum=minimum)


def _integer(value: object, label: str, *, minimum: int = 0) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ControlValidationError(f"{label} must be an integer of at least {minimum}")
    return value


def _optional_integer(value: object | None, label: str, *, minimum: int = 0) -> int | None:
    return None if value is None else _integer(value, label, minimum=minimum)


def _sequence(value: object, label: str) -> tuple[Any, ...]:
    if isinstance(value, (str, bytes, bytearray)):
        raise ControlValidationError(f"{label} must be a sequence, not text or bytes")
    try:
        return tuple(value)  # type: ignore[arg-type]
    except TypeError as error:
        raise ControlValidationError(f"{label} must be a sequence") from error


def _enum(value: object, enum_type: type[StrEnum], label: str):
    try:
        return value if isinstance(value, enum_type) else enum_type(value)
    except (TypeError, ValueError) as error:
        choices = ", ".join(item.value for item in enum_type)
        raise ControlValidationError(f"{label} must be one of [{choices}]") from error


def _freeze_json(
    value: Any,
    *,
    _depth: int = 0,
    _entries: list[int] | None = None,
    _seen: set[int] | None = None,
) -> Any:
    if _depth > _HARD_MAX_METADATA_DEPTH:
        raise ControlValidationError("metadata exceeds hard nesting-depth limit")
    entries = [0] if _entries is None else _entries
    seen = set() if _seen is None else _seen
    entries[0] += 1
    if entries[0] > _HARD_MAX_METADATA_ENTRIES:
        raise ControlValidationError("metadata exceeds hard entry-count limit")
    if value is None or isinstance(value, (bool, int, str)):
        if isinstance(value, str) and len(value.encode("utf-8")) > _HARD_MAX_STRING_BYTES:
            raise ControlValidationError("metadata string exceeds hard byte limit")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ControlValidationError("metadata cannot contain non-finite floats")
        return 0.0 if value == 0.0 else value
    if isinstance(value, Mapping):
        identity = id(value)
        if identity in seen:
            raise ControlValidationError("metadata cannot contain reference cycles")
        seen.add(identity)
        frozen: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ControlValidationError("metadata keys must be strings")
            if len(key.encode("utf-8")) > _HARD_MAX_STRING_BYTES:
                raise ControlValidationError("metadata key exceeds hard byte limit")
            frozen[key] = _freeze_json(item, _depth=_depth + 1, _entries=entries, _seen=seen)
        seen.remove(identity)
        return MappingProxyType(frozen)
    if isinstance(value, (tuple, list)):
        identity = id(value)
        if identity in seen:
            raise ControlValidationError("metadata cannot contain reference cycles")
        seen.add(identity)
        result = tuple(_freeze_json(item, _depth=_depth + 1, _entries=entries, _seen=seen) for item in value)
        seen.remove(identity)
        return result
    raise ControlValidationError(f"metadata value {_bounded_type_name(value)[0]} is not serializable")


@dataclass(frozen=True, slots=True, order=True)
class ResourceGroupId:
    value: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", _identifier(self.value, "resource group"))

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True, order=True)
class ActuatorResource:
    entity_id: EntityId
    group: ResourceGroupId

    def __post_init__(self) -> None:
        if isinstance(self.entity_id, str):
            object.__setattr__(self, "entity_id", EntityId(self.entity_id))
        if isinstance(self.group, str):
            object.__setattr__(self, "group", ResourceGroupId(self.group))
        if not isinstance(self.entity_id, EntityId) or not isinstance(self.group, ResourceGroupId):
            raise ControlValidationError("actuator resource requires EntityId and ResourceGroupId")

    def __str__(self) -> str:
        return f"{self.entity_id}:{self.group}"


@dataclass(frozen=True, slots=True)
class ResourceSet:
    values: tuple[ActuatorResource, ...]

    def __post_init__(self) -> None:
        values = _sequence(self.values, "resource set values")
        if not values:
            raise ControlValidationError("resource set must not be empty")
        if any(not isinstance(value, ActuatorResource) for value in values):
            raise ControlValidationError("resource set entries must be ActuatorResource values")
        canonical = tuple(sorted(values))
        if len(set(canonical)) != len(canonical):
            raise ControlValidationError("resource set contains duplicates")
        object.__setattr__(self, "values", canonical)

    def __contains__(self, resource: object) -> bool:
        return resource in self.values

    def __iter__(self):
        return iter(self.values)

    def __len__(self) -> int:
        return len(self.values)

    def isdisjoint(self, other: ResourceSet) -> bool:
        return set(self.values).isdisjoint(other.values)


@dataclass(frozen=True, slots=True, order=True)
class CommandSpaceId:
    value: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", _versioned_identifier(self.value, "command space"))

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True, order=True)
class ControllerId:
    value: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", _versioned_identifier(self.value, "controller"))

    def __str__(self) -> str:
        return self.value


class InterpolationMode(StrEnum):
    ZERO_ORDER_HOLD = "zero_order_hold"
    LINEAR = "linear"


class ChunkStartMode(StrEnum):
    NEXT_CONTROL_TICK = "next_control_tick"
    ABSOLUTE_SIM_TIME = "absolute_sim_time"


class LatePolicy(StrEnum):
    REJECT = "reject"
    RETIME_IF_SAFE = "retime_if_safe"


class WorldChangePolicy(StrEnum):
    ABORT = "abort"
    REVALIDATE = "revalidate"


class PreemptionPolicy(StrEnum):
    ALLOW = "allow"
    DENY = "deny"


class CompletionPolicy(StrEnum):
    ALL_FRAMES_APPLIED = "all_frames_applied"
    DURATION = "duration"
    CONTROLLER_DONE = "controller_done"


class TerminalPolicy(StrEnum):
    HOLD = "hold"
    ZERO = "zero"
    CONTROLLER_DEFAULT = "controller_default"


class IdlePolicyKind(StrEnum):
    PAUSE_AT_BOUNDARY = "pause_at_boundary"
    HOLD = "hold"
    CONTINUE_LAST_VALID = "continue_last_valid"


class ChunkStatus(StrEnum):
    PENDING = "pending"
    QUEUED = "queued"
    SCHEDULED = "scheduled"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    CANCELLED = "cancelled"
    PREEMPTED = "preempted"
    EXPIRED = "expired"
    REJECTED = "rejected"
    FAILED = "failed"
    GENERATION_CHANGED = "generation_changed"
    WORLD_CHANGED = "world_changed"


_TERMINAL_CHUNK_STATUSES = frozenset(
    {
        ChunkStatus.SUCCEEDED,
        ChunkStatus.CANCELLED,
        ChunkStatus.PREEMPTED,
        ChunkStatus.EXPIRED,
        ChunkStatus.REJECTED,
        ChunkStatus.FAILED,
        ChunkStatus.GENERATION_CHANGED,
        ChunkStatus.WORLD_CHANGED,
    }
)


class ControlEventKind(StrEnum):
    SESSION_OPENED = "session_opened"
    SESSION_HEARTBEAT = "session_heartbeat"
    SESSION_CLOSED = "session_closed"
    CHUNK_ACCEPTED = "chunk_accepted"
    CHUNK_QUEUED = "chunk_queued"
    CHUNK_STARTED = "chunk_started"
    LEASE_REQUESTED = "lease_requested"
    LEASE_ACQUIRED = "lease_acquired"
    LEASE_PREEMPTED = "lease_preempted"
    LEASE_RELEASED = "lease_released"
    LEASE_EXPIRED = "lease_expired"
    LEASE_RECLAIMED = "lease_reclaimed"
    FRAME_APPLIED = "frame_applied"
    IDLE_POLICY_APPLIED = "idle_policy_applied"
    CHUNK_SUCCEEDED = "chunk_succeeded"
    CHUNK_CANCELLED = "chunk_cancelled"
    CHUNK_PREEMPTED = "chunk_preempted"
    CHUNK_EXPIRED = "chunk_expired"
    CHUNK_REJECTED = "chunk_rejected"
    CHUNK_FAILED = "chunk_failed"
    GENERATION_INVALIDATED = "generation_invalidated"
    EXECUTOR_CLOSED = "executor_closed"


class LeaseStatus(StrEnum):
    REQUESTED = "requested"
    GRANTED = "granted"
    PREEMPTED = "preempted"
    RELEASED = "released"
    EXPIRED = "expired"
    RECLAIMED = "reclaimed"


@dataclass(frozen=True, slots=True)
class ControlFrame:
    time_from_start_s: float
    axes: tuple[str, ...]
    values: tuple[float, ...]
    units: tuple[str, ...]
    frame: str | None = None
    dtype: str = "float64"

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "time_from_start_s",
            _finite(self.time_from_start_s, "frame time_from_start_s", minimum=0.0),
        )
        axes = _sequence(self.axes, "frame axes")
        if not axes or any(not isinstance(axis, str) or not _ID.fullmatch(axis) for axis in axes):
            raise ControlValidationError("frame axes must be non-empty stable identifiers")
        if len(set(axes)) != len(axes):
            raise ControlValidationError("frame axes must be unique")
        values = tuple(_finite(value, "frame value") for value in _sequence(self.values, "frame values"))
        units = _sequence(self.units, "frame units")
        if len(values) != len(axes) or len(units) != len(axes):
            raise ControlValidationError("frame axes, values, and units must have identical lengths")
        if any(not isinstance(unit, str) or not _UNIT.fullmatch(unit) for unit in units):
            raise ControlValidationError("frame units must be explicit unit identifiers")
        if self.frame is not None:
            _identifier(self.frame, "frame")
        if self.dtype != "float64":
            raise ControlValidationError("control frame dtype must be explicitly 'float64'")
        object.__setattr__(self, "axes", axes)
        object.__setattr__(self, "values", values)
        object.__setattr__(self, "units", units)


@dataclass(frozen=True, slots=True)
class ControlTrack:
    track_id: str
    resource: ActuatorResource
    controller: ControllerId
    command_space: CommandSpaceId
    frames: tuple[ControlFrame, ...]
    interpolation: InterpolationMode = InterpolationMode.ZERO_ORDER_HOLD
    semantics: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _identifier(self.track_id, "track ID")
        if isinstance(self.resource, tuple) and len(self.resource) == 2:
            object.__setattr__(self, "resource", ActuatorResource(*self.resource))
        if isinstance(self.controller, str):
            object.__setattr__(self, "controller", ControllerId(self.controller))
        if isinstance(self.command_space, str):
            object.__setattr__(self, "command_space", CommandSpaceId(self.command_space))
        if not isinstance(self.resource, ActuatorResource):
            raise ControlValidationError("track resource must be ActuatorResource")
        if not isinstance(self.controller, ControllerId) or not isinstance(self.command_space, CommandSpaceId):
            raise ControlValidationError("track controller and command space must be versioned identifiers")
        object.__setattr__(
            self,
            "interpolation",
            _enum(self.interpolation, InterpolationMode, "track interpolation"),
        )
        frames = _sequence(self.frames, "track frames")
        if not frames or any(not isinstance(frame, ControlFrame) for frame in frames):
            raise ControlValidationError("track must contain at least one ControlFrame")
        if frames[0].time_from_start_s != 0.0:
            raise ControlValidationError("track timeline must begin at 0 seconds")
        for previous, current in pairwise(frames):
            if current.time_from_start_s <= previous.time_from_start_s:
                raise ControlValidationError("track frame times must be strictly increasing")
        first = frames[0]
        if any(
            (frame.axes, frame.units, frame.frame) != (first.axes, first.units, first.frame) for frame in frames[1:]
        ):
            raise ControlValidationError("track axes, units, and frame must remain stable")
        object.__setattr__(self, "frames", frames)
        semantics = _freeze_json(self.semantics)
        if not isinstance(semantics, Mapping):
            raise ControlValidationError("track semantics must be a mapping")
        object.__setattr__(self, "semantics", semantics)

    @property
    def duration_s(self) -> float:
        return self.frames[-1].time_from_start_s


@dataclass(frozen=True, slots=True)
class WorldDependencyStamp:
    generation: int
    scene_revision: str
    collision_revision: str
    scoped_revisions: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.generation, int) or isinstance(self.generation, bool) or self.generation <= 0:
            raise ControlValidationError("world dependency generation must be positive")
        _identifier(self.scene_revision, "scene revision")
        _identifier(self.collision_revision, "collision revision")
        scopes = _sequence(self.scoped_revisions, "scoped revisions")
        for item in scopes:
            if not isinstance(item, tuple) or len(item) != 2:
                raise ControlValidationError("scoped revisions must be (scope, revision) pairs")
            _identifier(item[0], "dependency scope")
            _identifier(item[1], "dependency revision")
        canonical = tuple(sorted(scopes))
        if len({scope for scope, _ in canonical}) != len(canonical):
            raise ControlValidationError("world dependency scopes must be unique")
        object.__setattr__(self, "scoped_revisions", canonical)

    @property
    def scopes(self) -> tuple[str, ...]:
        return tuple(scope for scope, _ in self.scoped_revisions)


@runtime_checkable
class WorldDependencyProvider(Protocol):
    """Authority-side provider of canonical, scope-aware world revisions."""

    def current(self, *, generation: int, scopes: tuple[str, ...]) -> WorldDependencyStamp: ...


@dataclass(frozen=True, slots=True)
class ControlContext:
    run_id: str
    generation: int
    world_state: WorldStateSnapshot
    observation: ObservationSnapshot
    dependency: WorldDependencyStamp
    allowed_channels: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _identifier(self.run_id, "control context run ID")
        if not isinstance(self.generation, int) or isinstance(self.generation, bool) or self.generation <= 0:
            raise ControlValidationError("control context generation must be positive")
        if not isinstance(self.world_state, WorldStateSnapshot):
            raise ControlValidationError("control context world_state must be WorldStateSnapshot")
        if not isinstance(self.observation, ObservationSnapshot):
            raise ControlValidationError("control context observation must be ObservationSnapshot")
        if not isinstance(self.dependency, WorldDependencyStamp):
            raise ControlValidationError("control context dependency must be WorldDependencyStamp")
        envelopes = (
            (self.world_state.run_id, self.world_state.generation, self.world_state.sim_tick),
            (self.observation.run_id, self.observation.generation, self.observation.sim_tick),
            (self.run_id, self.generation, self.observation.sim_tick),
        )
        if len(set(envelopes)) != 1:
            raise ControlValidationError("control context snapshots must share one committed envelope")
        if self.world_state.sim_time_s != self.observation.sim_time_s:
            raise ControlValidationError("control context snapshots must share simulation time")
        if self.dependency.generation != self.generation:
            raise ControlValidationError("control context dependency generation is stale")
        channels = _sequence(self.allowed_channels, "control context channels")
        if any(not isinstance(channel, str) or not _ID.fullmatch(channel) for channel in channels):
            raise ControlValidationError("control context channels must be stable identifiers")
        if len(set(channels)) != len(channels):
            raise ControlValidationError("control context channels must be unique")
        allowed = set(channels)
        if any(key not in allowed for key in self.observation.values):
            raise ControlValidationError("control context observation contains a channel outside session scope")
        if any(key not in allowed for key in self.world_state.values):
            raise ControlValidationError("control context world state contains a channel outside session scope")
        object.__setattr__(self, "allowed_channels", tuple(sorted(channels)))

    @property
    def observation_ref(self) -> ControlObservationRef:
        return ControlObservationRef.from_snapshot(self.observation)


@dataclass(frozen=True, slots=True)
class ChunkTiming:
    start_mode: ChunkStartMode = ChunkStartMode.NEXT_CONTROL_TICK
    start_sim_time_s: float | None = None
    valid_from_sim_time_s: float | None = None
    valid_until_sim_time_s: float | None = None
    late: LatePolicy = LatePolicy.REJECT

    def __post_init__(self) -> None:
        object.__setattr__(self, "start_mode", _enum(self.start_mode, ChunkStartMode, "chunk start mode"))
        object.__setattr__(self, "late", _enum(self.late, LatePolicy, "chunk late policy"))
        start = _optional_finite(self.start_sim_time_s, "chunk start_sim_time_s", minimum=0.0)
        valid_from = _optional_finite(self.valid_from_sim_time_s, "chunk valid_from_sim_time_s", minimum=0.0)
        valid_until = _optional_finite(self.valid_until_sim_time_s, "chunk valid_until_sim_time_s", minimum=0.0)
        if self.start_mode is ChunkStartMode.ABSOLUTE_SIM_TIME and start is None:
            raise ControlValidationError("absolute start mode requires start_sim_time_s")
        if self.start_mode is ChunkStartMode.NEXT_CONTROL_TICK and start is not None:
            raise ControlValidationError("next-control-tick start cannot specify start_sim_time_s")
        if valid_from is not None and valid_until is not None and valid_until <= valid_from:
            raise ControlValidationError("chunk valid_until_sim_time_s must be later than valid_from_sim_time_s")
        object.__setattr__(self, "start_sim_time_s", start)
        object.__setattr__(self, "valid_from_sim_time_s", valid_from)
        object.__setattr__(self, "valid_until_sim_time_s", valid_until)


@dataclass(frozen=True, slots=True)
class IdlePolicy:
    kind: IdlePolicyKind = IdlePolicyKind.HOLD
    continue_valid_for_sim_s: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", _enum(self.kind, IdlePolicyKind, "idle policy"))
        horizon = _optional_finite(
            self.continue_valid_for_sim_s,
            "continue_valid_for_sim_s",
            minimum=0.0,
        )
        if self.kind is IdlePolicyKind.CONTINUE_LAST_VALID:
            if horizon is None or horizon <= 0.0:
                raise ControlValidationError("continue_last_valid requires a positive finite freshness horizon")
        elif horizon is not None:
            raise ControlValidationError("only continue_last_valid accepts a freshness horizon")
        object.__setattr__(self, "continue_valid_for_sim_s", horizon)


@dataclass(frozen=True, slots=True)
class ChunkExecutionPolicy:
    completion: CompletionPolicy = CompletionPolicy.ALL_FRAMES_APPLIED
    world_change: WorldChangePolicy = WorldChangePolicy.ABORT
    preemption: PreemptionPolicy = PreemptionPolicy.ALLOW
    terminal: TerminalPolicy = TerminalPolicy.HOLD
    idle: IdlePolicy = field(default_factory=IdlePolicy)
    duration_s: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "completion", _enum(self.completion, CompletionPolicy, "completion policy"))
        object.__setattr__(self, "world_change", _enum(self.world_change, WorldChangePolicy, "world-change policy"))
        object.__setattr__(self, "preemption", _enum(self.preemption, PreemptionPolicy, "preemption policy"))
        object.__setattr__(self, "terminal", _enum(self.terminal, TerminalPolicy, "terminal policy"))
        if not isinstance(self.idle, IdlePolicy):
            raise ControlValidationError("execution idle policy must be IdlePolicy")
        duration = _optional_finite(self.duration_s, "completion duration_s", minimum=0.0)
        if self.completion is CompletionPolicy.DURATION:
            if duration is None or duration <= 0.0:
                raise ControlValidationError("duration completion requires positive duration_s")
        elif duration is not None:
            raise ControlValidationError("duration_s is only valid for duration completion")
        object.__setattr__(self, "duration_s", duration)


@dataclass(frozen=True, slots=True)
class ControlObservationRef:
    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    sequence: int
    captured_monotonic_ns: int
    schema_version: str

    def __post_init__(self) -> None:
        _identifier(self.run_id, "observation run ID")
        if not isinstance(self.generation, int) or isinstance(self.generation, bool) or self.generation <= 0:
            raise ControlValidationError("observation generation must be positive")
        if not isinstance(self.sim_tick, int) or isinstance(self.sim_tick, bool) or self.sim_tick < 0:
            raise ControlValidationError("observation tick must be a non-negative integer")
        object.__setattr__(self, "sim_time_s", _finite(self.sim_time_s, "observation sim_time_s", minimum=0.0))
        if not isinstance(self.sequence, int) or isinstance(self.sequence, bool) or self.sequence <= 0:
            raise ControlValidationError("observation sequence must be positive")
        if (
            not isinstance(self.captured_monotonic_ns, int)
            or isinstance(self.captured_monotonic_ns, bool)
            or self.captured_monotonic_ns <= 0
        ):
            raise ControlValidationError("observation capture timestamp must be positive")
        if not isinstance(self.schema_version, str) or not self.schema_version:
            raise ControlValidationError("observation schema version must be non-empty")

    @classmethod
    def from_snapshot(cls, snapshot: ObservationSnapshot) -> ControlObservationRef:
        if not isinstance(snapshot, ObservationSnapshot):
            raise TypeError("snapshot must be ObservationSnapshot")
        return cls(
            run_id=snapshot.run_id,
            generation=snapshot.generation,
            sim_tick=snapshot.sim_tick,
            sim_time_s=snapshot.sim_time_s,
            sequence=snapshot.sequence,
            captured_monotonic_ns=snapshot.captured_monotonic_ns,
            schema_version=snapshot.schema_version,
        )

    @property
    def observation_id(self) -> str:
        canonical = (
            f"{self.run_id}\x1f{self.generation}\x1f{self.sim_tick}\x1f{self.sim_time_s:.17g}\x1f"
            f"{self.sequence}\x1f{self.schema_version}"
        )
        return f"obs-sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


@dataclass(frozen=True, slots=True)
class ControlProvenance:
    producer: str
    producer_version: str
    trace_id: str
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _identifier(self.producer, "producer")
        _identifier(self.producer_version, "producer version")
        _identifier(self.trace_id, "trace ID")
        frozen = _freeze_json(self.details)
        assert isinstance(frozen, Mapping)
        object.__setattr__(self, "details", frozen)


@dataclass(frozen=True, slots=True)
class ControlChunk:
    run_id: str
    chunk_id: str
    session_id: str
    generation: int
    dependency: WorldDependencyStamp
    observation: ControlObservationRef
    tracks: tuple[ControlTrack, ...]
    timing: ChunkTiming = field(default_factory=ChunkTiming)
    execution: ChunkExecutionPolicy = field(default_factory=ChunkExecutionPolicy)
    provenance: ControlProvenance = field(default_factory=lambda: ControlProvenance("unknown", "unknown", "untraced"))
    produced_at_monotonic_ns: int = field(default_factory=time.monotonic_ns)
    schema_version: str = "fastsim-control/1"

    def __post_init__(self) -> None:
        _identifier(self.run_id, "chunk run ID")
        _identifier(self.chunk_id, "chunk ID")
        _identifier(self.session_id, "session ID")
        if self.schema_version != "fastsim-control/1":
            raise ControlValidationError("unsupported control chunk schema")
        if not isinstance(self.generation, int) or isinstance(self.generation, bool) or self.generation <= 0:
            raise ControlValidationError("chunk generation must be positive")
        if not isinstance(self.dependency, WorldDependencyStamp):
            raise ControlValidationError("chunk dependency must be WorldDependencyStamp")
        if not isinstance(self.observation, ControlObservationRef):
            raise ControlValidationError("chunk observation must be ControlObservationRef")
        if not isinstance(self.timing, ChunkTiming):
            raise ControlValidationError("chunk timing must be ChunkTiming")
        if not isinstance(self.execution, ChunkExecutionPolicy):
            raise ControlValidationError("chunk execution must be ChunkExecutionPolicy")
        if not isinstance(self.provenance, ControlProvenance):
            raise ControlValidationError("chunk provenance must be ControlProvenance")
        if self.dependency.generation != self.generation:
            raise ControlValidationError("chunk and world dependency generations must match")
        if self.observation.generation != self.generation:
            raise ControlValidationError("chunk and observation generations must match")
        if self.observation.run_id != self.run_id:
            raise ControlValidationError("chunk and observation run IDs must match")
        tracks = _sequence(self.tracks, "chunk tracks")
        if not tracks or any(not isinstance(track, ControlTrack) for track in tracks):
            raise ControlValidationError("chunk must contain at least one ControlTrack")
        track_ids = [track.track_id for track in tracks]
        resources = [track.resource for track in tracks]
        if len(set(track_ids)) != len(track_ids):
            raise ControlValidationError("chunk track IDs must be unique")
        if len(set(resources)) != len(resources):
            raise ControlValidationError("chunk cannot contain overlapping resource tracks")
        if not isinstance(self.produced_at_monotonic_ns, int) or self.produced_at_monotonic_ns <= 0:
            raise ControlValidationError("produced_at_monotonic_ns must be positive")
        object.__setattr__(self, "tracks", tracks)

    @property
    def resources(self) -> ResourceSet:
        return ResourceSet(tuple(track.resource for track in self.tracks))

    @property
    def duration_s(self) -> float:
        if self.execution.completion is CompletionPolicy.DURATION:
            assert self.execution.duration_s is not None
            return self.execution.duration_s
        return max(track.duration_s for track in self.tracks)

    @property
    def planned_frame_count(self) -> int:
        return sum(len(track.frames) for track in self.tracks)


@dataclass(frozen=True, slots=True)
class SessionPolicy:
    """Trusted service-side authority and observation policy.

    ``max_observation_age_sim_s=None`` is deliberately strict: only the latest
    committed observation is admissible. A positive value opens a bounded
    simulation-time window, including its exact upper boundary. Producers
    cannot override this value on a chunk.
    """

    principal_id: str
    source_id: str
    allowed_resources: ResourceSet
    observation_channels: tuple[str, ...]
    precedence_tier: int
    priority: int = 0
    max_observation_age_sim_s: float | None = None
    lease_timeout_wall_s: float | None = None
    heartbeat_timeout_wall_s: float | None = None
    may_preempt: bool = True

    def __post_init__(self) -> None:
        _identifier(self.principal_id, "principal ID")
        _identifier(self.source_id, "source ID")
        if (
            not isinstance(self.precedence_tier, int)
            or isinstance(self.precedence_tier, bool)
            or self.precedence_tier < 0
        ):
            raise ControlValidationError("precedence tier must be a non-negative integer")
        if not isinstance(self.priority, int) or isinstance(self.priority, bool):
            raise ControlValidationError("session priority must be an integer")
        if not isinstance(self.allowed_resources, ResourceSet):
            raise ControlValidationError("allowed_resources must be ResourceSet")
        channels = _sequence(self.observation_channels, "session observation channels")
        if any(not isinstance(channel, str) or not _ID.fullmatch(channel) for channel in channels):
            raise ControlValidationError("session observation channels must be stable identifiers")
        if len(set(channels)) != len(channels):
            raise ControlValidationError("session observation channels must be unique")
        object.__setattr__(self, "observation_channels", tuple(sorted(channels)))
        max_age = _optional_finite(
            self.max_observation_age_sim_s,
            "max_observation_age_sim_s",
            minimum=0.0,
        )
        lease = _optional_finite(self.lease_timeout_wall_s, "lease_timeout_wall_s", minimum=0.0)
        heartbeat = _optional_finite(
            self.heartbeat_timeout_wall_s,
            "heartbeat_timeout_wall_s",
            minimum=0.0,
        )
        if max_age == 0.0 or lease == 0.0 or heartbeat == 0.0:
            raise ControlValidationError("observation age, lease, and heartbeat limits must be positive when provided")
        object.__setattr__(self, "max_observation_age_sim_s", max_age)
        object.__setattr__(self, "lease_timeout_wall_s", lease)
        object.__setattr__(self, "heartbeat_timeout_wall_s", heartbeat)
        if not isinstance(self.may_preempt, bool):
            raise ControlValidationError("session may_preempt must be boolean")

    @property
    def arbitration_key(self) -> tuple[int, int]:
        return (self.precedence_tier, -self.priority)


@dataclass(frozen=True, slots=True)
class AppliedTrackCommand:
    track_id: str
    resource: ActuatorResource
    controller: ControllerId
    command_space: CommandSpaceId
    axes: tuple[str, ...]
    values: tuple[float, ...]
    units: tuple[str, ...]
    frame: str | None
    dtype: str = "float64"

    def __post_init__(self) -> None:
        _identifier(self.track_id, "applied track ID")
        if isinstance(self.resource, tuple) and len(self.resource) == 2:
            object.__setattr__(self, "resource", ActuatorResource(*self.resource))
        if isinstance(self.controller, str):
            object.__setattr__(self, "controller", ControllerId(self.controller))
        if isinstance(self.command_space, str):
            object.__setattr__(self, "command_space", CommandSpaceId(self.command_space))
        if not isinstance(self.resource, ActuatorResource):
            raise ControlValidationError("applied command resource must be ActuatorResource")
        if not isinstance(self.controller, ControllerId) or not isinstance(self.command_space, CommandSpaceId):
            raise ControlValidationError("applied command controller and command space must be versioned identifiers")
        axes = _sequence(self.axes, "applied command axes")
        values = tuple(
            _finite(value, "applied command value") for value in _sequence(self.values, "applied command values")
        )
        units = _sequence(self.units, "applied command units")
        if not axes or any(not isinstance(axis, str) or not _ID.fullmatch(axis) for axis in axes):
            raise ControlValidationError("applied command axes must be non-empty stable identifiers")
        if len(set(axes)) != len(axes):
            raise ControlValidationError("applied command axes must be unique")
        if len(values) != len(axes) or len(units) != len(axes):
            raise ControlValidationError("applied command axes, values, and units must have identical lengths")
        if any(not isinstance(unit, str) or not _UNIT.fullmatch(unit) for unit in units):
            raise ControlValidationError("applied command units must be explicit unit identifiers")
        if self.frame is not None:
            _identifier(self.frame, "applied command frame")
        if self.dtype != "float64":
            raise ControlValidationError("applied command dtype must be explicitly 'float64'")
        object.__setattr__(self, "axes", axes)
        object.__setattr__(self, "values", values)
        object.__setattr__(self, "units", units)


@dataclass(frozen=True, slots=True)
class AppliedControlFrame:
    chunk_id: str
    session_id: str
    generation: int
    apply_tick: int
    apply_sim_time_s: float
    elapsed_s: float
    commands: tuple[AppliedTrackCommand, ...]

    def __post_init__(self) -> None:
        _identifier(self.chunk_id, "applied chunk ID")
        _identifier(self.session_id, "applied session ID")
        _integer(self.generation, "applied generation", minimum=1)
        _integer(self.apply_tick, "applied tick")
        object.__setattr__(
            self, "apply_sim_time_s", _finite(self.apply_sim_time_s, "applied simulation time", minimum=0.0)
        )
        object.__setattr__(self, "elapsed_s", _finite(self.elapsed_s, "applied elapsed time", minimum=0.0))
        commands = _sequence(self.commands, "applied frame commands")
        if not commands or any(not isinstance(command, AppliedTrackCommand) for command in commands):
            raise ControlValidationError("applied frame must contain commands")
        if len({command.track_id for command in commands}) != len(commands):
            raise ControlValidationError("applied frame command track IDs must be unique")
        if len({command.resource for command in commands}) != len(commands):
            raise ControlValidationError("applied frame command resources must be unique")
        object.__setattr__(self, "commands", commands)


@dataclass(frozen=True, slots=True)
class AppliedFrameRecord:
    apply_tick: int
    commit_tick: int
    apply_sim_time_s: float
    elapsed_s: float
    track_frame_indices: tuple[tuple[str, int], ...]

    def __post_init__(self) -> None:
        apply_tick = _integer(self.apply_tick, "frame record apply tick")
        commit_tick = _integer(self.commit_tick, "frame record commit tick")
        if commit_tick < apply_tick:
            raise ControlValidationError("frame record commit tick cannot precede apply tick")
        object.__setattr__(
            self, "apply_sim_time_s", _finite(self.apply_sim_time_s, "frame record simulation time", minimum=0.0)
        )
        object.__setattr__(self, "elapsed_s", _finite(self.elapsed_s, "frame record elapsed time", minimum=0.0))
        indices = _sequence(self.track_frame_indices, "frame record indices")
        normalized: list[tuple[str, int]] = []
        for item in indices:
            if not isinstance(item, tuple) or len(item) != 2:
                raise ControlValidationError("frame record indices must be (track_id, frame_index) pairs")
            track_id, frame_index = item
            normalized.append((_identifier(track_id, "frame record track ID"), _integer(frame_index, "frame index")))
        if len({track_id for track_id, _ in normalized}) != len(normalized):
            raise ControlValidationError("frame record track IDs must be unique")
        object.__setattr__(self, "track_frame_indices", tuple(normalized))


@dataclass(frozen=True, slots=True)
class ChunkResult:
    chunk_id: str
    session_id: str
    status: ChunkStatus
    accepted_sequence: int | None
    accepted_tick: int | None
    started_tick: int | None
    finished_tick: int | None
    planned_frames: int
    applied_batches: int
    applied_frames: int
    track_results: tuple[TrackResult, ...]
    final_observation: ControlObservationRef | None
    reason_code: str | None = None
    diagnostics: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _identifier(self.chunk_id, "result chunk ID")
        _identifier(self.session_id, "result session ID")
        status = _enum(self.status, ChunkStatus, "chunk result status")
        object.__setattr__(self, "status", status)
        if status not in _TERMINAL_CHUNK_STATUSES:
            raise ControlValidationError("ChunkResult requires a terminal status")
        accepted_sequence = _optional_integer(self.accepted_sequence, "accepted sequence", minimum=1)
        accepted_tick = _optional_integer(self.accepted_tick, "accepted tick")
        started_tick = _optional_integer(self.started_tick, "started tick")
        finished_tick = _optional_integer(self.finished_tick, "finished tick")
        if (accepted_sequence is None) != (accepted_tick is None):
            raise ControlValidationError("chunk result acceptance sequence and tick must both be present or absent")
        if accepted_tick is None and (started_tick is not None or finished_tick is not None):
            raise ControlValidationError("an unaccepted chunk result cannot have lifecycle ticks")
        if accepted_tick is not None and started_tick is not None and started_tick < accepted_tick:
            raise ControlValidationError("chunk result start tick cannot precede acceptance")
        if finished_tick is not None:
            reference_tick = started_tick if started_tick is not None else accepted_tick
            if reference_tick is not None and finished_tick < reference_tick:
                raise ControlValidationError("chunk result finish tick is out of order")
        planned_frames = _integer(self.planned_frames, "planned frame count", minimum=1)
        _integer(self.applied_batches, "applied batch count")
        applied_frames = _integer(self.applied_frames, "applied frame count")
        if applied_frames > planned_frames:
            raise ControlValidationError("applied frame count cannot exceed planned frame count")
        track_results = _sequence(self.track_results, "chunk track results")
        if not track_results or any(not isinstance(result, TrackResult) for result in track_results):
            raise ControlValidationError("chunk track results must contain TrackResult values")
        if len({result.track_id for result in track_results}) != len(track_results):
            raise ControlValidationError("chunk track results must have unique track IDs")
        if sum(result.planned_frames for result in track_results) != planned_frames:
            raise ControlValidationError("chunk planned frame count differs from track results")
        if sum(result.applied_frames for result in track_results) != applied_frames:
            raise ControlValidationError("chunk applied frame count differs from track results")
        if self.final_observation is not None and not isinstance(self.final_observation, ControlObservationRef):
            raise ControlValidationError("final observation must be ControlObservationRef or None")
        if self.reason_code is not None:
            _identifier(self.reason_code, "chunk result reason code")
        object.__setattr__(self, "track_results", track_results)
        frozen = _freeze_json(self.diagnostics)
        assert isinstance(frozen, Mapping)
        object.__setattr__(self, "diagnostics", frozen)


@dataclass(frozen=True, slots=True)
class ControlCompletionBoundaryReceipt:
    """Proof that admitted control reached one complete terminal boundary.

    Construction happens only on Runtime authority after every affected
    ``ChunkResult`` has been synchronously offered to ``control.audit``.  It is
    therefore a small coordination value, not a second control-event stream.
    """

    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    queued_cancelled: int
    active_cancelled: int
    held_resource_count: int
    terminal_result_count: int
    last_audit_sequence: int
    schema_version: str = CONTROL_COMPLETION_BOUNDARY_SCHEMA_VERSION

    def __post_init__(self) -> None:
        _identifier(self.run_id, "completion-boundary run ID")
        _integer(self.generation, "completion-boundary generation", minimum=1)
        _integer(self.sim_tick, "completion-boundary tick")
        object.__setattr__(
            self,
            "sim_time_s",
            _finite(self.sim_time_s, "completion-boundary simulation time", minimum=0.0),
        )
        queued = _integer(self.queued_cancelled, "completion-boundary queued count")
        active = _integer(self.active_cancelled, "completion-boundary active count")
        held = _integer(self.held_resource_count, "completion-boundary held-resource count")
        terminal = _integer(self.terminal_result_count, "completion-boundary terminal-result count")
        _integer(self.last_audit_sequence, "completion-boundary audit sequence")
        if terminal != queued + active:
            raise ControlValidationError(
                "completion-boundary terminal-result count must equal queued plus active cancellations"
            )
        if active == 0 and held != 0:
            raise ControlValidationError("a completion boundary without active chunks cannot hold resources")
        if self.schema_version != CONTROL_COMPLETION_BOUNDARY_SCHEMA_VERSION:
            raise ControlValidationError("unsupported control completion-boundary schema")


@dataclass(frozen=True, slots=True)
class ControlEvent:
    sequence: int
    kind: ControlEventKind
    generation: int
    sim_tick: int
    sim_time_s: float
    received_monotonic_ns: int
    session_id: str | None = None
    chunk_id: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", _enum(self.kind, ControlEventKind, "control event kind"))
        _integer(self.sequence, "control event sequence", minimum=1)
        _integer(self.generation, "control event generation", minimum=1)
        _integer(self.sim_tick, "control event simulation tick")
        object.__setattr__(self, "sim_time_s", _finite(self.sim_time_s, "control event simulation time", minimum=0.0))
        _integer(self.received_monotonic_ns, "control event server receive timestamp", minimum=1)
        if self.session_id is not None:
            _identifier(self.session_id, "control event session ID")
        if self.chunk_id is not None:
            _identifier(self.chunk_id, "control event chunk ID")
        frozen = _freeze_json(self.details)
        assert isinstance(frozen, Mapping)
        object.__setattr__(self, "details", frozen)


@dataclass(frozen=True, slots=True)
class ControlLease:
    lease_id: str
    session_id: str
    chunk_id: str
    resources: ResourceSet
    generation: int
    status: LeaseStatus
    event_sequence: int
    acquired_tick: int | None
    ended_tick: int | None
    expires_monotonic_ns: int | None
    precedence_tier: int
    priority: int

    def __post_init__(self) -> None:
        _identifier(self.lease_id, "lease ID")
        _identifier(self.session_id, "lease session ID")
        _identifier(self.chunk_id, "lease chunk ID")
        if not isinstance(self.resources, ResourceSet):
            raise ControlValidationError("lease resources must be ResourceSet")
        if not isinstance(self.generation, int) or isinstance(self.generation, bool) or self.generation <= 0:
            raise ControlValidationError("lease generation must be positive")
        object.__setattr__(self, "status", _enum(self.status, LeaseStatus, "lease status"))
        if (
            not isinstance(self.event_sequence, int)
            or isinstance(self.event_sequence, bool)
            or self.event_sequence <= 0
        ):
            raise ControlValidationError("lease event sequence must be positive")
        for name, value in (("acquired_tick", self.acquired_tick), ("ended_tick", self.ended_tick)):
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
                raise ControlValidationError(f"lease {name} must be non-negative or None")
        if self.status is LeaseStatus.REQUESTED and (self.acquired_tick is not None or self.ended_tick is not None):
            raise ControlValidationError("requested lease cannot have acquisition or end tick")
        if self.status is LeaseStatus.GRANTED and (self.acquired_tick is None or self.ended_tick is not None):
            raise ControlValidationError("granted lease requires acquisition tick and no end tick")
        if self.status not in {LeaseStatus.REQUESTED, LeaseStatus.GRANTED} and (
            self.acquired_tick is None or self.ended_tick is None or self.ended_tick < self.acquired_tick
        ):
            raise ControlValidationError("terminal lease requires ordered acquisition and end ticks")
        if self.expires_monotonic_ns is not None and (
            not isinstance(self.expires_monotonic_ns, int)
            or isinstance(self.expires_monotonic_ns, bool)
            or self.expires_monotonic_ns <= 0
        ):
            raise ControlValidationError("lease monotonic expiry must be positive or None")
        if (
            not isinstance(self.precedence_tier, int)
            or isinstance(self.precedence_tier, bool)
            or self.precedence_tier < 0
            or not isinstance(self.priority, int)
            or isinstance(self.priority, bool)
        ):
            raise ControlValidationError("lease precedence and priority are invalid")


@runtime_checkable
class AuthorityActuationPort(Protocol):
    """Narrow authority-thread port injected only at trusted core construction."""

    def apply_control(self, frame: AppliedControlFrame) -> None: ...

    def apply_terminal(self, resources: ResourceSet, policy: TerminalPolicy) -> None: ...

    def controller_converged(self, controller: ControllerId, resource: ActuatorResource) -> bool: ...


@dataclass(frozen=True, slots=True)
class TrackResult:
    track_id: str
    planned_frames: int
    applied_frames: int
    applied_batches: int
    final_frame_index: int | None

    def __post_init__(self) -> None:
        _identifier(self.track_id, "track result ID")
        counts = (self.planned_frames, self.applied_frames, self.applied_batches)
        if any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for value in counts):
            raise ControlValidationError("track result counts must be non-negative integers")
        if self.applied_frames > self.planned_frames:
            raise ControlValidationError("applied track frames cannot exceed planned frames")
        if self.final_frame_index is not None and (
            not isinstance(self.final_frame_index, int)
            or isinstance(self.final_frame_index, bool)
            or self.final_frame_index < 0
        ):
            raise ControlValidationError("final frame index must be non-negative or None")
        if self.applied_frames == 0 and self.final_frame_index is not None:
            raise ControlValidationError("unapplied track cannot have a final frame index")
        if self.applied_frames > 0 and self.final_frame_index is None:
            raise ControlValidationError("applied track requires a final frame index")
        if self.final_frame_index is not None and self.final_frame_index >= self.planned_frames:
            raise ControlValidationError("final frame index must be within the planned track")


@dataclass(frozen=True, slots=True)
class ControlLimits:
    max_tracks_per_chunk: int = 16
    max_frames_per_track: int = 4096
    max_total_frames: int = 16384
    max_duration_s: float = 300.0
    max_serialized_bytes: int = 16 * 1024 * 1024
    max_axes_per_frame: int = 256
    max_string_bytes: int = 4096
    max_metadata_depth: int = 8
    max_metadata_entries: int = 4096
    max_metadata_bytes: int = 1 * 1024 * 1024

    def __post_init__(self) -> None:
        integers = (
            self.max_tracks_per_chunk,
            self.max_frames_per_track,
            self.max_total_frames,
            self.max_serialized_bytes,
            self.max_axes_per_frame,
            self.max_string_bytes,
            self.max_metadata_depth,
            self.max_metadata_entries,
            self.max_metadata_bytes,
        )
        if any(not isinstance(value, int) or isinstance(value, bool) or value <= 0 for value in integers):
            raise ControlValidationError("control count and byte limits must be positive integers")
        object.__setattr__(self, "max_duration_s", _finite(self.max_duration_s, "max_duration_s", minimum=0.0))
        if self.max_duration_s <= 0.0:
            raise ControlValidationError("max_duration_s must be positive")


@dataclass(frozen=True, slots=True)
class EmbeddedBaseJointCapability:
    """Manifest-locked physical realization of planner SE(2) base axes."""

    declaration_id: str
    physical_joint_names: tuple[str, str, str]
    units: tuple[str, str, str]
    supported_models: tuple[str, ...]
    controller: ControllerId

    def __post_init__(self) -> None:
        _identifier(self.declaration_id, "embedded base declaration ID")
        names = _sequence(self.physical_joint_names, "embedded base physical joint names")
        if len(names) != 3 or len(set(names)) != 3:
            raise ControlValidationError("embedded base capability requires three unique physical joint names")
        for name in names:
            _identifier(name, "embedded base physical joint name")
        units = _sequence(self.units, "embedded base units")
        if units != ("m", "m", "rad"):
            raise ControlValidationError("embedded base x/y/yaw units must be exactly (m, m, rad)")
        models = _sequence(self.supported_models, "embedded base supported models")
        allowed_models = frozenset({"ackermann", "differential_drive", "holonomic"})
        if (
            not models
            or any(type(model) is not str or model not in allowed_models for model in models)
            or len(set(models)) != len(models)
            or models != tuple(sorted(models))
        ):
            raise ControlValidationError("embedded base supported models must be canonical known model names")
        controller = ControllerId(self.controller) if isinstance(self.controller, str) else self.controller
        if not isinstance(controller, ControllerId):
            raise ControlValidationError("embedded base capability requires a controller ID")
        object.__setattr__(self, "physical_joint_names", names)
        object.__setattr__(self, "units", units)
        object.__setattr__(self, "supported_models", models)
        object.__setattr__(self, "controller", controller)


@dataclass(frozen=True, slots=True)
class ResourceCapability:
    resource: ActuatorResource
    command_spaces: frozenset[CommandSpaceId]
    controllers: frozenset[ControllerId]
    max_command_rate_hz: float
    axis_units: Mapping[CommandSpaceId, Mapping[str, frozenset[str]]] = field(default_factory=dict)
    ordered_axes: Mapping[CommandSpaceId, tuple[str, ...]] = field(default_factory=dict)
    allowed_frames: Mapping[CommandSpaceId, tuple[str, ...]] = field(default_factory=dict)
    default_frames: Mapping[CommandSpaceId, str] = field(default_factory=dict)
    embedded_base_joints: EmbeddedBaseJointCapability | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.resource, ActuatorResource):
            raise ControlValidationError("resource capability requires ActuatorResource")
        spaces = frozenset(
            CommandSpaceId(item) if isinstance(item, str) else item
            for item in _sequence(self.command_spaces, "resource capability command spaces")
        )
        controllers = frozenset(
            ControllerId(item) if isinstance(item, str) else item
            for item in _sequence(self.controllers, "resource capability controllers")
        )
        if (
            not spaces
            or not controllers
            or any(not isinstance(item, CommandSpaceId) for item in spaces)
            or any(not isinstance(item, ControllerId) for item in controllers)
        ):
            raise ControlValidationError("resource capability needs command spaces and controllers")
        if not isinstance(self.axis_units, Mapping):
            raise ControlValidationError("resource capability axis units must be a mapping")
        maximum_rate = _finite(
            self.max_command_rate_hz,
            "resource capability maximum command rate",
            minimum=0.0,
        )
        if maximum_rate <= 0.0:
            raise ControlValidationError("resource capability maximum command rate must be positive")
        normalized_units: dict[CommandSpaceId, Mapping[str, frozenset[str]]] = {}
        for raw_space, raw_axes in self.axis_units.items():
            space = CommandSpaceId(raw_space) if isinstance(raw_space, str) else raw_space
            if not isinstance(space, CommandSpaceId) or space not in spaces:
                raise ControlValidationError("resource capability axis units must reference supported command spaces")
            if not isinstance(raw_axes, Mapping) or not raw_axes:
                raise ControlValidationError("resource capability command-space axis units must be a non-empty mapping")
            command_units: dict[str, frozenset[str]] = {}
            for axis, units in raw_axes.items():
                _identifier(axis, "capability axis")
                unit_set = frozenset(_sequence(units, "capability axis units"))
                if not unit_set or any(not isinstance(unit, str) or not _UNIT.fullmatch(unit) for unit in unit_set):
                    raise ControlValidationError("capability axis units must be non-empty unit identifiers")
                command_units[axis] = unit_set
            normalized_units[space] = MappingProxyType(command_units)

        if not isinstance(self.ordered_axes, Mapping):
            raise ControlValidationError("resource capability ordered axes must be a command-space mapping")
        authored_order: dict[CommandSpaceId, tuple[str, ...]] = {}
        for raw_space, raw_order in self.ordered_axes.items():
            space = CommandSpaceId(raw_space) if isinstance(raw_space, str) else raw_space
            if not isinstance(space, CommandSpaceId) or space not in normalized_units:
                raise ControlValidationError(
                    "resource capability ordered axes must reference command spaces with axis units"
                )
            axes = _sequence(raw_order, "resource capability ordered axes")
            if any(not isinstance(axis, str) for axis in axes):
                raise ControlValidationError("resource capability ordered axes must be stable identifiers")
            for axis in axes:
                _identifier(axis, "capability ordered axis")
            if len(set(axes)) != len(axes):
                raise ControlValidationError("resource capability ordered axes must be unique")
            if set(axes) != set(normalized_units[space]):
                raise ControlValidationError("resource capability ordered axes must cover axis units exactly")
            authored_order[space] = axes
        missing_orders = tuple(sorted(set(normalized_units) - set(authored_order)))
        if missing_orders:
            joined = ", ".join(str(space) for space in missing_orders)
            raise ControlValidationError(
                f"resource capability requires explicit ordered axes for every axis-unit command space: {joined}"
            )
        normalized_ordered_axes = authored_order

        if not isinstance(self.allowed_frames, Mapping) or not isinstance(self.default_frames, Mapping):
            raise ControlValidationError("resource capability frame declarations must be mappings")
        normalized_allowed_frames: dict[CommandSpaceId, tuple[str, ...]] = {}
        for raw_space, raw_frames in self.allowed_frames.items():
            space = CommandSpaceId(raw_space) if isinstance(raw_space, str) else raw_space
            if not isinstance(space, CommandSpaceId) or space not in spaces:
                raise ControlValidationError(
                    "resource capability allowed frames must reference supported command spaces"
                )
            frames = _sequence(raw_frames, "resource capability allowed frames")
            if any(not isinstance(frame, str) for frame in frames):
                raise ControlValidationError("resource capability allowed frames must be stable identifiers")
            for frame in frames:
                _identifier(frame, "capability allowed frame")
            if len(set(frames)) != len(frames):
                raise ControlValidationError("resource capability allowed frames must be unique")
            normalized_allowed_frames[space] = tuple(sorted(frames))

        normalized_default_frames: dict[CommandSpaceId, str] = {}
        for raw_space, frame in self.default_frames.items():
            space = CommandSpaceId(raw_space) if isinstance(raw_space, str) else raw_space
            if not isinstance(space, CommandSpaceId) or space not in spaces:
                raise ControlValidationError(
                    "resource capability default frames must reference supported command spaces"
                )
            _identifier(frame, "capability default frame")
            allowed = normalized_allowed_frames.get(space)
            if allowed is None or frame not in allowed:
                raise ControlValidationError(
                    "resource capability default frame must belong to its declared allowed frames"
                )
            normalized_default_frames[space] = frame
        embedded = self.embedded_base_joints
        if embedded is not None:
            if not isinstance(embedded, EmbeddedBaseJointCapability):
                raise ControlValidationError("embedded base declaration must be a typed capability")
            trajectory_space = CommandSpaceId("joint.trajectory_point@1")
            if trajectory_space not in spaces or embedded.controller not in controllers:
                raise ControlValidationError(
                    "embedded base declaration requires its trajectory command space and controller"
                )
            if normalized_ordered_axes.get(trajectory_space) != embedded.physical_joint_names:
                raise ControlValidationError(
                    "embedded base declaration must exactly match the trajectory resource axes"
                )
            trajectory_units = normalized_units.get(trajectory_space)
            if trajectory_units is None or any(
                trajectory_units[name] != frozenset({unit})
                for name, unit in zip(embedded.physical_joint_names, embedded.units, strict=True)
            ):
                raise ControlValidationError(
                    "embedded base declaration must exactly match the trajectory resource units"
                )
        object.__setattr__(self, "command_spaces", spaces)
        object.__setattr__(self, "controllers", controllers)
        object.__setattr__(self, "max_command_rate_hz", maximum_rate)
        object.__setattr__(self, "axis_units", MappingProxyType(normalized_units))
        object.__setattr__(self, "ordered_axes", MappingProxyType(normalized_ordered_axes))
        object.__setattr__(self, "allowed_frames", MappingProxyType(normalized_allowed_frames))
        object.__setattr__(self, "default_frames", MappingProxyType(normalized_default_frames))


@runtime_checkable
class ControlCapabilityProvider(Protocol):
    """Plan-derived entity/resource/controller capabilities used at admission."""

    def resolve(self, resource: ActuatorResource) -> ResourceCapability: ...


def uniform_track(
    *,
    track_id: str,
    resource: ActuatorResource,
    controller: ControllerId | str,
    command_space: CommandSpaceId | str,
    values: tuple[tuple[float, ...], ...],
    axes: tuple[str, ...],
    units: tuple[str, ...],
    sample_period_s: float,
    frame: str | None = None,
    interpolation: InterpolationMode = InterpolationMode.ZERO_ORDER_HOLD,
) -> ControlTrack:
    """EasyAPI sugar that expands a uniform period to explicit frame times."""

    period = _finite(sample_period_s, "sample_period_s", minimum=0.0)
    if period <= 0.0:
        raise ControlValidationError("sample_period_s must be positive")
    return ControlTrack(
        track_id=track_id,
        resource=resource,
        controller=ControllerId(controller) if isinstance(controller, str) else controller,
        command_space=CommandSpaceId(command_space) if isinstance(command_space, str) else command_space,
        frames=tuple(
            ControlFrame(index * period, axes=axes, values=point, units=units, frame=frame)
            for index, point in enumerate(values)
        ),
        interpolation=interpolation,
    )


__all__ = (
    "CONTROL_COMPLETION_BOUNDARY_SCHEMA_VERSION",
    "ActuatorResource",
    "AppliedControlFrame",
    "AppliedFrameRecord",
    "AppliedTrackCommand",
    "AuthorityActuationPort",
    "ChunkExecutionPolicy",
    "ChunkResult",
    "ChunkStartMode",
    "ChunkStatus",
    "ChunkTiming",
    "CommandSpaceId",
    "CompletionPolicy",
    "ControlCapabilityProvider",
    "ControlChunk",
    "ControlCompletionBoundaryReceipt",
    "ControlContext",
    "ControlEvent",
    "ControlEventKind",
    "ControlFrame",
    "ControlLease",
    "ControlLimits",
    "ControlObservationRef",
    "ControlProvenance",
    "ControlTrack",
    "ControllerId",
    "EmbeddedBaseJointCapability",
    "IdlePolicy",
    "IdlePolicyKind",
    "InterpolationMode",
    "LatePolicy",
    "LeaseStatus",
    "PreemptionPolicy",
    "ResourceCapability",
    "ResourceGroupId",
    "ResourceSet",
    "SessionPolicy",
    "TerminalPolicy",
    "TrackResult",
    "WorldChangePolicy",
    "WorldDependencyProvider",
    "WorldDependencyStamp",
    "uniform_track",
)
