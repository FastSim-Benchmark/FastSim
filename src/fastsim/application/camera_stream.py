"""Owner-loop camera RGB fan-out driven by committed Runtime ticks."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import NoReturn

from fastsim.runtime import (
    CameraRgbFrame,
    RuntimeService,
    RuntimeState,
    SimulationQueryError,
    SimulationQueryErrorCode,
    SimulationQueryService,
    SimulationTimingCounter,
)
from fastsim.runtime._timing import _TimingCounters


@dataclass(frozen=True, slots=True)
class _CameraRgbStreamEnd:
    """Portable terminal marker copied onto a subscriber's caller loop."""

    code: SimulationQueryErrorCode
    message: str
    run_id: str
    generation: int
    entity_id: str


@dataclass(frozen=True, slots=True)
class _CameraRgbRegistration:
    """Exact fence returned after owner-loop subscription admission."""

    token: str
    run_id: str
    generation: int
    entity_id: str


@dataclass(frozen=True, slots=True)
class _CameraRgbBrokerMetrics:
    """Deterministic pay-for-play counters used by focused runtime gates."""

    active_subscriptions: int
    active_entities: int
    query_calls: int
    frames_captured: int
    frame_deliveries: int
    rate_skips: int
    generation_fences: int
    capture_failures: int
    source_tasks: int = 0


@dataclass(slots=True)
class _Subscriber:
    token: str
    entity_id: str
    generation: int
    max_rate_hz: float
    publish: Callable[[CameraRgbFrame | _CameraRgbStreamEnd], None]
    last_selected_tick: int = -1
    last_selected_monotonic_s: float | None = None


@dataclass(slots=True)
class _EntitySource:
    entity_id: str
    subscribers: dict[str, _Subscriber]
    last_frame: CameraRgbFrame | None = None


