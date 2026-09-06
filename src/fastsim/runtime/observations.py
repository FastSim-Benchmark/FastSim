"""Immutable, same-tick observation snapshots and bounded subscriptions."""

from __future__ import annotations

import math
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, fields, is_dataclass, replace
from enum import StrEnum
from fractions import Fraction
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from ._validation import (
    bounded_exception_text,
    bounded_type_name,
    canonical_float,
    canonical_int,
    canonical_string,
    normalize_primitive_numpy_dtype,
    normalize_timeout,
)
from .contracts import EntityId, ObservationKey
from .errors import (
    ObservationError,
    ObservationHistoryUnavailableError,
    ObservationMissingError,
    ObservationSchemaError,
    ObservationStaleError,
    RecordingHistoryUnavailableError,
)

OBSERVATION_SCHEMA_VERSION = "fastsim.observation/1"
OBSERVATION_BARRIER_SCHEMA_VERSION = "fastsim.observation-generation-barrier/v1"
OBSERVATION_CHANNEL_SCHEMA_VERSION = "fastsim.observation-channel-envelope/v2"
OBSERVATION_CHANNEL_BARRIER_SCHEMA_VERSION = "fastsim.observation-channel-generation-barrier/v2"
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


def _bounded_error_text(error: BaseException) -> str:
    """Render provider failures without trusting arbitrary ``__str__`` code."""

    return bounded_exception_text(error)


def _canonical_schema_string(value: object, label: str, *, allow_empty: bool = False) -> str:
    try:
        return canonical_string(value, label, allow_empty=allow_empty)
    except (TypeError, ValueError) as error:
        raise ObservationSchemaError(bounded_exception_text(error)) from error


class Freshness(StrEnum):
    FRESH = "fresh"
    STALE = "stale"
    MISSING = "missing"
    ERROR = "error"


class SubscriptionOverflowPolicy(StrEnum):
    DROP_OLDEST = "drop_oldest"
    DROP_NEWEST = "drop_newest"
    DISCONNECT = "disconnect"


class ProviderFailurePolicy(StrEnum):
    FAIL_RUNTIME = "fail_runtime"
    ISOLATE = "isolate"


@dataclass(frozen=True, slots=True)
class ObservationDescriptor:
    key: ObservationKey
    entity_id: EntityId
    schema: str
    shape: tuple[int, ...]
    dtype: str
    frame: str = "none"
    unit: str = "dimensionless"
    provider: str | None = None
    provider_version: str | None = None
    schema_version: str | None = None
    provenance: Mapping[str, Any] = field(default_factory=dict)
    required: bool = True
    failure_policy: ProviderFailurePolicy = ProviderFailurePolicy.FAIL_RUNTIME
    max_age_ticks: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.key, ObservationKey) or not isinstance(self.entity_id, EntityId):
            raise TypeError("descriptor key and entity_id require canonical value types")
        schema = _canonical_schema_string(self.schema, "observation schema")
        try:
            shape = tuple(canonical_int(size, "observation shape size") for size in self.shape)
        except (TypeError, ValueError) as error:
            raise ObservationSchemaError("observation shape must contain non-negative integers") from error
        if any(size < 0 for size in shape):
            raise ObservationSchemaError("observation shape must contain non-negative integers")
        dtype_text = _canonical_schema_string(self.dtype, "observation dtype")
        try:
            dtype = normalize_primitive_numpy_dtype(dtype_text, "observation dtype")
        except ValueError as error:
            raise ObservationSchemaError(bounded_exception_text(error)) from error
        frame = _canonical_schema_string(self.frame, "observation frame")
        unit = _canonical_schema_string(self.unit, "observation unit")
        _validate_frame(frame)
        if unit not in _UNITS:
            raise ObservationSchemaError(f"observation unit {unit!r} is unknown")
        provider = (
            self.key.value if self.provider is None else _canonical_schema_string(self.provider, "observation provider")
        )
        provider_version = _canonical_schema_string(
            self.provenance.get("provider_version", "1") if self.provider_version is None else self.provider_version,
            "observation provider_version",
        )
        schema_version = _canonical_schema_string(
            (schema.rsplit("@", 1)[1] if "@" in schema else "1")
            if self.schema_version is None
            else self.schema_version,
            "observation schema_version",
        )
        try:
            max_age_ticks = canonical_int(self.max_age_ticks, "observation max_age_ticks")
        except (TypeError, ValueError) as error:
            raise ObservationSchemaError("max_age_ticks must be a non-negative integer") from error
        if max_age_ticks < 0:
            raise ObservationSchemaError("max_age_ticks must be a non-negative integer")
        if not isinstance(self.failure_policy, ProviderFailurePolicy):
            raise ObservationSchemaError("failure_policy must be ProviderFailurePolicy")
        object.__setattr__(self, "shape", shape)
        object.__setattr__(self, "schema", schema)
        object.__setattr__(self, "dtype", dtype)
        object.__setattr__(self, "frame", frame)
        object.__setattr__(self, "unit", unit)
        object.__setattr__(self, "provider", provider)
        object.__setattr__(self, "provider_version", provider_version)
        object.__setattr__(self, "schema_version", schema_version)
        object.__setattr__(self, "max_age_ticks", max_age_ticks)
        object.__setattr__(self, "provenance", _freeze_mapping(self.provenance))


@dataclass(frozen=True, slots=True)
class ProviderLifecycleContext:
    run_id: str
    generation: int
    seed: int


@dataclass(frozen=True, slots=True)
class ObservationContext:
    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    sequence: int
    captured_monotonic_ns: int
    schema_version: str
    source: ObservationReadPort

    @property
    def tick(self) -> int:
        return self.sim_tick

    @property
    def sim_time_seconds(self) -> float:
        return self.sim_time_s

    @property
    def wall_time_seconds(self) -> float:
        return self.captured_monotonic_ns / 1_000_000_000


@runtime_checkable
class ObservationProvider(Protocol):
    @property
    def descriptor(self) -> ObservationDescriptor: ...

    def sample(self, context: ObservationContext) -> object: ...


@dataclass(frozen=True, slots=True)
class _RegisteredProvider:
    provider: ObservationProvider
    descriptor: ObservationDescriptor
    sample_provenance: Mapping[str, Any]


class ObservationReadPort:
    """Capability-limited backend facade exposed to providers."""

    __slots__ = ("__read",)

    def __init__(self, reader: Callable[[str, str], object]):
        self.__read = reader

    def read(self, entity_id: EntityId | str, provider_key: ObservationKey | str) -> object:
        entity = entity_id.value if isinstance(entity_id, EntityId) else entity_id
        key = provider_key.value if isinstance(provider_key, ObservationKey) else provider_key
        try:
            entity = canonical_string(entity, "observation read entity_id")
            key = canonical_string(key, "observation read provider_key")
        except (TypeError, ValueError) as error:
            raise TypeError("observation read requires string or canonical identifiers") from error
        return self.__read(entity, key)


class BackendObservationProvider:
    def __init__(self, descriptor: ObservationDescriptor):
        self._descriptor = descriptor

    @property
    def descriptor(self) -> ObservationDescriptor:
        return self._descriptor

    def sample(self, context: ObservationContext) -> object:
        return context.source.read(self.descriptor.entity_id, self.descriptor.key)


