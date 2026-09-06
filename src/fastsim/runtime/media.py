"""Opt-in encoded media delivery outside the ordinary observation value path."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from ._validation import normalize_timeout
from .errors import RecordingHistoryUnavailableError
from .observations import SubscriptionOverflowPolicy

MEDIA_SERVICE_KEY = "media"
MEDIA_SERVICE_ID = "fastsim.media@1"
MEDIA_FRAME_SCHEMA = "fastsim.encoded-media-frame/1"


def _text(value: object, label: str) -> str:
    if type(value) is not str or not value or len(value.encode("utf-8")) > 1024 or "\x00" in value:
        raise ValueError(f"{label} must be a bounded non-empty exact string")
    return value


@dataclass(frozen=True, slots=True)
class EncodedMediaDescriptor:
    alias: str
    source_channel: str
    entity_id: str
    width_px: int
    height_px: int
    media_type: str
    encoding: str
    quality: int | None
    color_space: str
    chroma_subsampling: str | None
    calibration_digest: str
    required: bool
    attributes: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("alias", "source_channel", "entity_id", "media_type", "encoding", "color_space"):
            object.__setattr__(self, name, _text(getattr(self, name), f"media descriptor {name}"))
        if type(self.width_px) is not int or type(self.height_px) is not int:
            raise TypeError("media descriptor dimensions must be exact integers")
        if self.width_px <= 0 or self.height_px <= 0:
            raise ValueError("media descriptor dimensions must be positive")
        if self.encoding != "jpeg" or self.media_type != "image/jpeg":
            raise ValueError("encoded media v1 supports JPEG descriptors")
        if type(self.quality) is not int or not 1 <= self.quality <= 100:
            raise ValueError("JPEG media descriptor quality must be in [1, 100]")
        if self.color_space != "srgb" or self.chroma_subsampling != "4:4:4":
            raise ValueError("JPEG media descriptor must be sRGB 4:4:4")
        if type(self.calibration_digest) is not str or len(self.calibration_digest) != 64:
            raise ValueError("media descriptor calibration_digest must be lowercase SHA-256")
        if any(character not in "0123456789abcdef" for character in self.calibration_digest):
            raise ValueError("media descriptor calibration_digest must be lowercase SHA-256")
        if type(self.required) is not bool:
            raise TypeError("media descriptor required must be boolean")
        attributes = dict(self.attributes)
        if any(type(key) is not str or type(value) not in {bool, int, float, str} for key, value in attributes.items()):
            raise TypeError("media descriptor attributes must be a flat portable mapping")
        object.__setattr__(self, "attributes", MappingProxyType(attributes))


@dataclass(frozen=True, slots=True)
class EncodedMediaPayload:
    descriptor: EncodedMediaDescriptor
    payload: bytes

    def __post_init__(self) -> None:
        if type(self.descriptor) is not EncodedMediaDescriptor:
            raise TypeError("encoded media payload descriptor is invalid")
        if type(self.payload) is not bytes or not self.payload.startswith(b"\xff\xd8\xff"):
            raise ValueError("encoded media payload must be immutable JPEG bytes")


@dataclass(frozen=True, slots=True)
class EncodedMediaFrame:
    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    media_sequence: int
    record_sequence: int | None
    captured_monotonic_ns: int
    descriptor: EncodedMediaDescriptor
    payload: bytes
    schema: str = field(default=MEDIA_FRAME_SCHEMA, init=False)

    def __post_init__(self) -> None:
        _text(self.run_id, "media frame run_id")
        if (
            type(self.generation) is not int
            or self.generation <= 0
            or type(self.sim_tick) is not int
            or self.sim_tick < 0
            or type(self.sim_time_s) not in {int, float}
            or not math.isfinite(float(self.sim_time_s))
            or self.sim_time_s < 0
            or type(self.media_sequence) is not int
            or self.media_sequence <= 0
            or type(self.captured_monotonic_ns) is not int
            or self.captured_monotonic_ns <= 0
        ):
            raise ValueError("media frame envelope is invalid")
        if self.record_sequence is not None and (type(self.record_sequence) is not int or self.record_sequence <= 0):
            raise ValueError("media frame record_sequence must be positive or None")
        EncodedMediaPayload(self.descriptor, self.payload)


class MediaSubscription:
    def __init__(self, capacity: int, overflow: SubscriptionOverflowPolicy) -> None:
        if type(capacity) is not int or capacity <= 0:
            raise ValueError("media subscription capacity must be a positive exact integer")
        if type(overflow) is not SubscriptionOverflowPolicy:
            raise TypeError("media subscription overflow policy is invalid")
        self._capacity = capacity
        self._overflow = overflow
        self._items: deque[EncodedMediaFrame] = deque()
        self._dropped = 0
        self._closed = False
        self._condition = threading.Condition()

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    @property
    def dropped(self) -> int:
        with self._condition:
            return self._dropped

    def _publish(self, frame: EncodedMediaFrame) -> bool:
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
                    return False
                self._items.popleft()
            self._items.append(frame)
            self._condition.notify()
            return True

    def _bootstrap(self, frames: tuple[EncodedMediaFrame, ...]) -> None:
        with self._condition:
            if self._closed or self._items:
                raise RuntimeError("media subscription cannot be bootstrapped")
            if len(frames) > self._capacity:
                raise RecordingHistoryUnavailableError("media replay exceeds subscription capacity")
            self._items.extend(frames)
            if frames:
                self._condition.notify_all()

    def get(self, timeout: float | None = None) -> EncodedMediaFrame:
        if timeout is not None and (type(timeout) not in {int, float} or timeout < 0):
            raise ValueError("media subscription timeout must be non-negative or None")
        timeout = normalize_timeout(timeout, "media subscription timeout")
        with self._condition:
            available = self._condition.wait_for(lambda: bool(self._items) or self._closed, timeout)
            if not available:
                raise TimeoutError("media subscription timed out")
            if not self._items:
                raise RuntimeError("media subscription is closed")
            return self._items.popleft()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()


class MediaHub:
    """Ordered, bounded publication of already encoded backend camera products."""

    def __init__(
        self,
        run_id: str,
        descriptors: Iterable[EncodedMediaDescriptor],
        *,
        history_capacity: int = 256,
        record_sequence_allocator: Callable[[], int] | None = None,
    ) -> None:
        self._run_id = _text(run_id, "media hub run_id")
        values = tuple(descriptors)
        if not values or any(type(value) is not EncodedMediaDescriptor for value in values):
            raise ValueError("media hub requires encoded media descriptors")
        aliases = {value.alias for value in values}
        source_channels = {value.source_channel for value in values}
        if len(aliases) != len(values) or len(source_channels) != len(values):
            raise ValueError("media hub descriptors must have unique aliases and source channels")
        if type(history_capacity) is not int or history_capacity <= 0:
            raise ValueError("media history capacity must be a positive exact integer")
        if record_sequence_allocator is not None and not callable(record_sequence_allocator):
            raise TypeError("media record sequence allocator must be callable or None")
        self._descriptors = tuple(sorted(values, key=lambda value: value.alias))
        self._by_channel = {value.source_channel: value for value in self._descriptors}
        self._generation = 0
        self._sequence = 0
        self._history: deque[EncodedMediaFrame] | None = (
            deque(maxlen=history_capacity) if record_sequence_allocator is not None else None
        )
        self._history_evicted_record_sequence = 0
        self._allocator = record_sequence_allocator
        self._subscriptions: set[MediaSubscription] = set()
        self._closed = False
        self._lock = threading.RLock()

    @property
    def service_id(self) -> str:
        return MEDIA_SERVICE_ID

    @property
    def descriptors(self) -> tuple[EncodedMediaDescriptor, ...]:
        return self._descriptors

    @property
    def last_sequence(self) -> int:
        with self._lock:
            return self._sequence

    def begin_generation(self, generation: int) -> None:
        if type(generation) is not int or generation <= 0:
            raise ValueError("media generation must be a positive exact integer")
        with self._lock:
            if generation <= self._generation:
                raise ValueError("media generation must increase monotonically")
            self._generation = generation

    def publish(
        self,
        *,
        generation: int,
        sim_tick: int,
        sim_time_s: float,
        payloads: Iterable[EncodedMediaPayload],
        captured_monotonic_ns: int | None = None,
    ) -> tuple[EncodedMediaFrame, ...]:
        values = tuple(payloads)
        if not values:
            return ()
        if any(type(value) is not EncodedMediaPayload for value in values):
            raise TypeError("media publication payloads are invalid")
        if len({value.descriptor.source_channel for value in values}) != len(values):
            raise ValueError("media publication contains duplicate source channels")
        captured = time.monotonic_ns() if captured_monotonic_ns is None else captured_monotonic_ns
        with self._lock:
            if self._closed:
                raise RuntimeError("media hub is closed")
            if generation != self._generation:
                raise ValueError("media publication generation differs from the active generation")
            subscriptions = tuple(subscription for subscription in self._subscriptions if not subscription.closed)
            self._subscriptions = set(subscriptions)
            frames: list[EncodedMediaFrame] = []
            for value in values:
                expected = self._by_channel.get(value.descriptor.source_channel)
                if expected != value.descriptor:
                    raise ValueError("media publication descriptor differs from the locked demand")
                self._sequence += 1
                frame = EncodedMediaFrame(
                    run_id=self._run_id,
                    generation=generation,
                    sim_tick=sim_tick,
                    sim_time_s=sim_time_s,
                    media_sequence=self._sequence,
                    record_sequence=None if self._allocator is None else self._allocator(),
                    captured_monotonic_ns=captured,
                    descriptor=expected,
                    payload=value.payload,
                )
                history = self._history
                if history is not None:
                    if len(history) == history.maxlen:
                        evicted = history[0]
                        assert evicted.record_sequence is not None
                        self._history_evicted_record_sequence = max(
                            self._history_evicted_record_sequence,
                            evicted.record_sequence,
                        )
                    history.append(frame)
                frames.append(frame)
        disconnected: list[MediaSubscription] = []
        for frame in frames:
            for subscription in subscriptions:
                if not subscription._publish(frame):
                    disconnected.append(subscription)
        if disconnected:
            with self._lock:
                self._subscriptions.difference_update(disconnected)
        return tuple(frames)

    def subscribe(
        self,
        capacity: int = 16,
        overflow: SubscriptionOverflowPolicy = SubscriptionOverflowPolicy.DROP_OLDEST,
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
    ) -> MediaSubscription:
        if from_record_sequence is not None and (type(from_record_sequence) is not int or from_record_sequence <= 0):
            raise ValueError("media replay sequence must be a positive exact integer or None")
        if from_record_sequence is not None and not replay_history:
            raise ValueError("media replay sequence requires replay_history=True")
        subscription = MediaSubscription(capacity, overflow)
        with self._lock:
            if self._closed:
                raise RuntimeError("media hub is closed")
            if replay_history:
                history = self._history
                if history is None:
                    raise RecordingHistoryUnavailableError("media source has no ordered capture history")
                first = 1 if from_record_sequence is None else from_record_sequence
                if self._history_evicted_record_sequence >= first:
                    raise RecordingHistoryUnavailableError("media ordered replay prefix has been evicted")
                subscription._bootstrap(
                    tuple(
                        frame
                        for frame in history
                        if frame.record_sequence is not None and frame.record_sequence >= first
                    )
                )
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


__all__ = (
    "MEDIA_FRAME_SCHEMA",
    "MEDIA_SERVICE_ID",
    "MEDIA_SERVICE_KEY",
    "EncodedMediaDescriptor",
    "EncodedMediaFrame",
    "EncodedMediaPayload",
    "MediaHub",
    "MediaSubscription",
)
