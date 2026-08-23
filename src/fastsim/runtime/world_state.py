"""Atomic immutable world-state snapshots for the FastSim runtime."""

from __future__ import annotations

import math
import re
import threading
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType

from ._validation import (
    bounded_exception_text,
    canonical_float,
    canonical_int,
    canonical_string,
    normalize_primitive_numpy_dtype,
    normalize_timeout,
)
from .errors import (
    WorldStateHistoryUnavailableError,
    WorldStateMissingError,
    WorldStateSchemaError,
    WorldStateStaleError,
)
from .observations import Freshness, SubscriptionOverflowPolicy, freeze_observation_value

WORLD_STATE_SCHEMA_VERSION = "fastsim.world-state/1"
_PATH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
_FRAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$|^none$")
_FRAME_ROOTS = {"none", "world", "base", "tool", "sensor"}
_UNITS = {
    "dimensionless",
    "none",
    "m",
    "rad",
    "s",
    "m/s",
    "rad/s",
    "m/s^2",
    "rad/s^2",
    "N",
    "N*m",
    "kg",
    "Pa",
    "pixel",
}


def _canonical_world_string(value: object, label: str, *, allow_empty: bool = False) -> str:
    try:
        return canonical_string(value, label, allow_empty=allow_empty)
    except (TypeError, ValueError) as error:
        raise WorldStateSchemaError(bounded_exception_text(error)) from error


@dataclass(frozen=True, slots=True)
class WorldStateFieldSchema:
    path: str
    dtype: str
    shape: tuple[int, ...]
    unit: str
    frame: str
    provider: str
    provider_version: str
    schema_version: str = "1"
    max_age_ticks: int = 0

    def __post_init__(self) -> None:
        path = _canonical_world_string(self.path, "world-state path")
        if not _PATH.fullmatch(path):
            raise WorldStateSchemaError("world-state path must be a stable identifier")
        dtype_text = _canonical_world_string(self.dtype, f"world-state field {path!r} dtype")
        try:
            dtype = normalize_primitive_numpy_dtype(dtype_text, f"world-state field {path!r} dtype")
        except ValueError as error:
            raise WorldStateSchemaError(bounded_exception_text(error)) from error
        try:
            shape = tuple(canonical_int(size, "world-state shape size") for size in self.shape)
        except (TypeError, ValueError) as error:
            raise WorldStateSchemaError(f"world-state field {path!r} has an invalid shape") from error
        if any(size < 0 for size in shape):
            raise WorldStateSchemaError(f"world-state field {path!r} has an invalid shape")
        unit = _canonical_world_string(self.unit, f"world-state field {path!r} unit")
        frame = _canonical_world_string(self.frame, f"world-state field {path!r} frame")
        provider = _canonical_world_string(self.provider, f"world-state field {path!r} provider")
        provider_version = _canonical_world_string(
            self.provider_version,
            f"world-state field {path!r} provider_version",
        )
        schema_version = _canonical_world_string(
            self.schema_version,
            f"world-state field {path!r} schema_version",
        )
        if unit not in _UNITS:
            raise WorldStateSchemaError(f"world-state field {path!r} has unknown unit {unit!r}")
        if not _FRAME.fullmatch(frame) or (
            frame not in _FRAME_ROOTS and not any(separator in frame for separator in (".", "/", ":"))
        ):
            raise WorldStateSchemaError(f"world-state field {path!r} has invalid or unknown frame {frame!r}")
        try:
            max_age_ticks = canonical_int(self.max_age_ticks, "world-state max_age_ticks")
        except (TypeError, ValueError) as error:
            raise WorldStateSchemaError("world-state max_age_ticks must be non-negative") from error
        if max_age_ticks < 0:
            raise WorldStateSchemaError("world-state max_age_ticks must be non-negative")
        object.__setattr__(self, "path", path)
        object.__setattr__(self, "shape", shape)
        object.__setattr__(self, "dtype", dtype)
        object.__setattr__(self, "unit", unit)
        object.__setattr__(self, "frame", frame)
        object.__setattr__(self, "provider", provider)
        object.__setattr__(self, "provider_version", provider_version)
        object.__setattr__(self, "schema_version", schema_version)
        object.__setattr__(self, "max_age_ticks", max_age_ticks)