@dataclass(frozen=True, slots=True)
class ObservationSample:
    key: ObservationKey
    entity_id: EntityId
    value: object | None
    schema: str
    schema_version: str
    shape: tuple[int, ...]
    dtype: str
    frame: str
    unit: str
    provider: str
    provider_version: str
    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    sequence: int
    captured_monotonic_ns: int
    provenance: Mapping[str, Any]
    freshness: Freshness
    age_ticks: int = 0
    error_code: str | None = None
    error_message: str | None = None

    def __post_init__(self) -> None:
        run_id = _canonical_schema_string(self.run_id, "observation sample run_id")
        schema = _canonical_schema_string(self.schema, "observation sample schema")
        schema_version = _canonical_schema_string(
            self.schema_version,
            "observation sample schema_version",
        )
        frame = _canonical_schema_string(self.frame, "observation sample frame")
        unit = _canonical_schema_string(self.unit, "observation sample unit")
        provider = _canonical_schema_string(self.provider, "observation sample provider")
        provider_version = _canonical_schema_string(
            self.provider_version,
            "observation sample provider_version",
        )
        error_code = (
            None
            if self.error_code is None
            else _canonical_schema_string(self.error_code, "observation sample error_code", allow_empty=True)
        )
        error_message = (
            None
            if self.error_message is None
            else _canonical_schema_string(self.error_message, "observation sample error_message", allow_empty=True)
        )
        generation, sim_tick, sim_time_s, sequence, captured_monotonic_ns = _validate_envelope(
            run_id,
            self.generation,
            self.sim_tick,
            self.sim_time_s,
            self.sequence,
            self.captured_monotonic_ns,
        )
        try:
            age_ticks = canonical_int(self.age_ticks, "observation sample age_ticks")
        except (TypeError, ValueError) as error:
            raise ObservationSchemaError("observation sample age_ticks must be non-negative") from error
        if age_ticks < 0:
            raise ObservationSchemaError("observation sample age_ticks must be non-negative")
        dtype_text = _canonical_schema_string(self.dtype, "observation sample dtype")
        try:
            dtype = normalize_primitive_numpy_dtype(dtype_text, "observation sample dtype")
        except ValueError as error:
            raise ObservationSchemaError(bounded_exception_text(error)) from error
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "schema", schema)
        object.__setattr__(self, "schema_version", schema_version)
        object.__setattr__(self, "dtype", dtype)
        object.__setattr__(self, "frame", frame)
        object.__setattr__(self, "unit", unit)
        object.__setattr__(self, "provider", provider)
        object.__setattr__(self, "provider_version", provider_version)
        object.__setattr__(self, "error_code", error_code)
        object.__setattr__(self, "error_message", error_message)
        object.__setattr__(self, "generation", generation)
        object.__setattr__(self, "sim_tick", sim_tick)
        object.__setattr__(self, "sim_time_s", sim_time_s)
        object.__setattr__(self, "sequence", sequence)
        object.__setattr__(self, "captured_monotonic_ns", captured_monotonic_ns)
        object.__setattr__(self, "age_ticks", age_ticks)
        object.__setattr__(self, "value", freeze_observation_value(self.value))
        object.__setattr__(self, "provenance", _freeze_mapping(self.provenance))

    @property
    def tick(self) -> int:
        return self.sim_tick

    @property
    def sim_time_seconds(self) -> float:
        return self.sim_time_s

    @property
    def wall_time_seconds(self) -> float:
        return self.captured_monotonic_ns / 1_000_000_000


@dataclass(frozen=True, slots=True)
class ObservationSnapshot:
    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    sequence: int
    captured_monotonic_ns: int
    schema_version: str
    values: Mapping[str, ObservationSample]
    record_sequence: int | None = None

    def __post_init__(self) -> None:
        run_id = _canonical_schema_string(self.run_id, "observation snapshot run_id")
        schema_version = _canonical_schema_string(
            self.schema_version,
            "observation snapshot schema_version",
        )
        generation, sim_tick, sim_time_s, sequence, captured_monotonic_ns = _validate_envelope(
            run_id,
            self.generation,
            self.sim_tick,
            self.sim_time_s,
            self.sequence,
            self.captured_monotonic_ns,
        )
        record_sequence = _optional_record_sequence(
            self.record_sequence,
            "observation snapshot record_sequence",
        )
        values = dict(self.values)
        for key, sample in values.items():
            if type(key) is not str:
                raise ObservationSchemaError("observation snapshot mappings require exact builtin string keys")
            if key != sample.key.value:
                raise ObservationSchemaError("snapshot key does not match sample descriptor")
            envelope = (
                sample.run_id,
                sample.generation,
                sample.sim_tick,
                sample.sim_time_s,
                sample.sequence,
                sample.captured_monotonic_ns,
            )
            expected = (
                run_id,
                generation,
                sim_tick,
                sim_time_s,
                sequence,
                captured_monotonic_ns,
            )
            if envelope != expected:
                raise ObservationSchemaError("snapshot contains a cross-envelope sample")
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "schema_version", schema_version)
        object.__setattr__(self, "generation", generation)
        object.__setattr__(self, "sim_tick", sim_tick)
        object.__setattr__(self, "sim_time_s", sim_time_s)
        object.__setattr__(self, "sequence", sequence)
        object.__setattr__(self, "captured_monotonic_ns", captured_monotonic_ns)
        object.__setattr__(self, "record_sequence", record_sequence)
        object.__setattr__(self, "values", MappingProxyType(values))

    @property
    def tick(self) -> int:
        return self.sim_tick

    @property
    def sim_time_seconds(self) -> float:
        return self.sim_time_s

    @property
    def wall_time_seconds(self) -> float:
        return self.captured_monotonic_ns / 1_000_000_000


@dataclass(frozen=True, slots=True)
class ObservationGenerationBarrier:
    """Typed reset boundary in an observation subscription stream."""

    run_id: str
    previous_generation: int
    generation: int
    sequence: int
    captured_monotonic_ns: int
    schema_version: str = OBSERVATION_BARRIER_SCHEMA_VERSION
    event: str = "generation_barrier"
    record_sequence: int | None = None

    def __post_init__(self) -> None:
        run_id = _canonical_schema_string(self.run_id, "generation barrier run_id")
        schema_version = _canonical_schema_string(
            self.schema_version,
            "generation barrier schema_version",
        )
        event = _canonical_schema_string(self.event, "generation barrier event")
        try:
            previous_generation = canonical_int(self.previous_generation, "previous observation generation")
            generation = canonical_int(self.generation, "observation generation")
            sequence = canonical_int(self.sequence, "generation barrier sequence")
            captured_monotonic_ns = canonical_int(
                self.captured_monotonic_ns,
                "generation barrier timestamp",
            )
        except (TypeError, ValueError) as error:
            raise ObservationSchemaError("generation barrier counters must be integers") from error
        if previous_generation <= 0 or generation != previous_generation + 1:
            raise ObservationSchemaError("generation barrier generations must be consecutive")
        if sequence <= 0 or captured_monotonic_ns <= 0:
            raise ObservationSchemaError("generation barrier sequence/timestamp are invalid")
        if event != "generation_barrier":
            raise ObservationSchemaError("generation barrier event tag is invalid")
        record_sequence = _optional_record_sequence(
            self.record_sequence,
            "generation barrier record_sequence",
        )
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "schema_version", schema_version)
        object.__setattr__(self, "event", event)
        object.__setattr__(self, "previous_generation", previous_generation)
        object.__setattr__(self, "generation", generation)
        object.__setattr__(self, "sequence", sequence)
        object.__setattr__(self, "captured_monotonic_ns", captured_monotonic_ns)
        object.__setattr__(self, "record_sequence", record_sequence)


