"""Lazy, bounded and loss-explicit control audit stream.

The hub retains no history and starts no worker.  Publishers hand immutable control
values to currently active bounded subscriptions; canonical encoding belongs to the
consumer side and is deliberately absent from this module.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, fields, is_dataclass
from enum import Enum, StrEnum
from typing import TypeAlias

from fastsim.runtime.contracts import RuntimePublicationClock

from .contracts import AppliedControlFrame, ChunkResult, ControlChunk, ControlEvent
from .errors import ControlAuditOverflowError, ControlAuditSubscriptionClosedError, ControlValidationError

CONTROL_AUDIT_SCHEMA_VERSION = "fastsim-control-audit/1"
CONTROL_AUDIT_GAP_SCHEMA_VERSION = "fastsim-recording-gap/1"
CONTROL_SUBMISSION_ATTEMPT_SCHEMA_VERSION = "fastsim-control-submission-attempt/1"
CONTROL_ADMISSION_FAILURE_SCHEMA_VERSION = "fastsim-control-admission-failure/1"
CONTROL_AUDIT_STREAM_ID = "control.audit"
CONTROL_AUDIT_MAX_CAPACITY = 65_536
CONTROL_AUDIT_MAX_ITEM_BYTES = 16 * 1024 * 1024
CONTROL_AUDIT_EVENT_MAX_ITEM_BYTES = 1 * 1024 * 1024
CONTROL_AUDIT_APPLIED_FRAME_MAX_ITEM_BYTES = 8 * 1024 * 1024
CONTROL_AUDIT_CHUNK_RESULT_MAX_ITEM_BYTES = 8 * 1024 * 1024


class ControlAuditKind(StrEnum):
    SUBMITTED = "submitted"
    SUBMISSION_REJECTED = "submission_rejected"
    CHUNK_ACCEPTED = "chunk_accepted"
    CONTROL_EVENT = "control_event"
    APPLIED_FRAME = "applied_frame"
    CHUNK_RESULT = "chunk_result"


class ControlAuditOverloadPolicy(StrEnum):
    FAIL_RUN = "fail_run"
    DROP_OLDEST = "drop_oldest"
    DROP_NEWEST = "drop_newest"


@dataclass(frozen=True, slots=True)
class ControlSubmissionAttempt:
    chunk_id: str
    session_id: str
    generation: int
    produced_at_monotonic_ns: int
    schema_version: str = CONTROL_SUBMISSION_ATTEMPT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        _identifier(self.chunk_id, "submission chunk_id")
        _identifier(self.session_id, "submission session_id")
        _positive_int(self.generation, "submission generation")
        _positive_int(self.produced_at_monotonic_ns, "submission produced_at_monotonic_ns")
        if self.schema_version != CONTROL_SUBMISSION_ATTEMPT_SCHEMA_VERSION:
            raise ControlValidationError("unsupported control submission attempt schema")

    @classmethod
    def from_chunk(cls, chunk: ControlChunk) -> ControlSubmissionAttempt:
        if not isinstance(chunk, ControlChunk):
            raise TypeError("submission attempt requires ControlChunk")
        return cls(chunk.chunk_id, chunk.session_id, chunk.generation, chunk.produced_at_monotonic_ns)


@dataclass(frozen=True, slots=True)
class ControlAdmissionFailure:
    attempt: ControlSubmissionAttempt
    reason_code: str
    error_type: str
    message: str
    schema_version: str = CONTROL_ADMISSION_FAILURE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.attempt, ControlSubmissionAttempt):
            raise ControlValidationError("control admission failure requires a submission attempt")
        _identifier(self.reason_code, "admission failure reason_code")
        _identifier(self.error_type, "admission failure error_type")
        if not isinstance(self.message, str) or len(str.encode(self.message, "utf-8")) > 4096:
            raise ControlValidationError("admission failure message must be a bounded string")
        if self.schema_version != CONTROL_ADMISSION_FAILURE_SCHEMA_VERSION:
            raise ControlValidationError("unsupported control admission failure schema")

    @classmethod
    def from_result(cls, chunk: ControlChunk, result: ChunkResult) -> ControlAdmissionFailure:
        if result.status.value != "rejected":
            raise ControlValidationError("admission failure requires a rejected ChunkResult")
        return cls(
            attempt=ControlSubmissionAttempt.from_chunk(chunk),
            reason_code=result.reason_code or "control.validation_rejected",
            error_type=result.diagnostics.get("error_type", "ControlValidationError")
            if isinstance(result.diagnostics.get("error_type"), str)
            else "ControlValidationError",
            message=result.diagnostics.get("message", "control submission rejected")
            if isinstance(result.diagnostics.get("message"), str)
            else "control submission rejected",
        )


ControlAuditPayload: TypeAlias = (
    ControlSubmissionAttempt | ControlAdmissionFailure | ControlChunk | ControlEvent | AppliedControlFrame | ChunkResult
)


@dataclass(frozen=True, slots=True)
class ControlAuditEnvelope:
    sequence: int
    record_sequence: int | None
    kind: ControlAuditKind
    generation: int
    sim_tick: int | None
    sim_time_s: float | None
    received_monotonic_ns: int
    payload: ControlAuditPayload
    estimated_size_bytes: int
    schema_version: str = CONTROL_AUDIT_SCHEMA_VERSION
    publication_generation: int | None = None
    publication_sim_tick: int | None = None
    publication_sim_time_s: float | None = None

    def __post_init__(self) -> None:
        publication = (self.publication_generation, self.publication_sim_tick, self.publication_sim_time_s)
        if any(value is not None for value in publication):
            if any(value is None for value in publication):
                raise ControlValidationError("audit publication clock must be complete or absent")
            RuntimePublicationClock(*publication)
        _positive_int(self.sequence, "audit sequence")
        if self.record_sequence is not None:
            _positive_int(self.record_sequence, "audit record_sequence")
        kind = self.kind if isinstance(self.kind, ControlAuditKind) else ControlAuditKind(self.kind)
        object.__setattr__(self, "kind", kind)
        _positive_int(self.generation, "audit generation")
        if self.sim_tick is not None:
            _nonnegative_int(self.sim_tick, "audit sim_tick")
        if self.sim_time_s is not None:
            _nonnegative_float(self.sim_time_s, "audit sim_time_s")
        _positive_int(self.received_monotonic_ns, "audit received_monotonic_ns")
        _positive_int(self.estimated_size_bytes, "audit estimated_size_bytes")
        if self.estimated_size_bytes > CONTROL_AUDIT_MAX_ITEM_BYTES:
            raise ControlValidationError("audit item exceeds the hard item byte limit")
        expected = {
            ControlAuditKind.SUBMITTED: ControlSubmissionAttempt,
            ControlAuditKind.SUBMISSION_REJECTED: ControlAdmissionFailure,
            ControlAuditKind.CHUNK_ACCEPTED: ControlChunk,
            ControlAuditKind.CONTROL_EVENT: ControlEvent,
            ControlAuditKind.APPLIED_FRAME: AppliedControlFrame,
            ControlAuditKind.CHUNK_RESULT: ChunkResult,
        }[kind]
        if not isinstance(self.payload, expected):
            raise ControlValidationError(f"audit payload does not match kind {kind.value!r}")
        maximum = _kind_max_item_bytes(kind)
        if self.estimated_size_bytes > maximum:
            raise ControlValidationError(f"{kind.value} audit item exceeds its {maximum}-byte hard limit")
        if self.schema_version != CONTROL_AUDIT_SCHEMA_VERSION:
            raise ControlValidationError("unsupported control audit envelope schema")


@dataclass(frozen=True, slots=True)
class ControlAuditGap:
    reason: str
    first_source_sequence: int
    last_source_sequence: int
    first_record_sequence: int | None
    last_record_sequence: int | None
    generation: int
    first_tick: int | None
    last_tick: int | None
    item_count: int
    byte_count: int
    stream_id: str = CONTROL_AUDIT_STREAM_ID
    schema_version: str = CONTROL_AUDIT_GAP_SCHEMA_VERSION

    def __post_init__(self) -> None:
        _identifier(self.reason, "audit gap reason")
        first = _positive_int(self.first_source_sequence, "gap first_source_sequence")
        last = _positive_int(self.last_source_sequence, "gap last_source_sequence")
        if last < first:
            raise ControlValidationError("audit gap source range is reversed")
        if (self.first_record_sequence is None) != (self.last_record_sequence is None):
            raise ControlValidationError("audit gap record sequence bounds must both be present or absent")
        if self.first_record_sequence is not None:
            first_record = _positive_int(self.first_record_sequence, "gap first_record_sequence")
            last_record = _positive_int(self.last_record_sequence, "gap last_record_sequence")
            if last_record < first_record:
                raise ControlValidationError("audit gap record range is reversed")
        _positive_int(self.generation, "audit gap generation")
        if self.first_tick is not None:
            _nonnegative_int(self.first_tick, "audit gap first_tick")
        if self.last_tick is not None:
            _nonnegative_int(self.last_tick, "audit gap last_tick")
        _positive_int(self.item_count, "audit gap item_count")
        _positive_int(self.byte_count, "audit gap byte_count")
        if self.stream_id != CONTROL_AUDIT_STREAM_ID:
            raise ControlValidationError("control audit gap stream_id is invalid")
        if self.schema_version != CONTROL_AUDIT_GAP_SCHEMA_VERSION:
            raise ControlValidationError("unsupported control audit gap schema")


ControlAuditStreamItem: TypeAlias = ControlAuditEnvelope | ControlAuditGap


class ControlAuditSubscription:
    """One bounded subscriber with an out-of-band bounded loss ledger."""

    def __init__(
        self,
        capacity: int,
        max_item_bytes: int,
        overload: ControlAuditOverloadPolicy,
        on_close: Callable[[ControlAuditSubscription], None],
        kinds: Iterable[ControlAuditKind | str] | None = None,
    ) -> None:
        self._capacity = _bounded_capacity(capacity)
        self._max_item_bytes = _bounded_item_bytes(max_item_bytes)
        self._capacity_bytes = self._capacity * self._max_item_bytes
        self._overload = _overload(overload)
        self._on_close = on_close
        self._kinds = _audit_kinds(kinds)
        self._items: deque[ControlAuditEnvelope] = deque()
        self._gaps: deque[ControlAuditGap] = deque()
        self._queued_bytes = 0
        self._dropped_items = 0
        self._dropped_bytes = 0
        self._failure: ControlAuditOverflowError | None = None
        self._accepting = True
        self._closed = False
        self._condition = threading.Condition()

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def max_item_bytes(self) -> int:
        return self._max_item_bytes

    @property
    def capacity_bytes(self) -> int:
        return self._capacity_bytes

    @property
    def queued_items(self) -> int:
        with self._condition:
            return len(self._items)

    @property
    def queued_bytes(self) -> int:
        with self._condition:
            return self._queued_bytes

    @property
    def dropped_items(self) -> int:
        with self._condition:
            return self._dropped_items

    @property
    def dropped_bytes(self) -> int:
        with self._condition:
            return self._dropped_bytes

    @property
    def failed(self) -> bool:
        with self._condition:
            return self._failure is not None

    @property
    def failure(self) -> ControlAuditOverflowError | None:
        with self._condition:
            if self._failure is None:
                return None
            return ControlAuditOverflowError(str(self._failure))

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    @property
    def kinds(self) -> frozenset[ControlAuditKind] | None:
        """Return the selected kinds, or ``None`` when all kinds are selected."""

        return self._kinds

    def get(self, timeout: float | None = None) -> ControlAuditStreamItem:
        wait_timeout = _timeout(timeout)
        with self._condition:
            ready = self._condition.wait_for(
                lambda: bool(self._items) or bool(self._gaps) or self._failure is not None or self._closed,
                wait_timeout,
            )
            if not ready:
                raise TimeoutError("control audit subscription timed out")
            item_sequence = self._items[0].sequence if self._items else None
            gap_sequence = self._gaps[0].first_source_sequence if self._gaps else None
            if gap_sequence is not None and (item_sequence is None or gap_sequence < item_sequence):
                return self._gaps.popleft()
            if self._items:
                item = self._items.popleft()
                self._queued_bytes -= item.estimated_size_bytes
                return item
            if self._failure is not None:
                raise ControlAuditOverflowError(str(self._failure))
            raise ControlAuditSubscriptionClosedError("control audit subscription is closed")

    def close(self) -> None:
        notify_owner = False
        with self._condition:
            if not self._closed:
                self._accepting = False
                self._closed = True
                self._condition.notify_all()
                notify_owner = True
        if notify_owner:
            self._on_close(self)

    def __enter__(self) -> ControlAuditSubscription:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _publish(self, envelope: ControlAuditEnvelope) -> bool:
        with self._condition:
            if not self._accepting:
                return False
            if envelope.estimated_size_bytes > self._max_item_bytes:
                return self._overflow_locked(envelope, "audit.item_too_large", drop_oldest=False)
            if len(self._items) >= self._capacity:
                return self._overflow_locked(envelope, "audit.queue_full", drop_oldest=True)
            self._items.append(envelope)
            self._queued_bytes += envelope.estimated_size_bytes
            self._condition.notify()
            return True

    def _accepts(self, kind: ControlAuditKind) -> bool:
        kinds = self._kinds
        return kinds is None or kind in kinds

    def _overflow_locked(self, incoming: ControlAuditEnvelope, reason: str, *, drop_oldest: bool) -> bool:
        if self._overload is ControlAuditOverloadPolicy.FAIL_RUN:
            self._fail_locked(f"{reason}: required control audit subscription overflowed")
            return False
        if self._overload is ControlAuditOverloadPolicy.DROP_NEWEST or not drop_oldest:
            self._record_gap_locked(incoming, f"{reason}.drop_newest")
            self._condition.notify()
            return self._accepting
        dropped = self._items.popleft()
        self._queued_bytes -= dropped.estimated_size_bytes
        self._record_gap_locked(dropped, f"{reason}.drop_oldest")
        if not self._accepting:
            return False
        self._items.append(incoming)
        self._queued_bytes += incoming.estimated_size_bytes
        self._condition.notify()
        return True

    def _record_gap_locked(self, envelope: ControlAuditEnvelope, reason: str) -> None:
        self._dropped_items += 1
        self._dropped_bytes += envelope.estimated_size_bytes
        current = ControlAuditGap(
            reason=reason,
            first_source_sequence=envelope.sequence,
            last_source_sequence=envelope.sequence,
            first_record_sequence=envelope.record_sequence,
            last_record_sequence=envelope.record_sequence,
            generation=envelope.generation,
            first_tick=envelope.sim_tick,
            last_tick=envelope.sim_tick,
            item_count=1,
            byte_count=envelope.estimated_size_bytes,
        )
        if self._gaps and _can_merge_gap(self._gaps[-1], current):
            previous = self._gaps.pop()
            self._gaps.append(
                ControlAuditGap(
                    reason=previous.reason,
                    first_source_sequence=previous.first_source_sequence,
                    last_source_sequence=current.last_source_sequence,
                    first_record_sequence=previous.first_record_sequence,
                    last_record_sequence=current.last_record_sequence,
                    generation=previous.generation,
                    first_tick=previous.first_tick,
                    last_tick=current.last_tick,
                    item_count=previous.item_count + 1,
                    byte_count=previous.byte_count + current.byte_count,
                )
            )
            return
        if len(self._gaps) >= self._capacity:
            self._fail_locked("audit.loss_ledger_full: control audit loss ledger overflowed")
            return
        self._gaps.append(current)

    def _fail_locked(self, message: str) -> None:
        if self._failure is None:
            self._failure = ControlAuditOverflowError(message)
        self._accepting = False
        self._condition.notify_all()

    def _close_from_hub(self) -> None:
        with self._condition:
            self._accepting = False
            self._closed = True
            self._condition.notify_all()


class ControlAuditHub:
    """A history-free fanout that is dormant until the first subscription."""

    def __init__(
        self,
        *,
        record_sequence_allocator: Callable[[], int] | None = None,
        failure_sink: Callable[[ControlAuditOverflowError], None] | None = None,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
        publication_clock_provider: Callable[[], RuntimePublicationClock] | None = None,
    ) -> None:
        if record_sequence_allocator is not None and not callable(record_sequence_allocator):
            raise TypeError("record_sequence_allocator must be callable or None")
        if not callable(monotonic_ns):
            raise TypeError("monotonic_ns must be callable")
        if failure_sink is not None and not callable(failure_sink):
            raise TypeError("failure_sink must be callable or None")
        self._record_sequence_allocator = record_sequence_allocator
        self._failure_sink = failure_sink
        self._monotonic_ns = monotonic_ns
        self._subscriptions: tuple[ControlAuditSubscription, ...] = ()
        self._sequence = 0
        self._published_count = 0
        self._fatal_error: ControlAuditOverflowError | None = None
        self._closed = False
        self._lock = threading.Lock()
        self._publish_lock = threading.Lock()
        self._publication_clock_provider = None
        if publication_clock_provider is not None:
            self.bind_publication_clock_provider(publication_clock_provider)

    def bind_publication_clock_provider(self, provider: Callable[[], RuntimePublicationClock]) -> None:
        """Bind a nonblocking immutable-clock reader before any audit publication."""
        if not callable(provider):
            raise TypeError("publication clock provider must be callable")
        with self._publish_lock:
            if self._sequence or self._publication_clock_provider is not None:
                raise ControlValidationError("publication clock provider must be bound once before publication")
            self._publication_clock_provider = provider

    @property
    def has_subscribers(self) -> bool:
        return bool(self._subscriptions)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscriptions)

    @property
    def published_count(self) -> int:
        return self._published_count

    @property
    def last_sequence(self) -> int:
        """Return the last synchronously published source sequence, or zero."""

        with self._publish_lock:
            return self._sequence

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def fatal_error(self) -> ControlAuditOverflowError | None:
        with self._lock:
            if self._fatal_error is None:
                return None
            return ControlAuditOverflowError(str(self._fatal_error))

    def subscribe(
        self,
        capacity: int,
        max_item_bytes: int,
        overload: ControlAuditOverloadPolicy = ControlAuditOverloadPolicy.FAIL_RUN,
        *,
        kinds: Iterable[ControlAuditKind | str] | None = None,
    ) -> ControlAuditSubscription:
        subscription = ControlAuditSubscription(capacity, max_item_bytes, overload, self._remove, kinds)
        with self._lock:
            if self._closed:
                raise ControlAuditSubscriptionClosedError("control audit hub is closed")
            self._subscriptions = (*self._subscriptions, subscription)
        return subscription

    def publish_submission(self, chunk: ControlChunk) -> ControlAuditEnvelope | None:
        if not self._subscriptions:
            return None
        attempt = ControlSubmissionAttempt.from_chunk(chunk)
        return self._publish(
            ControlAuditKind.SUBMITTED,
            attempt,
            generation=chunk.generation,
            sim_tick=chunk.observation.sim_tick,
            sim_time_s=chunk.observation.sim_time_s,
        )

    def publish_accepted(self, chunk: ControlChunk, *, sim_tick: int, sim_time_s: float) -> ControlAuditEnvelope | None:
        return self._publish(
            ControlAuditKind.CHUNK_ACCEPTED,
            chunk,
            generation=chunk.generation,
            sim_tick=sim_tick,
            sim_time_s=sim_time_s,
        )

    def publish_rejection(self, chunk: ControlChunk, result: ChunkResult) -> ControlAuditEnvelope | None:
        failure = ControlAdmissionFailure.from_result(chunk, result)
        return self._publish(
            ControlAuditKind.SUBMISSION_REJECTED,
            failure,
            generation=chunk.generation,
            sim_tick=result.accepted_tick,
            sim_time_s=None,
        )

    def publish_event(self, event: ControlEvent) -> ControlAuditEnvelope | None:
        if not isinstance(event, ControlEvent):
            raise TypeError("publish_event requires ControlEvent")
        return self._publish(
            ControlAuditKind.CONTROL_EVENT,
            event,
            generation=event.generation,
            sim_tick=event.sim_tick,
            sim_time_s=event.sim_time_s,
            received_monotonic_ns=event.received_monotonic_ns,
        )

    def publish_applied_frame(self, frame: AppliedControlFrame) -> ControlAuditEnvelope | None:
        if not isinstance(frame, AppliedControlFrame):
            raise TypeError("publish_applied_frame requires AppliedControlFrame")
        return self._publish(
            ControlAuditKind.APPLIED_FRAME,
            frame,
            generation=frame.generation,
            sim_tick=frame.apply_tick,
            sim_time_s=frame.apply_sim_time_s,
        )

    def publish_result(self, result: ChunkResult, *, chunk: ControlChunk) -> ControlAuditEnvelope | None:
        if not isinstance(result, ChunkResult) or not isinstance(chunk, ControlChunk):
            raise TypeError("publish_result requires ChunkResult and ControlChunk")
        observation = result.final_observation
        return self._publish(
            ControlAuditKind.CHUNK_RESULT,
            result,
            generation=chunk.generation,
            sim_tick=result.finished_tick if result.finished_tick is not None else result.accepted_tick,
            sim_time_s=None if observation is None else observation.sim_time_s,
        )

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            subscriptions, self._subscriptions = self._subscriptions, ()
        for subscription in subscriptions:
            subscription._close_from_hub()

    def _publish(
        self,
        kind: ControlAuditKind,
        payload: ControlAuditPayload,
        *,
        generation: int,
        sim_tick: int | None,
        sim_time_s: float | None,
        received_monotonic_ns: int | None = None,
    ) -> ControlAuditEnvelope | None:
        if not self._subscriptions:
            return None
        with self._publish_lock:
            subscriptions = tuple(subscription for subscription in self._subscriptions if subscription._accepts(kind))
            if not subscriptions:
                return None
            clock = None if self._publication_clock_provider is None else self._publication_clock_provider()
            if self._publication_clock_provider is not None and not isinstance(clock, RuntimePublicationClock):
                raise TypeError("publication clock provider must return RuntimePublicationClock")
            self._sequence += 1
            record_sequence = self._next_record_sequence()
            item_limit = _kind_max_item_bytes(kind)
            estimated_size = 256 + _estimate_portable_bytes(payload, item_limit)
            if estimated_size > item_limit:
                raise ControlValidationError(f"{kind.value} audit item exceeds its {item_limit}-byte hard limit")
            envelope = ControlAuditEnvelope(
                sequence=self._sequence,
                record_sequence=record_sequence,
                kind=kind,
                generation=generation,
                sim_tick=sim_tick,
                sim_time_s=sim_time_s,
                received_monotonic_ns=self._monotonic_ns() if received_monotonic_ns is None else received_monotonic_ns,
                payload=payload,
                estimated_size_bytes=estimated_size,
                publication_generation=None if clock is None else clock.generation,
                publication_sim_tick=None if clock is None else clock.sim_tick,
                publication_sim_time_s=None if clock is None else clock.sim_time_s,
            )
            self._published_count += 1
            detached = tuple(subscription for subscription in subscriptions if not subscription._publish(envelope))
        if detached:
            self._remove_many(detached)
            for subscription in detached:
                failure = subscription.failure
                if failure is not None:
                    self._latch_failure(failure)
        return envelope

    def _next_record_sequence(self) -> int | None:
        allocator = self._record_sequence_allocator
        if allocator is None:
            return None
        value = allocator()
        return _positive_int(value, "record sequence allocator result")

    def _remove(self, subscription: ControlAuditSubscription) -> None:
        self._remove_many((subscription,))

    def _remove_many(self, removed: tuple[ControlAuditSubscription, ...]) -> None:
        identities = {id(item) for item in removed}
        with self._lock:
            self._subscriptions = tuple(item for item in self._subscriptions if id(item) not in identities)

    def _latch_failure(self, error: ControlAuditOverflowError) -> None:
        sink: Callable[[ControlAuditOverflowError], None] | None = None
        with self._lock:
            if self._fatal_error is not None:
                return
            self._fatal_error = ControlAuditOverflowError(str(error))
            sink = self._failure_sink
        if sink is not None:
            # A deployment sink is an O(1) notification hook, never a new
            # failure path on simulation authority. The hub latch remains
            # authoritative and is checked by ControlChunkExecutor.
            with suppress(Exception):
                sink(ControlAuditOverflowError(str(error)))


def _can_merge_gap(previous: ControlAuditGap, current: ControlAuditGap) -> bool:
    if (
        previous.reason != current.reason
        or previous.generation != current.generation
        or previous.last_source_sequence + 1 != current.first_source_sequence
    ):
        return False
    if previous.last_record_sequence is None:
        return current.first_record_sequence is None
    return (
        current.first_record_sequence is not None and previous.last_record_sequence + 1 == current.first_record_sequence
    )


def _kind_max_item_bytes(kind: ControlAuditKind) -> int:
    return {
        ControlAuditKind.SUBMITTED: CONTROL_AUDIT_EVENT_MAX_ITEM_BYTES,
        ControlAuditKind.SUBMISSION_REJECTED: CONTROL_AUDIT_EVENT_MAX_ITEM_BYTES,
        ControlAuditKind.CHUNK_ACCEPTED: CONTROL_AUDIT_MAX_ITEM_BYTES,
        ControlAuditKind.CONTROL_EVENT: CONTROL_AUDIT_EVENT_MAX_ITEM_BYTES,
        ControlAuditKind.APPLIED_FRAME: CONTROL_AUDIT_APPLIED_FRAME_MAX_ITEM_BYTES,
        ControlAuditKind.CHUNK_RESULT: CONTROL_AUDIT_CHUNK_RESULT_MAX_ITEM_BYTES,
    }[kind]


def _estimate_portable_bytes(value: object, limit: int) -> int:
    """Return a conservative bounded estimate without serialization or user hooks."""

    total = 0
    stack = [value]
    while stack:
        item = stack.pop()
        total += 16
        if total >= limit:
            return limit
        if item is None or isinstance(item, bool):
            total += 5
        elif isinstance(item, (int, float)):
            total += 32
        elif isinstance(item, str):
            total += len(str.encode(item, "utf-8"))
        elif isinstance(item, Enum):
            stack.append(item.value)
        elif isinstance(item, Mapping):
            for key, child in item.items():
                stack.append(key)
                stack.append(child)
        elif isinstance(item, tuple):
            stack.extend(item)
        elif is_dataclass(item) and not isinstance(item, type):
            stack.extend(getattr(item, definition.name) for definition in fields(item))
        else:
            raise ControlValidationError(f"unsupported audit payload field type {type(item).__name__!r}")
    return max(total, 1)


def _bounded_capacity(value: int) -> int:
    result = _positive_int(value, "audit subscription capacity")
    if result > CONTROL_AUDIT_MAX_CAPACITY:
        raise ValueError(f"audit subscription capacity cannot exceed {CONTROL_AUDIT_MAX_CAPACITY}")
    return result


def _bounded_item_bytes(value: int) -> int:
    result = _positive_int(value, "audit subscription max_item_bytes")
    if result > CONTROL_AUDIT_MAX_ITEM_BYTES:
        raise ValueError(f"audit max_item_bytes cannot exceed {CONTROL_AUDIT_MAX_ITEM_BYTES}")
    return result


def _overload(value: ControlAuditOverloadPolicy) -> ControlAuditOverloadPolicy:
    try:
        return value if isinstance(value, ControlAuditOverloadPolicy) else ControlAuditOverloadPolicy(value)
    except (TypeError, ValueError) as error:
        raise ValueError("invalid control audit overload policy") from error


def _audit_kinds(values: Iterable[ControlAuditKind | str] | None) -> frozenset[ControlAuditKind] | None:
    if values is None:
        return None
    if isinstance(values, (str, bytes)):
        raise TypeError("control audit kinds must be an iterable of kinds")
    try:
        result = frozenset(
            value if isinstance(value, ControlAuditKind) else ControlAuditKind(value) for value in values
        )
    except TypeError:
        raise TypeError("control audit kinds must be an iterable of kinds") from None
    except ValueError:
        raise ValueError("invalid control audit kind") from None
    if not result:
        raise ValueError("control audit kinds cannot be empty")
    return result


def _timeout(value: float | None) -> float | None:
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise TypeError("control audit timeout must be a non-negative finite number or None")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError("control audit timeout must be a non-negative finite number or None")
    return result


def _identifier(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or len(str.encode(value, "utf-8")) > 4096:
        raise ControlValidationError(f"{label} must be a non-empty bounded string")
    return value


def _positive_int(value: object, label: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ControlValidationError(f"{label} must be a positive integer")
    return value


def _nonnegative_int(value: object, label: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ControlValidationError(f"{label} must be a non-negative integer")
    return value


def _nonnegative_float(value: object, label: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(float(value)):
        raise ControlValidationError(f"{label} must be a finite non-negative number")
    result = float(value)
    if result < 0:
        raise ControlValidationError(f"{label} must be a finite non-negative number")
    return result


__all__ = (
    "CONTROL_ADMISSION_FAILURE_SCHEMA_VERSION",
    "CONTROL_AUDIT_APPLIED_FRAME_MAX_ITEM_BYTES",
    "CONTROL_AUDIT_CHUNK_RESULT_MAX_ITEM_BYTES",
    "CONTROL_AUDIT_EVENT_MAX_ITEM_BYTES",
    "CONTROL_AUDIT_GAP_SCHEMA_VERSION",
    "CONTROL_AUDIT_MAX_CAPACITY",
    "CONTROL_AUDIT_MAX_ITEM_BYTES",
    "CONTROL_AUDIT_SCHEMA_VERSION",
    "CONTROL_AUDIT_STREAM_ID",
    "CONTROL_SUBMISSION_ATTEMPT_SCHEMA_VERSION",
    "ControlAdmissionFailure",
    "ControlAuditEnvelope",
    "ControlAuditGap",
    "ControlAuditHub",
    "ControlAuditKind",
    "ControlAuditOverloadPolicy",
    "ControlAuditPayload",
    "ControlAuditStreamItem",
    "ControlAuditSubscription",
    "ControlSubmissionAttempt",
)