@dataclass(frozen=True, slots=True)
class WorldStateValue:
    schema: WorldStateFieldSchema
    value: object
    freshness: Freshness = Freshness.FRESH
    age_ticks: int = 0

    def __post_init__(self) -> None:
        _validate_value(self.schema, self.value)
        try:
            frozen = freeze_observation_value(self.value)
        except Exception as error:
            message = bounded_exception_text(error)
            raise WorldStateSchemaError(
                f"world-state path {self.schema.path!r} cannot be frozen: {message[:4096]}"
            ) from error
        object.__setattr__(self, "value", frozen)
        try:
            age_ticks = canonical_int(self.age_ticks, "world-state age_ticks")
        except (TypeError, ValueError) as error:
            raise WorldStateSchemaError("world-state age_ticks must be non-negative") from error
        if age_ticks < 0:
            raise WorldStateSchemaError("world-state age_ticks must be non-negative")
        object.__setattr__(self, "age_ticks", age_ticks)


@dataclass(frozen=True, slots=True)
class WorldStateSnapshot:
    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    sequence: int
    captured_monotonic_ns: int
    schema_version: str
    values: Mapping[str, WorldStateValue]

    def __post_init__(self) -> None:
        run_id = _canonical_world_string(self.run_id, "world-state snapshot run_id")
        schema_version = _canonical_world_string(
            self.schema_version,
            "world-state snapshot schema_version",
        )
        try:
            generation = canonical_int(self.generation, "world-state generation")
            sim_tick = canonical_int(self.sim_tick, "world-state sim_tick")
            sim_time_s = canonical_float(self.sim_time_s, "world-state sim_time_s")
            sequence = canonical_int(self.sequence, "world-state sequence")
            captured_monotonic_ns = canonical_int(
                self.captured_monotonic_ns,
                "world-state captured_monotonic_ns",
            )
        except (TypeError, ValueError) as error:
            raise WorldStateSchemaError("world-state envelope counters must be valid numbers") from error
        if generation <= 0 or sim_tick < 0 or sequence <= 0:
            raise WorldStateSchemaError("world-state envelope counters are invalid")
        if not math.isfinite(sim_time_s) or sim_time_s < 0 or captured_monotonic_ns <= 0:
            raise WorldStateSchemaError("world-state envelope timestamps are invalid")
        values = dict(self.values)
        for path, value in values.items():
            if type(path) is not str:
                raise WorldStateSchemaError("world-state snapshot mappings require exact builtin string keys")
            if path != value.schema.path:
                raise WorldStateSchemaError("world-state value path differs from its schema")
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "schema_version", schema_version)
        object.__setattr__(self, "generation", generation)
        object.__setattr__(self, "sim_tick", sim_tick)
        object.__setattr__(self, "sim_time_s", sim_time_s)
        object.__setattr__(self, "sequence", sequence)
        object.__setattr__(self, "captured_monotonic_ns", captured_monotonic_ns)
        object.__setattr__(self, "values", MappingProxyType(values))

    @property
    def tick(self) -> int:
        return self.sim_tick

    @property
    def sim_time_seconds(self) -> float:
        return self.sim_time_s