@dataclass(frozen=True, slots=True)
class ObservationChannelEnvelope:
    """One independently stamped channel sample from a committed simulation tick."""

    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    sequence: int
    channel_sequence: int
    captured_monotonic_ns: int
    sample: ObservationSample
    schema_version: str = OBSERVATION_CHANNEL_SCHEMA_VERSION
    record_sequence: int | None = None
    capture_sequence: int | None = None

    def __post_init__(self) -> None:
        run_id = _canonical_schema_string(self.run_id, "observation channel run_id")
        schema_version = _canonical_schema_string(
            self.schema_version,
            "observation channel schema_version",
        )
        generation, sim_tick, sim_time_s, sequence, captured_monotonic_ns = _validate_envelope(
            run_id,
            self.generation,
            self.sim_tick,
            self.sim_time_s,
            self.sequence,
            self.captured_monotonic_ns,
        )
        try:
            channel_sequence = canonical_int(self.channel_sequence, "observation channel sequence")
        except (TypeError, ValueError) as error:
            raise ObservationSchemaError("observation channel sequence must be a positive integer") from error
        if channel_sequence <= 0:
            raise ObservationSchemaError("observation channel sequence must be a positive integer")
        if not isinstance(self.sample, ObservationSample):
            raise ObservationSchemaError("observation channel envelope requires an ObservationSample")
        expected = (
            run_id,
            generation,
            sim_tick,
            sim_time_s,
            sequence,
            captured_monotonic_ns,
        )
        actual = (
            self.sample.run_id,
            self.sample.generation,
            self.sample.sim_tick,
            self.sample.sim_time_s,
            self.sample.sequence,
            self.sample.captured_monotonic_ns,
        )
        if actual != expected:
            raise ObservationSchemaError("observation channel envelope contains a cross-envelope sample")
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "generation", generation)
        object.__setattr__(self, "sim_tick", sim_tick)
        object.__setattr__(self, "sim_time_s", sim_time_s)
        object.__setattr__(self, "sequence", sequence)
        object.__setattr__(self, "channel_sequence", channel_sequence)
        object.__setattr__(self, "captured_monotonic_ns", captured_monotonic_ns)
        object.__setattr__(self, "schema_version", schema_version)
        object.__setattr__(
            self,
            "record_sequence",
            _optional_record_sequence(self.record_sequence, "observation channel record_sequence"),
        )
        object.__setattr__(
            self,
            "capture_sequence",
            _optional_record_sequence(self.capture_sequence, "observation channel capture_sequence"),
        )
        if (self.capture_sequence is None) != (self.record_sequence is None):
            raise ObservationSchemaError(
                "observation channel capture_sequence and record_sequence must be present together"
            )

    @property
    def key(self) -> ObservationKey:
        return self.sample.key


@dataclass(frozen=True, slots=True)
class ObservationChannelGenerationBarrier:
    """Typed reset boundary in the independently stamped channel stream."""

    run_id: str
    previous_generation: int
    generation: int
    channel_sequence: int
    captured_monotonic_ns: int
    schema_version: str = OBSERVATION_CHANNEL_BARRIER_SCHEMA_VERSION
    event: str = "generation_barrier"
    record_sequence: int | None = None
    capture_sequence: int | None = None

    def __post_init__(self) -> None:
        run_id = _canonical_schema_string(self.run_id, "channel generation barrier run_id")
        schema_version = _canonical_schema_string(
            self.schema_version,
            "channel generation barrier schema_version",
        )
        event = _canonical_schema_string(self.event, "channel generation barrier event")
        try:
            previous_generation = canonical_int(self.previous_generation, "previous observation generation")
            generation = canonical_int(self.generation, "observation generation")
            channel_sequence = canonical_int(self.channel_sequence, "channel generation barrier sequence")
            captured_monotonic_ns = canonical_int(
                self.captured_monotonic_ns,
                "channel generation barrier timestamp",
            )
        except (TypeError, ValueError) as error:
            raise ObservationSchemaError("channel generation barrier counters must be integers") from error
        if previous_generation <= 0 or generation != previous_generation + 1:
            raise ObservationSchemaError("channel generation barrier generations must be consecutive")
        if channel_sequence <= 0 or captured_monotonic_ns <= 0:
            raise ObservationSchemaError("channel generation barrier sequence/timestamp are invalid")
        if event != "generation_barrier":
            raise ObservationSchemaError("channel generation barrier event tag is invalid")
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "previous_generation", previous_generation)
        object.__setattr__(self, "generation", generation)
        object.__setattr__(self, "channel_sequence", channel_sequence)
        object.__setattr__(self, "captured_monotonic_ns", captured_monotonic_ns)
        object.__setattr__(self, "schema_version", schema_version)
        object.__setattr__(self, "event", event)
        object.__setattr__(
            self,
            "record_sequence",
            _optional_record_sequence(self.record_sequence, "channel generation barrier record_sequence"),
        )
        object.__setattr__(
            self,
            "capture_sequence",
            _optional_record_sequence(self.capture_sequence, "channel generation barrier capture_sequence"),
        )
        if (self.capture_sequence is None) != (self.record_sequence is None):
            raise ObservationSchemaError(
                "channel generation barrier capture_sequence and record_sequence must be present together"
            )


@dataclass(frozen=True, slots=True)
class ProviderFailure:
    key: ObservationKey
    required: bool
    failure_policy: ProviderFailurePolicy
    code: str
    message: str

    def __post_init__(self) -> None:
        if not isinstance(self.key, ObservationKey):
            raise ObservationSchemaError("provider failure key must be ObservationKey")
        object.__setattr__(self, "code", _canonical_schema_string(self.code, "provider failure code"))
        object.__setattr__(
            self,
            "message",
            _canonical_schema_string(self.message, "provider failure message", allow_empty=True),
        )


@dataclass(frozen=True, slots=True)
class CollectionResult:
    snapshot: ObservationSnapshot
    failures: tuple[ProviderFailure, ...]
    channels: tuple[ObservationChannelEnvelope, ...] = ()


ObservationStreamItem = ObservationGenerationBarrier | ObservationSnapshot
ObservationChannelStreamItem = ObservationChannelGenerationBarrier | ObservationChannelEnvelope