class _CameraRgbBroker:
    """Share one immutable RGB payload per observed committed camera tick.

    Every method is confined to the CompositionRoot asyncio owner loop.  The
    broker deliberately owns no task or thread: the already-required Runtime
    event monitor calls :meth:`publish_latest_committed` after an observation
    commit, and the method returns immediately when demand is empty.
    """

    __slots__ = (
        "_capture_failures",
        "_clock",
        "_closed",
        "_entities",
        "_frame_deliveries",
        "_frames_captured",
        "_generation",
        "_generation_fences",
        "_query_calls",
        "_rate_skips",
        "_run_id",
        "_runtime",
        "_service_port",
        "_subscribers",
        "_timing",
        "_timing_clock",
        "_timing_epoch",
    )

    def __init__(
        self,
        *,
        run_id: str,
        runtime: RuntimeService,
        service_port: Callable[[], object],
        clock: Callable[[], float] = time.monotonic,
        timing_clock: Callable[[], int] = time.perf_counter_ns,
    ) -> None:
        if type(run_id) is not str or not run_id:
            raise TypeError("camera RGB broker requires a non-empty run_id")
        if not isinstance(runtime, RuntimeService):
            raise TypeError("camera RGB broker requires RuntimeService")
        if not callable(service_port):
            raise TypeError("camera RGB broker requires a simulation-query service port")
        if not callable(clock):
            raise TypeError("camera RGB broker requires a monotonic clock")
        if not callable(timing_clock):
            raise TypeError("camera RGB broker requires a timing clock")
        self._run_id = run_id
        self._runtime = runtime
        self._service_port = service_port
        self._clock = clock
        self._generation = 0
        self._subscribers: dict[str, _Subscriber] = {}
        self._entities: dict[str, _EntitySource] = {}
        self._closed = False
        self._query_calls = 0
        self._frames_captured = 0
        self._frame_deliveries = 0
        self._rate_skips = 0
        self._generation_fences = 0
        self._capture_failures = 0
        self._timing: _TimingCounters | None = None
        self._timing_clock = timing_clock
        self._timing_epoch: str | None = None

    def performance_counters(self, generation: int, epoch: str) -> tuple[SimulationTimingCounter, ...]:
        """Return shared-source timings; never capture a frame while inspecting them."""

        counters = self._timing
        if counters is None:
            return ()
        if generation != self._generation:
            raise SimulationQueryError(
                SimulationQueryErrorCode.STALE_GENERATION,
                "camera timing generation is stale",
                run_id=self._run_id,
                generation=generation,
            ) from None
        if self._timing_epoch is not None and self._timing_epoch != epoch:
            counters.clear()
        self._timing_epoch = epoch
        return counters.snapshot()

    def set_performance_enabled(self, enabled: bool, generation: int) -> None:
        if type(enabled) is not bool:
            raise TypeError("camera timing enabled must be an exact boolean")
        if enabled:
            self.fence_generation(generation)
            if self._timing is None:
                self._timing = _TimingCounters(("camera_capture_query", "camera_fanout"))
                self._timing_epoch = None
        else:
            self._timing = None
            self._timing_epoch = None

    @property
    def metrics(self) -> _CameraRgbBrokerMetrics:
        return _CameraRgbBrokerMetrics(
            active_subscriptions=len(self._subscribers),
            active_entities=len(self._entities),
            query_calls=self._query_calls,
            frames_captured=self._frames_captured,
            frame_deliveries=self._frame_deliveries,
            rate_skips=self._rate_skips,
            generation_fences=self._generation_fences,
            capture_failures=self._capture_failures,
        )

    def subscribe(
        self,
        *,
        token: str,
        entity_id: str,
        max_rate_hz: float,
        timeout: float | None,
        publish: Callable[[CameraRgbFrame | _CameraRgbStreamEnd], None],
    ) -> _CameraRgbRegistration:
        if self._closed:
            self._raise(SimulationQueryErrorCode.CLOSED, "camera RGB subscription source is closed", entity_id)
        if type(token) is not str or not token or token in self._subscribers:
            raise ValueError("camera RGB subscription token is invalid or already active")
        if type(entity_id) is not str:
            raise SimulationQueryError(
                SimulationQueryErrorCode.INVALID_REQUEST,
                "entity_id must be a canonical sensors.* identifier",
            ) from None
        if type(max_rate_hz) is not float or not math.isfinite(max_rate_hz) or max_rate_hz <= 0.0:
            raise ValueError("camera RGB subscription max_rate_hz must be finite and positive")
        if not callable(publish):
            raise TypeError("camera RGB subscription publisher must be callable")

        snapshot = self._runtime.snapshot
        if snapshot.run_id != self._run_id:
            self._raise(SimulationQueryErrorCode.INTEGRITY, "camera RGB runtime identity changed", entity_id)
        if snapshot.state not in {RuntimeState.READY, RuntimeState.RUNNING, RuntimeState.PAUSED}:
            self._raise(
                SimulationQueryErrorCode.UNAVAILABLE,
                f"camera RGB subscription requires a prepared runtime, got {snapshot.state.value}",
                entity_id,
                snapshot.generation,
            )
        if snapshot.generation <= 0:
            self._raise(
                SimulationQueryErrorCode.UNAVAILABLE,
                "camera RGB subscription requires a committed generation",
                entity_id,
                snapshot.generation,
            )
        self.fence_generation(snapshot.generation)

        committed = self._runtime.committed_tick
        if committed is None or committed.generation != snapshot.generation:
            self._raise(
                SimulationQueryErrorCode.UNAVAILABLE,
                "camera RGB subscription requires a committed simulation tick",
                entity_id,
                snapshot.generation,
            )

        source = self._entities.get(entity_id)
        frame = None if source is None else source.last_frame
        if frame is None or (frame.generation, frame.sim_tick) != (committed.generation, committed.sim_tick):
            frame = self._capture(entity_id, snapshot.generation, timeout)
        if source is None:
            source = _EntitySource(entity_id=entity_id, subscribers={})
            self._entities[entity_id] = source
        source.last_frame = frame
        subscriber = _Subscriber(
            token=token,
            entity_id=entity_id,
            generation=snapshot.generation,
            max_rate_hz=max_rate_hz,
            publish=publish,
        )
        source.subscribers[token] = subscriber
        self._subscribers[token] = subscriber
        try:
            self._select(subscriber, frame, now=self._monotonic_now(), force=True)
        except BaseException:
            self.unsubscribe(token)
            raise
        return _CameraRgbRegistration(token, self._run_id, snapshot.generation, entity_id)

    def unsubscribe(self, token: str) -> bool:
        subscriber = self._subscribers.pop(token, None)
        if subscriber is None:
            return False
        source = self._entities.get(subscriber.entity_id)
        if source is not None:
            source.subscribers.pop(token, None)
            if not source.subscribers:
                # Release the broker's potentially large payload as soon as the
                # last consumer removes capture demand.
                self._entities.pop(subscriber.entity_id, None)
        return True

    def fence_generation(self, generation: int) -> None:
        if type(generation) is not int or generation <= 0:
            raise ValueError("camera RGB broker generation must be a positive exact integer")
        if self._generation == 0:
            self._generation = generation
            return
        if generation == self._generation:
            return
        if generation < self._generation:
            return
        self._generation_fences += 1
        previous = self._generation
        self._generation = generation
        self._timing = None
        self._timing_epoch = None
        self._end_all(
            SimulationQueryErrorCode.STALE_GENERATION,
            f"camera RGB subscription generation {previous} was replaced by generation {generation}",
        )

    def publish_latest_committed(self) -> None:
        """Capture only entities with due demand at the latest committed tick."""

        if self._closed or not self._subscribers:
            return
        committed = self._runtime.committed_tick
        if committed is None:
            return
        if committed.run_id != self._run_id:
            self._end_all(SimulationQueryErrorCode.INTEGRITY, "camera RGB runtime identity changed")
            return
        if committed.generation != self._generation:
            self.fence_generation(committed.generation)
            return

        now = self._monotonic_now()
        for entity_id, source in tuple(self._entities.items()):
            subscribers = tuple(source.subscribers.values())
            if not subscribers:
                continue
            if source.last_frame is not None and source.last_frame.sim_tick >= committed.sim_tick:
                continue
            due = tuple(
                subscriber
                for subscriber in subscribers
                if self._is_due(subscriber, committed.sim_tick, now)
            )
            self._rate_skips += len(subscribers) - len(due)
            if not due:
                continue
            try:
                frame = self._capture(entity_id, committed.generation, None)
            except SimulationQueryError as error:
                self._capture_failures += 1
                self._end_entity(
                    entity_id,
                    _CameraRgbStreamEnd(
                        code=error.code,
                        message=error.message,
                        run_id=self._run_id if error.run_id is None else error.run_id,
                        generation=committed.generation if error.generation is None else error.generation,
                        entity_id=entity_id,
                    ),
                )
                continue
            source.last_frame = frame
            selected_at = self._monotonic_now()
            for subscriber in tuple(source.subscribers.values()):
                if self._is_due(subscriber, frame.sim_tick, selected_at):
                    self._select(subscriber, frame, now=selected_at)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._timing = None
        self._end_all(SimulationQueryErrorCode.CLOSED, "camera RGB subscription source is closed")

    def _capture(self, entity_id: str, generation: int, timeout: float | None) -> CameraRgbFrame:
        try:
            service = self._service_port()
        except Exception as error:
            _scrub(error)
            self._raise(
                SimulationQueryErrorCode.UNAVAILABLE,
                "simulation camera query capability is unavailable",
                entity_id,
                generation,
            )
        if not isinstance(service, SimulationQueryService):
            self._raise(
                SimulationQueryErrorCode.UNAVAILABLE,
                "simulation camera query capability is unavailable",
                entity_id,
                generation,
            )
        self._query_calls += 1
        counters = self._timing
        if counters is not None:
            started = self._timing_clock()
        try:
            frame = service.camera_rgb(entity_id, timeout)
        except SimulationQueryError:
            raise
        except Exception as error:
            _scrub(error)
            self._raise(
                SimulationQueryErrorCode.UNAVAILABLE,
                "simulation camera query failed",
                entity_id,
                generation,
            )
        if counters is not None:
            elapsed = self._timing_clock() - started
        if (
            type(frame) is not CameraRgbFrame
            or frame.run_id != self._run_id
            or frame.generation != generation
            or frame.entity_id != entity_id
        ):
            self._raise(
                SimulationQueryErrorCode.INTEGRITY,
                "camera RGB frame metadata differs from its subscription fence",
                entity_id,
                generation,
            )
        self._frames_captured += 1
        if counters is not None:
            counters.record("camera_capture_query", elapsed)
        return frame

    def _select(
        self,
        subscriber: _Subscriber,
        frame: CameraRgbFrame,
        *,
        now: float,
        force: bool = False,
    ) -> None:
        if frame.sim_tick <= subscriber.last_selected_tick:
            return
        if not force and not self._is_due(subscriber, frame.sim_tick, now):
            self._rate_skips += 1
            return
        subscriber.last_selected_tick = frame.sim_tick
        subscriber.last_selected_monotonic_s = now
        counters = self._timing
        if counters is not None:
            started = self._timing_clock()
        subscriber.publish(frame)
        if counters is not None:
            counters.record("camera_fanout", self._timing_clock() - started)
        self._frame_deliveries += 1

    @staticmethod
    def _is_due(subscriber: _Subscriber, tick: int, monotonic_s: float) -> bool:
        if tick <= subscriber.last_selected_tick:
            return False
        previous = subscriber.last_selected_monotonic_s
        if previous is None:
            return True
        interval = 1.0 / subscriber.max_rate_hz
        return monotonic_s - previous + 1.0e-12 >= interval

    def _monotonic_now(self) -> float:
        value = self._clock()
        if type(value) not in {int, float} or not math.isfinite(float(value)) or float(value) < 0.0:
            raise RuntimeError("camera RGB broker monotonic clock returned an invalid value")
        return float(value)

    def _end_entity(self, entity_id: str, end: _CameraRgbStreamEnd) -> None:
        source = self._entities.pop(entity_id, None)
        if source is None:
            return
        for subscriber in tuple(source.subscribers.values()):
            self._subscribers.pop(subscriber.token, None)
            subscriber.publish(end)

    def _end_all(self, code: SimulationQueryErrorCode, message: str) -> None:
        subscribers = tuple(self._subscribers.values())
        self._subscribers.clear()
        self._entities.clear()
        for subscriber in subscribers:
            subscriber.publish(
                _CameraRgbStreamEnd(
                    code=code,
                    message=message,
                    run_id=self._run_id,
                    generation=subscriber.generation,
                    entity_id=subscriber.entity_id,
                )
            )

    def _raise(
        self,
        code: SimulationQueryErrorCode,
        message: str,
        entity_id: str,
        generation: int | None = None,
    ) -> NoReturn:
        raise SimulationQueryError(
            code,
            message,
            run_id=self._run_id,
            generation=generation,
            entity_id=entity_id,
        ) from None


def _scrub(error: BaseException) -> None:
    try:
        error.__traceback__ = None
        error.__cause__ = None
        error.__context__ = None
    except BaseException:
        return


__all__: tuple[str, ...] = ()