class WorldStateSubscription:
    def __init__(
        self,
        capacity: int,
        overflow: SubscriptionOverflowPolicy,
    ):
        if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity <= 0:
            raise ValueError("world-state subscription capacity must be positive")
        self._capacity = capacity
        self._overflow = overflow
        self._items: deque[WorldStateSnapshot] = deque()
        self._dropped = 0
        self._closed = False
        self._condition = threading.Condition()

    @property
    def dropped(self) -> int:
        with self._condition:
            return self._dropped

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    def _publish(self, snapshot: WorldStateSnapshot) -> bool:
        disconnect = False
        with self._condition:
            if self._closed:
                return False
            if len(self._items) >= self._capacity:
                self._dropped += 1
                if self._overflow is SubscriptionOverflowPolicy.DROP_NEWEST:
                    return True
                if self._overflow is SubscriptionOverflowPolicy.DISCONNECT:
                    self._items.clear()
                    self._closed = True
                    self._condition.notify_all()
                    disconnect = True
                else:
                    self._items.popleft()
            if not disconnect:
                self._items.append(snapshot)
                self._condition.notify()
        return not disconnect

    def get(self, timeout: float | None = None) -> WorldStateSnapshot:
        timeout = normalize_timeout(timeout, "world-state subscription timeout")
        with self._condition:
            available = self._condition.wait_for(lambda: bool(self._items) or self._closed, timeout)
            if not available:
                raise TimeoutError("world-state subscription timed out")
            if not self._items:
                raise RuntimeError("world-state subscription is closed")
            return self._items.popleft()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def __enter__(self) -> WorldStateSubscription:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class WorldStateHub:
    """Bounded multi-generation world-state store with atomic commits."""

    def __init__(self, history_capacity: int = 256, *, run_id: str = "standalone"):
        if not isinstance(history_capacity, int) or isinstance(history_capacity, bool) or history_capacity <= 0:
            raise ValueError("world-state history capacity must be positive")
        try:
            run_id = canonical_string(run_id, "world-state run_id")
        except (TypeError, ValueError) as error:
            raise ValueError("world-state run_id must be non-empty") from error
        self._capacity = history_capacity
        self._run_id = run_id
        self._generation = 0
        self._sequence = 0
        self._history: deque[WorldStateSnapshot] = deque(maxlen=history_capacity)
        self._by_tick: dict[tuple[int, int], WorldStateSnapshot] = {}
        self._latest: WorldStateSnapshot | None = None
        self._subscriptions: set[WorldStateSubscription] = set()
        self._closed = False
        self._lock = threading.RLock()

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def begin_generation(self, generation: int) -> None:
        try:
            generation = canonical_int(generation, "world-state generation")
        except (TypeError, ValueError) as error:
            raise ValueError("world-state generation must increase monotonically") from error
        with self._lock:
            if generation <= self._generation:
                raise ValueError("world-state generation must increase monotonically")
            self._generation = generation
            self._latest = None

    def commit(
        self,
        *,
        generation: int,
        sim_tick: int,
        sim_time_s: float,
        values: Mapping[str, WorldStateValue],
        captured_monotonic_ns: int | None = None,
    ) -> WorldStateSnapshot:
        try:
            generation = canonical_int(generation, "world-state generation")
            sim_tick = canonical_int(sim_tick, "world-state sim_tick")
            sim_time_s = canonical_float(sim_time_s, "world-state simulation time")
            captured = (
                time.monotonic_ns()
                if captured_monotonic_ns is None
                else canonical_int(captured_monotonic_ns, "world-state captured_monotonic_ns")
            )
        except (TypeError, ValueError) as error:
            raise WorldStateSchemaError("world-state commit envelope is invalid") from error
        if sim_tick < 0 or not math.isfinite(sim_time_s) or sim_time_s < 0.0 or captured <= 0:
            raise WorldStateSchemaError("world-state commit envelope is invalid")
        with self._lock:
            if self._closed:
                raise RuntimeError("world-state hub is closed")
            if generation != self._generation:
                raise ValueError("world-state commit generation differs from current generation")
            if self._latest is not None and sim_tick <= self._latest.sim_tick:
                raise ValueError("world-state tick must advance within a generation")
            sequence = self._sequence + 1
            snapshot = WorldStateSnapshot(
                run_id=self._run_id,
                generation=generation,
                sim_tick=sim_tick,
                sim_time_s=sim_time_s,
                sequence=sequence,
                captured_monotonic_ns=captured,
                schema_version=WORLD_STATE_SCHEMA_VERSION,
                values=values,
            )
            self._sequence = sequence
            if len(self._history) == self._history.maxlen:
                evicted = self._history[0]
                self._by_tick.pop((evicted.generation, evicted.sim_tick), None)
            self._history.append(snapshot)
            self._by_tick[(generation, sim_tick)] = snapshot
            self._latest = snapshot
            subscriptions = tuple(self._subscriptions)
        disconnected: list[WorldStateSubscription] = []
        for subscription in subscriptions:
            if not subscription._publish(snapshot):
                disconnected.append(subscription)
        if disconnected:
            with self._lock:
                self._subscriptions.difference_update(disconnected)
        return snapshot

    def latest_snapshot(self, *, generation: int | None = None) -> WorldStateSnapshot:
        with self._lock:
            requested = self._generation if generation is None else generation
            if self._latest is None or self._latest.generation != requested:
                raise WorldStateHistoryUnavailableError(f"no world-state snapshot for generation {requested}")
            return self._latest

    def snapshot(self, sim_tick: int, *, generation: int | None = None) -> WorldStateSnapshot:
        with self._lock:
            requested = self._generation if generation is None else generation
            snapshot = self._by_tick.get((requested, sim_tick))
            if snapshot is None:
                raise WorldStateHistoryUnavailableError(
                    f"world-state generation {requested} tick {sim_tick} is unavailable or evicted"
                )
            return snapshot

    def latest(
        self,
        path: str,
        *,
        generation: int | None = None,
        current_tick: int | None = None,
        max_age_ticks: int | None = None,
        allow_stale: bool = False,
    ) -> WorldStateValue:
        snapshot = self.latest_snapshot(generation=generation)
        value = snapshot.values.get(path)
        if value is None:
            available = ", ".join(sorted(snapshot.values)) or "<none>"
            raise WorldStateMissingError(f"world-state path {path!r} is missing; available: {available}")
        now = snapshot.sim_tick if current_tick is None else current_tick
        if now < snapshot.sim_tick:
            raise ValueError("current_tick cannot precede the world-state sample")
        age = now - snapshot.sim_tick
        limit = value.schema.max_age_ticks if max_age_ticks is None else max_age_ticks
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
            raise ValueError("max_age_ticks must be non-negative")
        if age > limit:
            stale = replace(value, freshness=Freshness.STALE, age_ticks=age)
            if not allow_stale:
                raise WorldStateStaleError(f"world-state path {path!r} is stale by {age} ticks (limit {limit})")
            return stale
        return replace(value, age_ticks=age)

    def subscribe(
        self,
        capacity: int = 16,
        overflow: SubscriptionOverflowPolicy = SubscriptionOverflowPolicy.DROP_OLDEST,
    ) -> WorldStateSubscription:
        subscription = WorldStateSubscription(capacity, overflow)
        with self._lock:
            if self._closed:
                raise RuntimeError("world-state hub is closed")
            self._subscriptions = {item for item in self._subscriptions if not item.closed}
            self._subscriptions.add(subscription)
        return subscription

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            subscriptions = tuple(self._subscriptions)
            self._subscriptions.clear()
        for subscription in subscriptions:
            subscription.close()


def _validate_value(schema: WorldStateFieldSchema, value: object) -> None:
    try:
        import numpy as np

        array = np.asarray(value)
    except Exception as error:
        message = bounded_exception_text(error)
        raise WorldStateSchemaError(
            f"world-state path {schema.path!r} cannot be converted: {message[:4096]}"
        ) from error
    try:
        dtype = normalize_primitive_numpy_dtype(array.dtype, f"world-state path {schema.path!r} value dtype")
    except ValueError as error:
        raise WorldStateSchemaError(bounded_exception_text(error)) from error
    shape = tuple(int(size) for size in array.shape)
    if shape != schema.shape or dtype != schema.dtype:
        raise WorldStateSchemaError(
            f"world-state path {schema.path!r} returned {shape}/{array.dtype}, expected {schema.shape}/{schema.dtype}"
        )
    if array.dtype.kind in "fc" and not bool(np.isfinite(array).all()):
        raise WorldStateSchemaError(f"world-state path {schema.path!r} contains non-finite values")