class ObservationSubscription:
    def __init__(
        self,
        capacity: int,
        overflow: SubscriptionOverflowPolicy,
        current_generation: int,
    ):
        if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity <= 0:
            raise ValueError("subscription capacity must be a positive integer")
        self._capacity = capacity
        self._overflow = overflow
        self._items: deque[ObservationStreamItem] = deque()
        # Generations are strictly monotonic and stream items are ordered.  A
        # single watermark therefore carries the same causality information as
        # retaining every barrier generation, without growing for the lifetime
        # of a long-running subscription.
        self._delivered_generation = current_generation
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

    def _publish(self, item: ObservationStreamItem) -> bool:
        disconnect = False
        with self._condition:
            if self._closed:
                return False
            if isinstance(item, ObservationSnapshot) and item.generation > 1:
                barrier_available = item.generation == self._delivered_generation or any(
                    isinstance(queued, ObservationGenerationBarrier) and queued.generation == item.generation
                    for queued in self._items
                )
                if not barrier_available:
                    self._dropped += 1
                    return True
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
                    if isinstance(item, ObservationSnapshot):
                        removable = next(
                            (
                                index
                                for index, queued in enumerate(self._items)
                                if isinstance(queued, ObservationSnapshot)
                            ),
                            None,
                        )
                        if removable is None:
                            return True
                        del self._items[removable]
                    else:
                        removed = self._items.popleft()
                        if isinstance(removed, ObservationGenerationBarrier):
                            while (
                                self._items
                                and isinstance(self._items[0], ObservationSnapshot)
                                and self._items[0].generation == removed.generation
                            ):
                                self._items.popleft()
                                self._dropped += 1
            if not disconnect:
                self._items.append(item)
                self._condition.notify()
        return not disconnect

    def _bootstrap(self, items: tuple[ObservationStreamItem, ...]) -> None:
        """Install one exact retained prefix before the subscription goes live."""

        with self._condition:
            if self._closed or self._items:
                raise RuntimeError("observation subscription cannot be bootstrapped")
            if len(items) > self._capacity:
                raise RecordingHistoryUnavailableError("observation replay exceeds subscription capacity")
            self._items.extend(items)
            if items:
                self._condition.notify_all()

    def get(self, timeout: float | None = None) -> ObservationStreamItem:
        timeout = normalize_timeout(timeout, "observation subscription timeout")
        with self._condition:
            available = self._condition.wait_for(lambda: bool(self._items) or self._closed, timeout)
            if not available:
                raise TimeoutError("observation subscription timed out")
            if not self._items:
                raise RuntimeError("observation subscription is closed")
            item = self._items.popleft()
            if isinstance(item, ObservationGenerationBarrier):
                self._delivered_generation = item.generation
            return item

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def __enter__(self) -> ObservationSubscription:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class ObservationChannelSubscription:
    """Bounded stream of independently stamped observation channels."""

    def __init__(
        self,
        capacity: int,
        overflow: SubscriptionOverflowPolicy,
        current_generation: int,
        filter_keys: frozenset[str] | None = None,
    ):
        if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity <= 0:
            raise ValueError("channel subscription capacity must be a positive integer")
        if type(overflow) is not SubscriptionOverflowPolicy:
            raise TypeError("channel subscription overflow must be SubscriptionOverflowPolicy")
        if filter_keys is not None and type(filter_keys) is not frozenset:
            raise TypeError("channel subscription filter_keys must be an exact frozenset or None")
        if filter_keys is not None and any(type(key) is not str or not key for key in filter_keys):
            raise TypeError("channel subscription filter_keys must contain exact non-empty strings")
        self._capacity = capacity
        self._overflow = overflow
        self._filter_keys = filter_keys
        self._items: deque[ObservationChannelStreamItem] = deque()
        self._delivered_generation = current_generation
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

    def _publish(self, item: ObservationChannelStreamItem) -> bool:
        if not self._accepts(item):
            return True
        disconnect = False
        with self._condition:
            if self._closed:
                return False
            if isinstance(item, ObservationChannelEnvelope) and item.generation > 1:
                barrier_available = item.generation == self._delivered_generation or any(
                    isinstance(queued, ObservationChannelGenerationBarrier) and queued.generation == item.generation
                    for queued in self._items
                )
                if not barrier_available:
                    self._dropped += 1
                    return True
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
                    if isinstance(item, ObservationChannelEnvelope):
                        removable = next(
                            (
                                index
                                for index, queued in enumerate(self._items)
                                if isinstance(queued, ObservationChannelEnvelope)
                            ),
                            None,
                        )
                        if removable is None:
                            return True
                        del self._items[removable]
                    else:
                        removed = self._items.popleft()
                        if isinstance(removed, ObservationChannelGenerationBarrier):
                            while (
                                self._items
                                and isinstance(self._items[0], ObservationChannelEnvelope)
                                and self._items[0].generation == removed.generation
                            ):
                                self._items.popleft()
                                self._dropped += 1
            if not disconnect:
                self._items.append(item)
                self._condition.notify()
        return not disconnect

    def _bootstrap(self, items: tuple[ObservationChannelStreamItem, ...]) -> None:
        accepted = tuple(item for item in items if self._accepts(item))
        with self._condition:
            if self._closed or self._items:
                raise RuntimeError("observation channel subscription cannot be bootstrapped")
            if len(accepted) > self._capacity:
                raise RecordingHistoryUnavailableError("observation channel replay exceeds subscription capacity")
            self._items.extend(accepted)
            if accepted:
                self._condition.notify_all()

    def _accepts(self, item: ObservationChannelStreamItem) -> bool:
        return (
            isinstance(item, ObservationChannelGenerationBarrier)
            or self._filter_keys is None
            or item.sample.key.value in self._filter_keys
        )

    def get(self, timeout: float | None = None) -> ObservationChannelStreamItem:
        timeout = normalize_timeout(timeout, "observation channel subscription timeout")
        with self._condition:
            available = self._condition.wait_for(lambda: bool(self._items) or self._closed, timeout)
            if not available:
                raise TimeoutError("observation channel subscription timed out")
            if not self._items:
                raise RuntimeError("observation channel subscription is closed")
            item = self._items.popleft()
            if isinstance(item, ObservationChannelGenerationBarrier):
                self._delivered_generation = item.generation
            return item

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def __enter__(self) -> ObservationChannelSubscription:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class ObservationHub:
    """Ordered providers, immutable snapshots, and typed generation queries."""

    def __init__(
        self,
        history_capacity: int = 256,
        *,
        run_id: str | None = None,
        record_sequence_allocator: Callable[[], int] | None = None,
        channel_record_sequence_allocator: Callable[[], int] | None = None,
        channel_capture_keys: Iterable[str] = (),
        physics_hz: float | None = None,
        sensor_hz: Mapping[str, float] | None = None,
        rate_policy: str = "exact",
        once_channels: Iterable[str] = (),
    ):
        if not isinstance(history_capacity, int) or isinstance(history_capacity, bool) or history_capacity <= 0:
            raise ValueError("observation history capacity must be a positive integer")
        if record_sequence_allocator is not None and not callable(record_sequence_allocator):
            raise TypeError("record_sequence_allocator must be callable or None")
        if channel_record_sequence_allocator is not None and not callable(channel_record_sequence_allocator):
            raise TypeError("channel_record_sequence_allocator must be callable or None")
        if record_sequence_allocator is not None and channel_record_sequence_allocator is not None:
            raise ValueError("snapshot and channel ordered capture modes are mutually exclusive")
        rates, physics_rate = _validate_sampling_rates(physics_hz, sensor_hz, rate_policy)
        capture_keys = _canonical_channel_set(channel_capture_keys, "channel_capture_keys")
        once = _canonical_channel_set(once_channels, "once_channels")
        if channel_record_sequence_allocator is not None and not capture_keys:
            raise ValueError("channel ordered capture requires at least one channel_capture_key")
        self._run_id = _canonical_schema_string(
            uuid.uuid4().hex if run_id is None else run_id,
            "observation hub run_id",
        )
        self._providers: dict[str, _RegisteredProvider] = {}
        self._history: deque[ObservationSnapshot] = deque(maxlen=history_capacity)
        self._by_tick: dict[tuple[int, int], ObservationSnapshot] = {}
        self._subscriptions: set[ObservationSubscription] = set()
        self._channel_subscriptions: set[ObservationChannelSubscription] = set()
        self._generation = 0
        self._sequence = 0
        self._latest: ObservationSnapshot | None = None
        self._latest_by_channel: dict[str, ObservationSample] = {}
        self._sealed = False
        self._prepared = False
        self._owned_providers: list[_RegisteredProvider] = []
        self._closed = False
        self._record_sequence_allocator = record_sequence_allocator
        self._channel_record_sequence_allocator = channel_record_sequence_allocator
        self._channel_capture_keys = capture_keys
        self._physics_hz = physics_rate
        self._sensor_hz = rates
        self._rate_policy = rate_policy
        self._once_channels = once
        self._channel_sequence = 0
        self._channel_capture_sequence = 0
        self._capture_history: deque[ObservationStreamItem] | None = (
            deque(maxlen=history_capacity) if record_sequence_allocator is not None else None
        )
        self._capture_history_evicted_record_sequence = 0
        self._channel_capture_history: deque[ObservationChannelStreamItem] | None = (
            deque(maxlen=history_capacity) if channel_record_sequence_allocator is not None else None
        )
        self._channel_capture_history_evicted_record_sequence = 0
        self._lock = threading.RLock()
        self._collection_lock = threading.Lock()

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def descriptors(self) -> tuple[ObservationDescriptor, ...]:
        with self._lock:
            return tuple(registration.descriptor for registration in self._providers.values())

    @property
    def recording_sequence(self) -> int:
        """Return the active ordered-observation lane's local terminal fence."""

        with self._lock:
            if self._channel_record_sequence_allocator is not None:
                return self._channel_capture_sequence
            if self._record_sequence_allocator is not None:
                return self._sequence
            return 0

    def register(self, provider: ObservationProvider) -> None:
        if not isinstance(provider, ObservationProvider):
            raise TypeError("provider does not implement ObservationProvider")
        descriptor = provider.descriptor
        if not isinstance(descriptor, ObservationDescriptor):
            raise TypeError("provider descriptor must be ObservationDescriptor")
        sample_provenance = dict(descriptor.provenance)
        sample_provenance.setdefault("provider_key", descriptor.key.value)
        sample_provenance.setdefault("entity_id", descriptor.entity_id.value)
        registration = _RegisteredProvider(provider, descriptor, MappingProxyType(sample_provenance))
        with self._lock:
            if self._sealed:
                raise RuntimeError("observation providers are sealed after runtime prepare")
            if descriptor.key.value in self._providers:
                raise ValueError(f"duplicate observation provider key: {descriptor.key.value}")
            self._providers[descriptor.key.value] = registration

    def seal(self) -> None:
        with self._lock:
            self._sealed = True

    def prepare(self, *, generation: int, seed: int) -> None:
        context = ProviderLifecycleContext(self._run_id, generation, seed)
        with self._lock:
            providers = tuple(self._providers.values())
            if self._prepared:
                raise RuntimeError("observation providers are already prepared")
        for registration in providers:
            provider = registration.provider
            # Entering prepare transfers partial-resource cleanup to the hub,
            # just as entering a runtime authority participant's prepare does.
            self._owned_providers.append(registration)
            try:
                method = getattr(provider, "prepare", None)
                if method is not None:
                    method(context)
            except Exception as error:
                message = _bounded_error_text(error)
                raise ObservationError(
                    f"observation provider {registration.descriptor.provider!r} prepare failed: {message}"
                ) from error
        with self._lock:
            self._prepared = True

    def reset(self, *, generation: int, seed: int) -> None:
        context = ProviderLifecycleContext(self._run_id, generation, seed)
        with self._lock:
            providers = tuple(self._providers.values())
        for registration in providers:
            try:
                method = getattr(registration.provider, "reset", None)
                if method is not None:
                    method(context)
            except Exception as error:
                message = _bounded_error_text(error)
                raise ObservationError(
                    f"observation provider {registration.descriptor.provider!r} reset failed: {message}"
                ) from error

    def begin_generation(self, generation: int) -> ObservationGenerationBarrier | None:
        try:
            generation = canonical_int(generation, "observation generation")
        except (TypeError, ValueError) as error:
            raise ValueError("generation must be a positive integer") from error
        if generation <= 0:
            raise ValueError("generation must be a positive integer")
        with self._collection_lock:
            with self._lock:
                if generation <= self._generation:
                    raise ValueError("observation generation must increase monotonically")
                previous = self._generation
                self._subscriptions = {subscription for subscription in self._subscriptions if not subscription.closed}
                subscriptions = tuple(self._subscriptions)
                self._channel_subscriptions = {
                    subscription for subscription in self._channel_subscriptions if not subscription.closed
                }
                channel_subscriptions = tuple(self._channel_subscriptions)
                barrier = None
                channel_barrier = None
                if previous > 0:
                    captured_monotonic_ns = time.monotonic_ns()
                    self._sequence += 1
                    barrier = ObservationGenerationBarrier(
                        run_id=self._run_id,
                        previous_generation=previous,
                        generation=generation,
                        sequence=self._sequence,
                        captured_monotonic_ns=captured_monotonic_ns,
                        record_sequence=(
                            None if self._record_sequence_allocator is None else self._record_sequence_allocator()
                        ),
                    )
                    self._append_capture_history_locked(barrier)
                    self._channel_sequence += 1
                    capture_sequence = None
                    channel_record_sequence = None
                    if self._channel_record_sequence_allocator is not None:
                        self._channel_capture_sequence += 1
                        capture_sequence = self._channel_capture_sequence
                        channel_record_sequence = self._channel_record_sequence_allocator()
                    channel_barrier = ObservationChannelGenerationBarrier(
                        run_id=self._run_id,
                        previous_generation=previous,
                        generation=generation,
                        channel_sequence=self._channel_sequence,
                        captured_monotonic_ns=captured_monotonic_ns,
                        record_sequence=channel_record_sequence,
                        capture_sequence=capture_sequence,
                    )
                    self._append_channel_capture_history_locked(channel_barrier)
                self._generation = generation
                self._latest = None
                self._latest_by_channel.clear()
            if barrier is not None:
                disconnected: list[ObservationSubscription] = []
                for subscription in subscriptions:
                    if not subscription._publish(barrier):
                        disconnected.append(subscription)
                if disconnected:
                    with self._lock:
                        self._subscriptions.difference_update(disconnected)
            if channel_barrier is not None:
                disconnected_channels: list[ObservationChannelSubscription] = []
                for channel_subscription in channel_subscriptions:
                    if not channel_subscription._publish(channel_barrier):
                        disconnected_channels.append(channel_subscription)
                if disconnected_channels:
                    with self._lock:
                        self._channel_subscriptions.difference_update(disconnected_channels)
            return barrier

    def collect(
        self,
        *,
        tick: int,
        sim_time_seconds: float,
        generation: int,
        read: Callable[[str, str], object],
        wall_time_seconds: float | None = None,
        captured_monotonic_ns: int | None = None,
    ) -> CollectionResult:
        try:
            tick = canonical_int(tick, "observation tick")
            generation = canonical_int(generation, "observation generation")
            sim_time_seconds = canonical_float(sim_time_seconds, "observation simulation time")
            if captured_monotonic_ns is not None:
                captured_monotonic_ns = canonical_int(
                    captured_monotonic_ns,
                    "observation captured_monotonic_ns",
                )
            if wall_time_seconds is not None:
                wall_time_seconds = canonical_float(wall_time_seconds, "observation wall time")
        except (TypeError, ValueError) as error:
            raise ObservationSchemaError("observation collection envelope is invalid") from error
        if (
            tick < 0
            or generation <= 0
            or not math.isfinite(sim_time_seconds)
            or sim_time_seconds < 0.0
            or (captured_monotonic_ns is not None and captured_monotonic_ns <= 0)
            or (wall_time_seconds is not None and (not math.isfinite(wall_time_seconds) or wall_time_seconds < 0.0))
        ):
            raise ObservationSchemaError("observation collection envelope is invalid")
        captured = (
            captured_monotonic_ns
            if captured_monotonic_ns is not None
            else (time.monotonic_ns() if wall_time_seconds is None else max(1, int(wall_time_seconds * 1_000_000_000)))
        )
        with self._collection_lock:
            with self._lock:
                if self._closed:
                    raise RuntimeError("observation hub is closed")
                if generation != self._generation:
                    raise ValueError("observation collection generation does not match current generation")
                if self._latest is not None and tick <= self._latest.sim_tick:
                    raise ValueError("observation tick must advance within a generation")
                providers = tuple(
                    registration for key, registration in self._providers.items() if self._channel_is_due(key, tick)
                )
                sequence = self._sequence + 1
            context = ObservationContext(
                run_id=self._run_id,
                generation=generation,
                sim_tick=tick,
                sim_time_s=sim_time_seconds,
                sequence=sequence,
                captured_monotonic_ns=captured,
                schema_version=OBSERVATION_SCHEMA_VERSION,
                source=ObservationReadPort(read),
            )
            samples: dict[str, ObservationSample] = {}
            failures: list[ProviderFailure] = []
            for registration in providers:
                descriptor = registration.descriptor
                try:
                    value = registration.provider.sample(context)
                    frozen_value = freeze_observation_value(value)
                    _validate_value(descriptor, frozen_value)
                    sample = _sample(
                        descriptor,
                        context,
                        frozen_value,
                        Freshness.FRESH,
                        provenance=registration.sample_provenance,
                    )
                except ObservationMissingError as error:
                    message = _bounded_error_text(error)
                    sample = _sample(
                        descriptor,
                        context,
                        None,
                        Freshness.MISSING,
                        provenance=registration.sample_provenance,
                        error_code="missing",
                        error_message=message,
                    )
                    failures.append(
                        ProviderFailure(
                            descriptor.key,
                            descriptor.required,
                            descriptor.failure_policy,
                            "missing",
                            message,
                        )
                    )
                except Exception as error:
                    code = "schema" if isinstance(error, ObservationSchemaError) else "provider_error"
                    message = _bounded_error_text(error)
                    sample = _sample(
                        descriptor,
                        context,
                        None,
                        Freshness.ERROR,
                        provenance=registration.sample_provenance,
                        error_code=code,
                        error_message=message,
                    )
                    failures.append(
                        ProviderFailure(
                            descriptor.key,
                            descriptor.required,
                            descriptor.failure_policy,
                            code,
                            message,
                        )
                    )
                samples[descriptor.key.value] = sample
            snapshot, channel_envelopes = self._publish(
                generation=generation,
                tick=tick,
                sim_time_s=sim_time_seconds,
                sequence=sequence,
                captured_monotonic_ns=captured,
                values=samples,
            )
            return CollectionResult(
                snapshot=snapshot,
                failures=tuple(failures),
                channels=channel_envelopes,
            )

    def _publish(
        self,
        *,
        generation: int,
        tick: int,
        sim_time_s: float,
        sequence: int,
        captured_monotonic_ns: int,
        values: Mapping[str, ObservationSample],
    ) -> tuple[ObservationSnapshot, tuple[ObservationChannelEnvelope, ...]]:
        with self._lock:
            self._subscriptions = {subscription for subscription in self._subscriptions if not subscription.closed}
            subscriptions = tuple(self._subscriptions)
            self._channel_subscriptions = {
                subscription for subscription in self._channel_subscriptions if not subscription.closed
            }
            channel_subscriptions = tuple(self._channel_subscriptions)
            snapshot = ObservationSnapshot(
                run_id=self._run_id,
                generation=generation,
                sim_tick=tick,
                sim_time_s=sim_time_s,
                sequence=sequence,
                captured_monotonic_ns=captured_monotonic_ns,
                schema_version=OBSERVATION_SCHEMA_VERSION,
                values=values,
                record_sequence=(
                    None if self._record_sequence_allocator is None else self._record_sequence_allocator()
                ),
            )
            if len(self._history) == self._history.maxlen:
                evicted = self._history[0]
                self._by_tick.pop((evicted.generation, evicted.sim_tick), None)
            self._history.append(snapshot)
            self._by_tick[(snapshot.generation, snapshot.sim_tick)] = snapshot
            self._latest = snapshot
            self._latest_by_channel.update(snapshot.values)
            self._sequence = snapshot.sequence
            self._append_capture_history_locked(snapshot)
            channel_envelopes: list[ObservationChannelEnvelope] = []
            for key, sample in snapshot.values.items():
                self._channel_sequence += 1
                capture_sequence = None
                channel_record_sequence = None
                if self._channel_record_sequence_allocator is not None and key in self._channel_capture_keys:
                    self._channel_capture_sequence += 1
                    capture_sequence = self._channel_capture_sequence
                    channel_record_sequence = self._channel_record_sequence_allocator()
                envelope = _trusted_channel_envelope(
                    run_id=self._run_id,
                    generation=generation,
                    sim_tick=tick,
                    sim_time_s=sim_time_s,
                    sequence=sequence,
                    channel_sequence=self._channel_sequence,
                    captured_monotonic_ns=captured_monotonic_ns,
                    sample=sample,
                    record_sequence=channel_record_sequence,
                    capture_sequence=capture_sequence,
                )
                channel_envelopes.append(envelope)
                self._append_channel_capture_history_locked(envelope)
        disconnected: list[ObservationSubscription] = []
        for subscription in subscriptions:
            if not subscription._publish(snapshot):
                disconnected.append(subscription)
        if disconnected:
            with self._lock:
                self._subscriptions.difference_update(disconnected)
        disconnected_channels: list[ObservationChannelSubscription] = []
        for envelope in channel_envelopes:
            for channel_subscription in channel_subscriptions:
                if not channel_subscription._publish(envelope):
                    disconnected_channels.append(channel_subscription)
        if disconnected_channels:
            with self._lock:
                self._channel_subscriptions.difference_update(disconnected_channels)
        return snapshot, tuple(channel_envelopes)

    def _channel_is_due(self, key: str, tick: int) -> bool:
        if tick == 0:
            return True
        if key in self._once_channels:
            return False
        rate = self._sensor_hz.get(key)
        if rate is None:
            return True
        assert self._physics_hz is not None
        if self._rate_policy == "exact":
            divisor = round(self._physics_hz / rate)
            return tick % divisor == 0
        physics = Fraction(str(self._physics_hz))
        sensor = Fraction(str(rate))
        return (tick * sensor) // physics > ((tick - 1) * sensor) // physics

    def latest_snapshot(self, *, generation: int | None = None) -> ObservationSnapshot:
        with self._lock:
            requested = self._generation if generation is None else generation
            if self._latest is None or self._latest.generation != requested:
                raise ObservationHistoryUnavailableError(f"no observation snapshot for generation {requested}")
            return self._latest

    def snapshot(self, tick: int, *, generation: int | None = None) -> ObservationSnapshot:
        with self._lock:
            requested = self._generation if generation is None else generation
            snapshot = self._by_tick.get((requested, tick))
            if snapshot is None:
                raise ObservationHistoryUnavailableError(
                    f"observation generation {requested} tick {tick} is unavailable or evicted"
                )
            return snapshot

    def latest(
        self,
        key: ObservationKey | str,
        *,
        generation: int | None = None,
        current_tick: int | None = None,
        max_age_ticks: int | None = None,
        allow_stale: bool = False,
    ) -> ObservationSample:
        value = key.value if isinstance(key, ObservationKey) else key
        snapshot = self.latest_snapshot(generation=generation)
        with self._lock:
            sample = self._latest_by_channel.get(value)
        if sample is None:
            available = ", ".join(sorted(self._providers)) or "<none>"
            raise ObservationMissingError(f"observation {value!r} is not registered; available: {available}")
        if sample.freshness is Freshness.MISSING:
            raise ObservationMissingError(
                sample.error_message or f"observation {value!r} is missing for tick {snapshot.sim_tick}"
            )
        if sample.freshness is Freshness.ERROR:
            raise ObservationError(sample.error_message or f"observation {value!r} failed for tick {snapshot.sim_tick}")
        now_tick = snapshot.sim_tick if current_tick is None else current_tick
        if now_tick < sample.sim_tick:
            raise ValueError("current_tick cannot precede the sample tick")
        age = now_tick - sample.sim_tick
        if max_age_ticks is None:
            max_age_ticks = self._providers[value].descriptor.max_age_ticks
        if not isinstance(max_age_ticks, int) or isinstance(max_age_ticks, bool) or max_age_ticks < 0:
            raise ValueError("max_age_ticks must be a non-negative integer")
        if age > max_age_ticks and sample.freshness is Freshness.FRESH:
            stale = replace(sample, freshness=Freshness.STALE, age_ticks=age)
            if not allow_stale:
                raise ObservationStaleError(f"observation {value!r} is stale by {age} ticks (limit {max_age_ticks})")
            return stale
        return replace(sample, age_ticks=age)

    def subscribe(
        self,
        capacity: int = 16,
        overflow: SubscriptionOverflowPolicy = SubscriptionOverflowPolicy.DROP_OLDEST,
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
    ) -> ObservationSubscription:
        if type(replay_history) is not bool:
            raise TypeError("replay_history must be boolean")
        if from_record_sequence is not None and (type(from_record_sequence) is not int or from_record_sequence <= 0):
            raise ValueError("from_record_sequence must be a positive exact integer or None")
        if from_record_sequence is not None and not replay_history:
            raise ValueError("from_record_sequence requires replay_history=True")
        with self._lock:
            if self._closed:
                raise RuntimeError("observation hub is closed")
            self._subscriptions = {subscription for subscription in self._subscriptions if not subscription.closed}
            subscription = ObservationSubscription(capacity, overflow, self._generation)
            if replay_history:
                history = self._capture_history
                if history is None:
                    raise RecordingHistoryUnavailableError("observation source has no ordered capture sequence")
                first = 1 if from_record_sequence is None else from_record_sequence
                if self._capture_history_evicted_record_sequence >= first:
                    raise RecordingHistoryUnavailableError("observation ordered replay prefix has been evicted")
                subscription._bootstrap(
                    tuple(
                        item for item in history if item.record_sequence is not None and item.record_sequence >= first
                    )
                )
            self._subscriptions.add(subscription)
        return subscription

    def subscribe_channels(
        self,
        capacity: int = 16,
        overflow: SubscriptionOverflowPolicy = SubscriptionOverflowPolicy.DROP_OLDEST,
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
        _filter_keys: Iterable[str] | None = None,
    ) -> ObservationChannelSubscription:
        """Subscribe to due channels without changing the legacy snapshot stream."""

        if type(replay_history) is not bool:
            raise TypeError("replay_history must be boolean")
        if from_record_sequence is not None and (type(from_record_sequence) is not int or from_record_sequence <= 0):
            raise ValueError("from_record_sequence must be a positive exact integer or None")
        if from_record_sequence is not None and not replay_history:
            raise ValueError("from_record_sequence requires replay_history=True")
        filter_keys = None if _filter_keys is None else _canonical_channel_set(_filter_keys, "channel filter keys")
        with self._lock:
            if self._closed:
                raise RuntimeError("observation hub is closed")
            self._channel_subscriptions = {
                subscription for subscription in self._channel_subscriptions if not subscription.closed
            }
            subscription = ObservationChannelSubscription(
                capacity,
                overflow,
                self._generation,
                filter_keys,
            )
            if replay_history:
                history = self._channel_capture_history
                if history is None:
                    raise RecordingHistoryUnavailableError("observation channel source has no ordered capture sequence")
                first = 1 if from_record_sequence is None else from_record_sequence
                if self._channel_capture_history_evicted_record_sequence >= first:
                    raise RecordingHistoryUnavailableError("observation channel ordered replay prefix has been evicted")
                subscription._bootstrap(
                    tuple(
                        item for item in history if item.record_sequence is not None and item.record_sequence >= first
                    )
                )
            self._channel_subscriptions.add(subscription)
        return subscription

    def _append_capture_history_locked(self, item: ObservationStreamItem) -> None:
        history = self._capture_history
        if history is None:
            return
        if len(history) == history.maxlen:
            evicted = history[0]
            assert evicted.record_sequence is not None
            self._capture_history_evicted_record_sequence = max(
                self._capture_history_evicted_record_sequence,
                evicted.record_sequence,
            )
        history.append(item)

    def _append_channel_capture_history_locked(self, item: ObservationChannelStreamItem) -> None:
        history = self._channel_capture_history
        if history is None or item.record_sequence is None:
            return
        if len(history) == history.maxlen:
            evicted = history[0]
            assert evicted.record_sequence is not None
            self._channel_capture_history_evicted_record_sequence = max(
                self._channel_capture_history_evicted_record_sequence,
                evicted.record_sequence,
            )
        history.append(item)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            providers = tuple(reversed(tuple(self._owned_providers)))
            self._owned_providers.clear()
            subscriptions = tuple(self._subscriptions)
            self._subscriptions.clear()
            channel_subscriptions = tuple(self._channel_subscriptions)
            self._channel_subscriptions.clear()
        for subscription in subscriptions:
            subscription.close()
        for channel_subscription in channel_subscriptions:
            channel_subscription.close()
        errors: list[tuple[str, BaseException]] = []
        for registration in providers:
            try:
                method = getattr(registration.provider, "close", None)
                if method is not None:
                    method()
            except BaseException as error:
                identity = registration.descriptor.provider or registration.descriptor.key.value
                errors.append((identity, error))
        if errors:
            identity, first_error = errors[0]
            message = _bounded_error_text(first_error)
            raise ObservationError(f"observation provider {identity!r} close failed: {message}") from first_error


