"""Compact particle-fluid emission audit and deterministic replay contracts."""

from __future__ import annotations

import asyncio
import math
import re
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import cast, final

from ._validation import normalize_timeout
from .errors import RuntimeInvariantError

FLUID_AUDIT_SERVICE_KEY = "fluid.audit"
FLUID_AUDIT_SERVICE_ID = "fastsim.fluid.audit@1"
FLUID_REPLAY_SERVICE_KEY = "fluid.replay"
FLUID_REPLAY_SERVICE_ID = "fastsim.fluid.replay@1"
FLUID_EMISSION_BATCH_SCHEMA_VERSION = "fastsim-fluid-emission-batch/1"
FLUID_AUDIT_SCHEMA_VERSION = "fastsim-fluid-audit/1"

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$")
_FLUID_ID = re.compile(r"^fluids\.[A-Za-z][A-Za-z0-9_-]{0,127}$")
_MAX_CAPACITY = 65_536
_MAX_ITEM_BYTES = 65_536


@dataclass(frozen=True, slots=True)
class FluidEmissionBatch:
    """Minimal deterministic inputs for one accepted native emission batch."""

    emitter_id: str
    fluid_id: str
    first_particle_index: int
    particle_count: int
    sequence_offset: int
    outlet_position_m: tuple[float, float, float]
    outlet_direction: tuple[float, float, float]
    inherited_velocity_m_s: tuple[float, float, float]
    rate_particles_s: float
    speed_m_s: float
    spread_radius_m: float
    spray_half_angle_rad: float
    seed: int
    gravity_m_s2: tuple[float, float, float]
    minimum_separation_m: float
    schema_version: str = field(default=FLUID_EMISSION_BATCH_SCHEMA_VERSION, init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "emitter_id", _identifier(self.emitter_id, "fluid batch emitter_id"))
        if type(self.fluid_id) is not str or _FLUID_ID.fullmatch(self.fluid_id) is None:
            raise ValueError("fluid batch fluid_id must be a canonical fluids.<name> identifier")
        _nonnegative_int(self.first_particle_index, "fluid batch first_particle_index")
        _positive_int(self.particle_count, "fluid batch particle_count")
        _nonnegative_int(self.sequence_offset, "fluid batch sequence_offset")
        object.__setattr__(
            self,
            "outlet_position_m",
            _vector3(self.outlet_position_m, "fluid batch outlet_position_m"),
        )
        object.__setattr__(
            self,
            "outlet_direction",
            _unit_vector3(self.outlet_direction, "fluid batch outlet_direction"),
        )
        object.__setattr__(
            self,
            "inherited_velocity_m_s",
            _vector3(self.inherited_velocity_m_s, "fluid batch inherited_velocity_m_s"),
        )
        object.__setattr__(
            self,
            "rate_particles_s",
            _positive_float(self.rate_particles_s, "fluid batch rate_particles_s"),
        )
        object.__setattr__(self, "speed_m_s", _nonnegative_float(self.speed_m_s, "fluid batch speed_m_s"))
        object.__setattr__(
            self,
            "spread_radius_m",
            _nonnegative_float(self.spread_radius_m, "fluid batch spread_radius_m"),
        )
        half_angle = _nonnegative_float(self.spray_half_angle_rad, "fluid batch spray_half_angle_rad")
        if half_angle > math.pi / 2.0:
            raise ValueError("fluid batch spray_half_angle_rad must be no greater than pi/2")
        object.__setattr__(self, "spray_half_angle_rad", half_angle)
        if type(self.seed) is not int:
            raise TypeError("fluid batch seed must be an exact integer")
        object.__setattr__(
            self,
            "gravity_m_s2",
            _vector3(self.gravity_m_s2, "fluid batch gravity_m_s2"),
        )
        object.__setattr__(
            self,
            "minimum_separation_m",
            _nonnegative_float(self.minimum_separation_m, "fluid batch minimum_separation_m"),
        )


@dataclass(frozen=True, slots=True)
class FluidAuditEnvelope:
    """One compact, immutable post-acceptance fluid emission record."""

    sequence: int
    record_sequence: int | None
    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    payload: FluidEmissionBatch
    estimated_size_bytes: int
    schema_version: str = field(default=FLUID_AUDIT_SCHEMA_VERSION, init=False)

    def __post_init__(self) -> None:
        _positive_int(self.sequence, "fluid audit sequence")
        if self.record_sequence is not None:
            _positive_int(self.record_sequence, "fluid audit record_sequence")
        object.__setattr__(self, "run_id", _identifier(self.run_id, "fluid audit run_id"))
        _positive_int(self.generation, "fluid audit generation")
        _positive_int(self.sim_tick, "fluid audit sim_tick")
        object.__setattr__(self, "sim_time_s", _nonnegative_float(self.sim_time_s, "fluid audit sim_time_s"))
        if type(self.payload) is not FluidEmissionBatch:
            raise TypeError("fluid audit payload must be an exact FluidEmissionBatch")
        size = _positive_int(self.estimated_size_bytes, "fluid audit estimated_size_bytes")
        if size > _MAX_ITEM_BYTES:
            raise ValueError(f"fluid audit item cannot exceed {_MAX_ITEM_BYTES} bytes")