def _sample(
    descriptor: ObservationDescriptor,
    context: ObservationContext,
    value: object | None,
    freshness: Freshness,
    *,
    provenance: Mapping[str, Any],
    error_code: str | None = None,
    error_message: str | None = None,
) -> ObservationSample:
    # Descriptor, context, provenance, and value have already crossed their
    # validation boundaries.  Constructing the immutable record directly here
    # avoids re-running the public constructor's string/envelope/value checks
    # for every provider on every physics tick.
    sample = object.__new__(ObservationSample)
    values = {
        "key": descriptor.key,
        "entity_id": descriptor.entity_id,
        "value": value,
        "schema": descriptor.schema,
        "schema_version": descriptor.schema_version or "1",
        "shape": descriptor.shape,
        "dtype": descriptor.dtype,
        "frame": descriptor.frame,
        "unit": descriptor.unit,
        "provider": descriptor.provider or descriptor.key.value,
        "provider_version": descriptor.provider_version or "1",
        "run_id": context.run_id,
        "generation": context.generation,
        "sim_tick": context.sim_tick,
        "sim_time_s": context.sim_time_s,
        "sequence": context.sequence,
        "captured_monotonic_ns": context.captured_monotonic_ns,
        "provenance": provenance,
        "freshness": freshness,
        "age_ticks": 0,
        "error_code": error_code,
        "error_message": error_message,
    }
    for name, field_value in values.items():
        object.__setattr__(sample, name, field_value)
    return sample


def _trusted_channel_envelope(
    *,
    run_id: str,
    generation: int,
    sim_tick: int,
    sim_time_s: float,
    sequence: int,
    channel_sequence: int,
    captured_monotonic_ns: int,
    sample: ObservationSample,
    record_sequence: int | None,
    capture_sequence: int | None,
) -> ObservationChannelEnvelope:
    """Build an envelope from one same-tick sample committed by this hub."""

    envelope = object.__new__(ObservationChannelEnvelope)
    values = {
        "run_id": run_id,
        "generation": generation,
        "sim_tick": sim_tick,
        "sim_time_s": sim_time_s,
        "sequence": sequence,
        "channel_sequence": channel_sequence,
        "captured_monotonic_ns": captured_monotonic_ns,
        "sample": sample,
        "schema_version": OBSERVATION_CHANNEL_SCHEMA_VERSION,
        "record_sequence": record_sequence,
        "capture_sequence": capture_sequence,
    }
    for name, field_value in values.items():
        object.__setattr__(envelope, name, field_value)
    return envelope


def _validate_value(descriptor: ObservationDescriptor, value: object) -> None:
    try:
        import numpy as np

        array = np.asarray(value)
    except Exception as error:
        message = _bounded_error_text(error)
        raise ObservationSchemaError(f"value cannot be represented as an array: {message}") from error
    try:
        dtype = normalize_primitive_numpy_dtype(array.dtype, "observation value dtype")
    except ValueError as error:
        raise ObservationSchemaError(bounded_exception_text(error)) from error
    shape = tuple(int(size) for size in array.shape)
    if shape != descriptor.shape:
        raise ObservationSchemaError(
            f"provider {descriptor.key.value!r} returned shape {shape}, expected {descriptor.shape}"
        )
    if dtype != descriptor.dtype:
        raise ObservationSchemaError(
            f"provider {descriptor.key.value!r} returned dtype {dtype!r}, expected {descriptor.dtype!r}"
        )
    if array.dtype.kind in "fc" and not bool(np.isfinite(array).all()):
        raise ObservationSchemaError(f"provider {descriptor.key.value!r} returned non-finite data")