class FluidAuditSubscription:
    """Bounded, lossless subscription used by a worker-side recorder."""

    __slots__ = ("_capacity", "_closed", "_condition", "_items", "_on_close")

    def __init__(self, capacity: int, on_close: Callable[[FluidAuditSubscription], None]) -> None:
        if type(capacity) is not int or not 1 <= capacity <= _MAX_CAPACITY:
            raise ValueError(f"fluid audit capacity must be an exact integer in [1, {_MAX_CAPACITY}]")
        self._capacity = capacity
        self._on_close = on_close
        self._items: deque[FluidAuditEnvelope] = deque()
        self._closed = False
        self._condition = threading.Condition()

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    @property
    def queued_items(self) -> int:
        with self._condition:
            return len(self._items)

    def get(self, timeout: float | None = None) -> FluidAuditEnvelope:
        wait_timeout = _timeout(timeout)
        with self._condition:
            ready = self._condition.wait_for(lambda: bool(self._items) or self._closed, wait_timeout)
            if not ready:
                raise TimeoutError("fluid audit subscription timed out")
            if self._items:
                return self._items.popleft()
            raise RuntimeError("fluid audit subscription is closed")

    async def get_async(self, timeout: float | None = None) -> FluidAuditEnvelope:
        return await asyncio.to_thread(self.get, timeout)

    def close(self) -> None:
        notify_owner = False
        with self._condition:
            if not self._closed:
                self._closed = True
                self._condition.notify_all()
                notify_owner = True
        if notify_owner:
            self._on_close(self)

    def _has_capacity(self) -> bool:
        with self._condition:
            return not self._closed and len(self._items) < self._capacity

    def _publish(self, envelope: FluidAuditEnvelope) -> bool:
        with self._condition:
            if self._closed:
                return False
            if len(self._items) >= self._capacity:
                raise RuntimeInvariantError("required fluid audit subscription overflowed")
            self._items.append(envelope)
            self._condition.notify()
            return True

    def _close_from_hub(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()


class FluidAuditHub:
    """History-free fanout that allocates only when a subscriber is active."""

    __slots__ = (
        "_allocator",
        "_closed",
        "_lock",
        "_publish_lock",
        "_run_id",
        "_sequence",
        "_subscriptions",
    )

    def __init__(self, run_id: str, *, record_sequence_allocator: Callable[[], int] | None = None) -> None:
        self._run_id = _identifier(run_id, "fluid audit hub run_id")
        if record_sequence_allocator is not None and not callable(record_sequence_allocator):
            raise TypeError("fluid audit record_sequence_allocator must be callable or None")
        self._allocator = record_sequence_allocator
        self._subscriptions: tuple[FluidAuditSubscription, ...] = ()
        self._sequence = 0
        self._closed = False
        self._lock = threading.Lock()
        self._publish_lock = threading.Lock()

    @property
    def has_subscribers(self) -> bool:
        return bool(self._subscriptions)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscriptions)

    @property
    def last_sequence(self) -> int:
        with self._publish_lock:
            return self._sequence

    def subscribe(self, capacity: int = 1024) -> FluidAuditSubscription:
        subscription = FluidAuditSubscription(capacity, self._remove)
        with self._lock:
            if self._closed:
                raise RuntimeError("fluid audit hub is closed")
            self._subscriptions = (*self._subscriptions, subscription)
        return subscription

    def publish(
        self,
        *,
        generation: int,
        sim_tick: int,
        sim_time_s: float,
        payload: FluidEmissionBatch,
    ) -> FluidAuditEnvelope | None:
        if not self._subscriptions:
            return None
        if type(payload) is not FluidEmissionBatch:
            raise TypeError("fluid audit publish payload must be an exact FluidEmissionBatch")
        with self._publish_lock:
            subscriptions = tuple(subscription for subscription in self._subscriptions if not subscription.closed)
            if not subscriptions:
                return None
            if any(not subscription._has_capacity() for subscription in subscriptions):
                raise RuntimeInvariantError("required fluid audit subscription overflowed")
            self._sequence += 1
            record_sequence = None
            if self._allocator is not None:
                record_sequence = _positive_int(
                    self._allocator(),
                    "fluid audit record sequence allocator result",
                )
            envelope = FluidAuditEnvelope(
                sequence=self._sequence,
                record_sequence=record_sequence,
                run_id=self._run_id,
                generation=generation,
                sim_tick=sim_tick,
                sim_time_s=sim_time_s,
                payload=payload,
                estimated_size_bytes=_estimated_batch_size(payload),
            )
            detached = tuple(subscription for subscription in subscriptions if not subscription._publish(envelope))
        if detached:
            self._remove_many(detached)
        return envelope

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            subscriptions, self._subscriptions = self._subscriptions, ()
        for subscription in subscriptions:
            subscription._close_from_hub()

    def _remove(self, subscription: FluidAuditSubscription) -> None:
        self._remove_many((subscription,))

    def _remove_many(self, subscriptions: tuple[FluidAuditSubscription, ...]) -> None:
        identities = {id(subscription) for subscription in subscriptions}
        with self._lock:
            self._subscriptions = tuple(
                subscription for subscription in self._subscriptions if id(subscription) not in identities
            )