def _validate_frame(frame: object) -> None:
    if not isinstance(frame, str) or not _FRAME.fullmatch(frame):
        raise ObservationSchemaError(f"observation frame {frame!r} is invalid")
    # Canonical unqualified frame classes are intentionally small. Entity-specific
    # frame IDs remain extensible through a namespace separator (robot.base,
    # robot/tool, camera:sensor), while accidental unknown bare words fail early.
    if frame not in _FRAME_ROOTS and not any(separator in frame for separator in (".", "/", ":")):
        raise ObservationSchemaError(f"observation frame {frame!r} is unknown")


def _validate_envelope(
    run_id: object,
    generation: object,
    sim_tick: object,
    sim_time_s: object,
    sequence: object,
    captured_monotonic_ns: object,
) -> tuple[int, int, float, int, int]:
    if not isinstance(run_id, str) or not run_id:
        raise ObservationSchemaError("observation envelope requires run_id")
    try:
        normalized = (
            canonical_int(generation, "observation generation"),
            canonical_int(sim_tick, "observation sim_tick"),
            canonical_float(sim_time_s, "observation sim_time_s"),
            canonical_int(sequence, "observation sequence"),
            canonical_int(captured_monotonic_ns, "observation captured_monotonic_ns"),
        )
    except (TypeError, ValueError) as error:
        raise ObservationSchemaError("observation envelope counters must be integers") from error
    generation_value, sim_tick_value, sim_time_value, sequence_value, captured_value = normalized
    if generation_value <= 0 or sim_tick_value < 0 or sequence_value <= 0 or captured_value <= 0:
        raise ObservationSchemaError("observation envelope counters are invalid")
    if not math.isfinite(sim_time_value) or sim_time_value < 0:
        raise ObservationSchemaError("observation envelope sim_time_s is invalid")
    return normalized


def _optional_record_sequence(value: object, label: str) -> int | None:
    if value is None:
        return None
    try:
        sequence = canonical_int(value, label)
    except (TypeError, ValueError) as error:
        raise ObservationSchemaError(f"{label} must be a positive integer or None") from error
    if sequence <= 0:
        raise ObservationSchemaError(f"{label} must be a positive integer or None")
    return sequence


def _canonical_channel_set(values: Iterable[str], label: str) -> frozenset[str]:
    if isinstance(values, str):
        raise TypeError(f"{label} must be an iterable of channel strings, not one string")
    try:
        items = tuple(values)
    except TypeError as error:
        raise TypeError(f"{label} must be an iterable of channel strings") from error
    if any(type(item) is not str or not item for item in items):
        raise TypeError(f"{label} must contain exact non-empty strings")
    return frozenset(items)


def _validate_sampling_rates(
    physics_hz: float | None,
    sensor_hz: Mapping[str, float] | None,
    rate_policy: str,
) -> tuple[Mapping[str, float], float | None]:
    if rate_policy not in {"exact", "accumulate"}:
        raise ValueError("observation rate_policy must be 'exact' or 'accumulate'")
    if sensor_hz is None:
        rates: dict[str, float] = {}
    elif not isinstance(sensor_hz, Mapping):
        raise TypeError("sensor_hz must be a mapping or None")
    else:
        rates = {}
        for key, value in sensor_hz.items():
            if type(key) is not str or not key:
                raise TypeError("sensor_hz keys must be exact non-empty strings")
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise TypeError("sensor_hz values must be positive finite numbers")
            rate = float(value)
            if not math.isfinite(rate) or rate <= 0.0:
                raise ValueError("sensor_hz values must be positive finite numbers")
            rates[key] = rate
    if physics_hz is None:
        if rates:
            raise ValueError("physics_hz is required when sensor_hz is configured")
        return MappingProxyType({}), None
    if not isinstance(physics_hz, (int, float)) or isinstance(physics_hz, bool):
        raise TypeError("physics_hz must be a positive finite number or None")
    physics = float(physics_hz)
    if not math.isfinite(physics) or physics <= 0.0:
        raise ValueError("physics_hz must be a positive finite number or None")
    for key, rate in rates.items():
        if rate > physics:
            raise ValueError(f"sensor_hz for {key!r} cannot exceed physics_hz")
        if rate_policy == "exact":
            ratio = physics / rate
            if not math.isclose(ratio, round(ratio), rel_tol=1e-12, abs_tol=1e-12):
                raise ValueError(f"physics_hz/sensor_hz for {key!r} must be an integer for rate_policy='exact'")
    return MappingProxyType(dict(sorted(rates.items()))), physics


def freeze_observation_value(value: object) -> object:
    """Recursively freeze supported values; reject opaque mutable custom objects."""

    if value is None:
        return None
    # Builtin scalar subclasses may carry an instance dictionary containing a
    # backend-native handle.  Reconstruct exact builtins before publication.
    if isinstance(value, bool):
        return bool(value)
    if isinstance(value, str):
        return canonical_string(value, "observation string", allow_empty=True)
    if isinstance(value, bytes):
        return bytes.__getitem__(value, slice(None))
    if isinstance(value, int):
        return int.__int__(value)
    if isinstance(value, float):
        return float.__float__(value)
    if isinstance(value, complex):
        return complex.__add__(value, 0j)
    try:
        import numpy as np

        if isinstance(value, np.ndarray):
            owner: object = value
            while isinstance(owner, np.ndarray) and owner.base is not None:
                owner = owner.base
            if (
                type(value) is np.ndarray
                and value.flags.c_contiguous
                and not value.flags.writeable
                and type(owner) is bytes
            ):
                # Adapter-packed camera frames already have an immutable bytes
                # owner and a read-only C-contiguous view. Re-copying those
                # multi-megabyte buffers cannot improve snapshot isolation.
                return value
            copied = np.array(value, copy=True, subok=False)
            try:
                normalize_primitive_numpy_dtype(copied.dtype, "observation array dtype")
            except ValueError as error:
                raise ObservationSchemaError(bounded_exception_text(error)) from error
            copied.flags.writeable = False
            return copied
        if isinstance(value, np.generic):
            try:
                normalize_primitive_numpy_dtype(value.dtype, "observation scalar dtype")
            except ValueError as error:
                raise ObservationSchemaError(bounded_exception_text(error)) from error
            return freeze_observation_value(value.item())
    except ImportError:
        pass
    if is_dataclass(value) and not isinstance(value, type):
        return _freeze_mapping({item.name: getattr(value, item.name) for item in fields(value)})
    freezer = getattr(value, "__fastsim_freeze__", None)
    if freezer is not None:
        return freeze_observation_value(freezer())
    if isinstance(value, Mapping):
        return _freeze_mapping(value)
    if isinstance(value, (list, tuple)):
        return tuple(freeze_observation_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(freeze_observation_value(item) for item in value)
    raise ObservationSchemaError(
        f"unsupported observation value type {bounded_type_name(value)}; "
        "return arrays, scalars, containers, dataclasses, or __fastsim_freeze__"
    )


def _freeze_mapping(value: Mapping[str, Any]) -> Mapping[str, Any]:
    frozen: dict[str, Any] = {}
    for key, item in value.items():
        if type(key) is not str:
            raise ObservationSchemaError("observation mappings require exact builtin string keys")
        frozen[key] = freeze_observation_value(item)
    return MappingProxyType(frozen)