@final
class FluidAuditService:
    """Public subscription-only facade for compact emission records."""

    __slots__ = ("__last_sequence", "__subscribe", "__subscriber_count")
    service_id = FLUID_AUDIT_SERVICE_ID

    def __init__(
        self,
        subscribe: Callable[[int], FluidAuditSubscription],
        subscriber_count: Callable[[], int],
        last_sequence: Callable[[], int],
    ) -> None:
        if not all(callable(port) for port in (subscribe, subscriber_count, last_sequence)):
            raise TypeError("fluid audit service requires callable ports")
        self.__subscribe = subscribe
        self.__subscriber_count = subscriber_count
        self.__last_sequence = last_sequence

    @property
    def subscriber_count(self) -> int:
        return self.__subscriber_count()

    @property
    def last_sequence(self) -> int:
        return self.__last_sequence()

    def subscribe(self, capacity: int = 1024) -> FluidAuditSubscription:
        return self.__subscribe(capacity)


@final
class FluidReplayService:
    """Startup-only admission port for one immutable replay schedule."""

    __slots__ = ("__load", "__loaded")
    service_id = FLUID_REPLAY_SERVICE_ID

    def __init__(
        self,
        load: Callable[[tuple[FluidAuditEnvelope, ...]], None],
        loaded: Callable[[], bool],
    ) -> None:
        if not callable(load) or not callable(loaded):
            raise TypeError("fluid replay service requires callable ports")
        self.__load = load
        self.__loaded = loaded

    @property
    def loaded(self) -> bool:
        return self.__loaded()

    def load(self, schedule: tuple[FluidAuditEnvelope, ...]) -> None:
        if type(schedule) is not tuple or any(type(item) is not FluidAuditEnvelope for item in schedule):
            raise TypeError("fluid replay schedule must be a tuple of exact FluidAuditEnvelope values")
        self.__load(schedule)


def _estimated_batch_size(payload: FluidEmissionBatch) -> int:
    string_bytes = len(payload.emitter_id.encode("utf-8")) + len(payload.fluid_id.encode("utf-8"))
    # Conservative fixed-width estimate for the envelope, tuple headers and
    # the 25 scalar numeric values. No serialization runs on authority.
    return 384 + string_bytes + 25 * 32


def _identifier(value: object, label: str) -> str:
    if type(value) is not str or _ID.fullmatch(value) is None:
        raise ValueError(f"{label} must be stable ASCII with at most 128 characters")
    return value


def _vector3(value: object, label: str) -> tuple[float, float, float]:
    if type(value) is not tuple or len(value) != 3:
        raise TypeError(f"{label} must be an exact three-value tuple")
    return tuple(_finite_float(item, label) for item in value)  # type: ignore[return-value]


def _unit_vector3(value: object, label: str) -> tuple[float, float, float]:
    vector = _vector3(value, label)
    norm = math.sqrt(sum(item * item for item in vector))
    if norm <= 1.0e-12 or abs(norm - 1.0) > 1.0e-5:
        raise ValueError(f"{label} must be a unit vector")
    return tuple(item / norm for item in vector)  # type: ignore[return-value]


def _finite_float(value: object, label: str) -> float:
    if type(value) not in {int, float}:
        raise TypeError(f"{label} values must be exact numbers")
    result = float(cast(int | float, value))
    if not math.isfinite(result):
        raise ValueError(f"{label} values must be finite")
    return result


def _positive_float(value: object, label: str) -> float:
    result = _finite_float(value, label)
    if result <= 0.0:
        raise ValueError(f"{label} must be positive")
    return result


def _nonnegative_float(value: object, label: str) -> float:
    result = _finite_float(value, label)
    if result < 0.0:
        raise ValueError(f"{label} must be non-negative")
    return result


def _positive_int(value: object, label: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{label} must be a positive exact integer")
    return value


def _nonnegative_int(value: object, label: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a non-negative exact integer")
    return value


def _timeout(value: float | None) -> float | None:
    if value is not None and type(value) not in {int, float}:
        raise TypeError("fluid audit timeout values must be exact numbers")
    return normalize_timeout(value, "fluid audit timeout")


__all__ = (
    "FLUID_AUDIT_SCHEMA_VERSION",
    "FLUID_AUDIT_SERVICE_ID",
    "FLUID_AUDIT_SERVICE_KEY",
    "FLUID_EMISSION_BATCH_SCHEMA_VERSION",
    "FLUID_REPLAY_SERVICE_ID",
    "FLUID_REPLAY_SERVICE_KEY",
    "FluidAuditEnvelope",
    "FluidAuditHub",
    "FluidAuditService",
    "FluidAuditSubscription",
    "FluidEmissionBatch",
    "FluidReplayService",
)
