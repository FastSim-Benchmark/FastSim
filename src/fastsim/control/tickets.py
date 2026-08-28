"""Thread-safe request and long-lived chunk tickets."""

from __future__ import annotations

import asyncio
import math
import threading
from collections.abc import Callable
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from typing import Generic, Protocol, TypeVar, cast, runtime_checkable

from .contracts import ChunkResult, ChunkStatus
from .errors import ControlTicketTimeoutError, ControlValidationError, _portable_control_error

T = TypeVar("T")
_UNSET = object()


class ControlOperationTicket(Generic[T]):
    """Control-owned authority outcome without exposing a Runtime ticket.

    Runtime mailbox tickets remain an executor implementation detail. Expected
    control rejections complete this ticket as failures without escaping from an
    authority command and without transitioning Runtime itself to FAILED.
    """

    def __init__(self, operation: str = "control.operation") -> None:
        if not isinstance(operation, str) or not operation:
            raise ControlValidationError("control operation ticket requires operation")
        self._operation = operation
        self._condition = threading.Condition()
        self._value: object = _UNSET
        self._error: BaseException | None = None
        self._callbacks: list[Callable[[ControlOperationTicket[T]], None]] = []

    @property
    def done(self) -> bool:
        with self._condition:
            return self._value is not _UNSET or self._error is not None

    def result(self, timeout: float | None = None) -> T:
        timeout = _normalize_timeout(timeout)
        error: BaseException | None = None
        with self._condition:
            if not self._condition.wait_for(
                lambda: self._value is not _UNSET or self._error is not None,
                timeout,
            ):
                raise ControlTicketTimeoutError("control authority operation exceeded caller timeout")
            if self._error is not None:
                error = self._error
            else:
                return cast(T, self._value)
        assert error is not None
        raise _portable_control_error(error, operation=self._operation)

    async def async_result(self, timeout: float | None = None) -> T:
        return await asyncio.to_thread(self.result, timeout)

    def _succeed(self, value: T) -> bool:
        callbacks: tuple[Callable[[ControlOperationTicket[T]], None], ...]
        with self._condition:
            if self._value is not _UNSET or self._error is not None:
                return False
            self._value = value
            self._condition.notify_all()
            callbacks, self._callbacks = tuple(self._callbacks), []
        self._dispatch_internal_callbacks(callbacks)
        return True

    def _fail(self, error: BaseException) -> bool:
        if not isinstance(error, BaseException):
            raise TypeError("control operation failure must be BaseException")
        portable = _portable_control_error(error, operation=self._operation)
        callbacks: tuple[Callable[[ControlOperationTicket[T]], None], ...]
        with self._condition:
            if self._value is not _UNSET or self._error is not None:
                return False
            self._error = portable
            self._condition.notify_all()
            callbacks, self._callbacks = tuple(self._callbacks), []
        self._dispatch_internal_callbacks(callbacks)
        return True

    def _add_done_callback(self, callback: Callable[[ControlOperationTicket[T]], None]) -> None:
        """Attach a contained core callback without exposing native futures."""

        if not callable(callback):
            raise TypeError("control operation callback must be callable")
        with self._condition:
            if self._value is _UNSET and self._error is None:
                self._callbacks.append(callback)
                return
        self._dispatch_internal_callbacks((callback,))

    def _dispatch_internal_callbacks(
        self,
        callbacks: tuple[Callable[[ControlOperationTicket[T]], None], ...],
    ) -> None:
        for callback in callbacks:
            try:
                callback(self)
            except BaseException:
                # Core ownership callbacks must never pierce Runtime authority
                # or the ControlChunkExecutor coordination thread.
                continue


@dataclass(frozen=True, slots=True)
class ChunkProgress:
    chunk_id: str
    session_id: str
    status: ChunkStatus
    accepted_sequence: int | None
    accepted_tick: int | None
    scheduled_tick: int | None
    started_tick: int | None
    latest_applied_tick: int | None
    planned_frames: int
    applied_frames: int
    applied_batches: int

    def __post_init__(self) -> None:
        if not isinstance(self.chunk_id, str) or not self.chunk_id:
            raise ControlValidationError("chunk progress requires chunk_id")
        if not isinstance(self.session_id, str) or not self.session_id:
            raise ControlValidationError("chunk progress requires session_id")
        try:
            status = self.status if isinstance(self.status, ChunkStatus) else ChunkStatus(self.status)
        except (TypeError, ValueError) as error:
            raise ControlValidationError("chunk progress status is invalid") from error
        object.__setattr__(self, "status", status)
        counters = (
            self.accepted_sequence,
            self.accepted_tick,
            self.scheduled_tick,
            self.started_tick,
            self.latest_applied_tick,
        )
        if any(
            value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0)
            for value in counters
        ):
            raise ControlValidationError("chunk progress lifecycle counters are invalid")
        if self.accepted_sequence is not None and self.accepted_sequence == 0:
            raise ControlValidationError("chunk progress accepted sequence must be positive")
        counts = (self.planned_frames, self.applied_frames, self.applied_batches)
        if any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for value in counts):
            raise ControlValidationError("chunk progress frame counts must be non-negative integers")
        if self.planned_frames <= 0 or self.applied_frames > self.planned_frames:
            raise ControlValidationError("chunk progress frame counts are inconsistent")


@runtime_checkable
class ChunkCompletionSink(Protocol):
    """Core-only non-blocking handoff to ControlChunkExecutor's result dispatcher."""

    def publish(self, ticket: ChunkTicket) -> None: ...


class ChunkTicket:
    """Execution ticket completed only by authority/post-commit control code.

    Caller wait deadlines never mutate the ticket.  Cancellation is requested
    through ``ControlSession.cancel`` so it can linearize on Runtime authority.
    """

    def __init__(
        self,
        *,
        chunk_id: str,
        session_id: str,
        generation: int,
        planned_frames: int,
        completion_sink: ChunkCompletionSink | None = None,
    ) -> None:
        if not isinstance(chunk_id, str) or not chunk_id:
            raise ControlValidationError("chunk ticket requires chunk_id")
        if not isinstance(session_id, str) or not session_id:
            raise ControlValidationError("chunk ticket requires session_id")
        if not isinstance(generation, int) or isinstance(generation, bool) or generation <= 0:
            raise ControlValidationError("chunk ticket generation must be positive")
        if not isinstance(planned_frames, int) or isinstance(planned_frames, bool) or planned_frames <= 0:
            raise ControlValidationError("chunk ticket planned_frames must be positive")
        self.chunk_id = chunk_id
        self.session_id = session_id
        self.generation = generation
        self._planned_frames = planned_frames
        self._status = ChunkStatus.PENDING
        self._accepted_sequence: int | None = None
        self._accepted_tick: int | None = None
        self._scheduled_tick: int | None = None
        self._started_tick: int | None = None
        self._latest_applied_tick: int | None = None
        self._applied_frames = 0
        self._applied_batches = 0
        self._result: ChunkResult | None = None
        self._condition = threading.Condition()
        self._progress_waiters = 0
        self._callbacks: list[Callable[[ChunkTicket], None]] = []
        self._completion_sink = completion_sink
        self._dispatch_scheduled = False

    @property
    def status(self) -> ChunkStatus:
        with self._condition:
            return self._status

    @property
    def done(self) -> bool:
        with self._condition:
            return self._result is not None

    @property
    def progress(self) -> ChunkProgress:
        with self._condition:
            return self._progress_locked()

    def add_done_callback(self, callback: Callable[[ChunkTicket], None]) -> None:
        if not callable(callback):
            raise TypeError("chunk ticket callback must be callable")
        schedule = False
        with self._condition:
            self._callbacks.append(callback)
            if self._result is not None and not self._dispatch_scheduled:
                self._dispatch_scheduled = True
                schedule = True
        if schedule:
            self._publish_completion()

    def result(self, timeout: float | None = None) -> ChunkResult:
        timeout = _normalize_timeout(timeout)
        with self._condition:
            if not self._condition.wait_for(lambda: self._result is not None, timeout):
                raise ControlTicketTimeoutError(f"chunk {self.chunk_id!r} did not finish before caller timeout")
            return cast(ChunkResult, self._result)

    async def async_result(self, timeout: float | None = None) -> ChunkResult:
        return await asyncio.to_thread(self.result, timeout)

    def wait_for_applied_frames(
        self,
        minimum_applied_frames: int,
        timeout: float | None = None,
    ) -> ChunkProgress:
        """Wait until a frame threshold is reached or execution becomes terminal.

        A terminal result may contain fewer frames than the requested threshold;
        callers receive that terminal progress immediately and decide whether it is
        an expected early completion. Waiting never mutates or cancels execution.
        """

        if (
            not isinstance(minimum_applied_frames, int)
            or isinstance(minimum_applied_frames, bool)
            or minimum_applied_frames <= 0
            or minimum_applied_frames > self._planned_frames
        ):
            raise ControlValidationError(
                "minimum_applied_frames must be a positive integer within the planned frame count"
            )
        timeout = _normalize_timeout(timeout)
        with self._condition:
            self._progress_waiters += 1
            try:
                if not self._condition.wait_for(
                    lambda: self._applied_frames >= minimum_applied_frames or self._result is not None,
                    timeout,
                ):
                    raise ControlTicketTimeoutError(
                        f"chunk {self.chunk_id!r} did not reach {minimum_applied_frames} applied frames "
                        "before caller timeout"
                    )
                return self._progress_locked()
            finally:
                self._progress_waiters -= 1

    async def wait_for_applied_frames_async(
        self,
        minimum_applied_frames: int,
        timeout: float | None = None,
    ) -> ChunkProgress:
        """Asynchronously wait for an applied-frame threshold or terminal state."""

        return await asyncio.to_thread(self.wait_for_applied_frames, minimum_applied_frames, timeout)

    def _mark_queued(self, *, accepted_sequence: int, accepted_tick: int) -> None:
        if not isinstance(accepted_sequence, int) or isinstance(accepted_sequence, bool) or accepted_sequence <= 0:
            raise ValueError("accepted_sequence must be positive")
        if not isinstance(accepted_tick, int) or isinstance(accepted_tick, bool) or accepted_tick < 0:
            raise ValueError("accepted_tick must be non-negative")
        with self._condition:
            if self._status is not ChunkStatus.PENDING:
                raise RuntimeError("chunk ticket can be queued only once")
            self._accepted_sequence = accepted_sequence
            self._accepted_tick = accepted_tick
            self._status = ChunkStatus.QUEUED

    def _mark_scheduled(self, *, scheduled_tick: int) -> None:
        if not isinstance(scheduled_tick, int) or isinstance(scheduled_tick, bool) or scheduled_tick < 0:
            raise ValueError("scheduled_tick must be non-negative")
        with self._condition:
            if self._status is not ChunkStatus.QUEUED:
                raise RuntimeError("only a queued chunk ticket can be scheduled")
            self._scheduled_tick = scheduled_tick
            self._status = ChunkStatus.SCHEDULED

    def _mark_running(self, *, started_tick: int) -> None:
        if not isinstance(started_tick, int) or isinstance(started_tick, bool) or started_tick < 0:
            raise ValueError("started_tick must be non-negative")
        with self._condition:
            if self._status is not ChunkStatus.SCHEDULED:
                raise RuntimeError("only a scheduled chunk ticket can start")
            self._started_tick = started_tick
            self._status = ChunkStatus.RUNNING

    def _record_applied(self, *, tick: int, newly_applied_frames: int) -> None:
        if not isinstance(tick, int) or isinstance(tick, bool) or tick < 0:
            raise ValueError("applied tick must be non-negative")
        if (
            not isinstance(newly_applied_frames, int)
            or isinstance(newly_applied_frames, bool)
            or newly_applied_frames < 0
        ):
            raise ValueError("newly_applied_frames must be non-negative")
        with self._condition:
            if self._status is not ChunkStatus.RUNNING:
                raise RuntimeError("only a running chunk can record applied control")
            self._latest_applied_tick = tick
            self._applied_frames += newly_applied_frames
            self._applied_batches += 1
            if self._applied_frames > self._planned_frames:
                raise RuntimeError("chunk ticket applied frame count exceeded its plan")
            if newly_applied_frames > 0 and self._progress_waiters:
                self._condition.notify_all()

    def _finish(self, result: ChunkResult) -> bool:
        if not isinstance(result, ChunkResult):
            raise TypeError("chunk ticket result must be ChunkResult")
        if (result.chunk_id, result.session_id) != (self.chunk_id, self.session_id):
            raise ValueError("chunk result identity does not match ticket")
        schedule = False
        with self._condition:
            if self._result is not None:
                return False
            self._result = result
            self._status = result.status
            self._condition.notify_all()
            if self._callbacks and not self._dispatch_scheduled:
                self._dispatch_scheduled = True
                schedule = True
        if schedule:
            self._publish_completion()
        return True

    def _progress_locked(self) -> ChunkProgress:
        return ChunkProgress(
            chunk_id=self.chunk_id,
            session_id=self.session_id,
            status=self._status,
            accepted_sequence=self._accepted_sequence,
            accepted_tick=self._accepted_tick,
            scheduled_tick=self._scheduled_tick,
            started_tick=self._started_tick,
            latest_applied_tick=self._latest_applied_tick,
            planned_frames=self._planned_frames,
            applied_frames=self._applied_frames,
            applied_batches=self._applied_batches,
        )

    def _publish_completion(self) -> None:
        sink = self._completion_sink
        if sink is None:
            return
        try:
            sink.publish(self)
        except Exception:
            # Authority completion must not be pierced by result-dispatch
            # infrastructure. The ticket result remains queryable and callbacks
            # can still be drained explicitly by coordination code.
            with self._condition:
                self._dispatch_scheduled = False

    def _dispatch_callbacks(self) -> tuple[BaseException, ...]:
        """Run public callbacks outside authority and isolate every failure."""

        with self._condition:
            callbacks = tuple(self._callbacks)
            self._callbacks.clear()
            self._dispatch_scheduled = False
        failures: list[BaseException] = []
        for callback in callbacks:
            try:
                callback(self)
            except BaseException as error:
                failures.append(error)
        return tuple(failures)


class ControlRequest(Generic[T]):
    """One bounded-coordination request accepted by ControlChunkExecutor's loop."""

    def __init__(self, future: Future[T], operation: str = "control.request"):
        if not isinstance(future, Future):
            raise TypeError("control request requires concurrent.futures.Future")
        if not isinstance(operation, str) or not operation:
            raise ControlValidationError("control request requires operation")
        self._future = future
        self._operation = operation

    @classmethod
    def pending(cls, operation: str = "control.request") -> tuple[ControlRequest[T], Future[T]]:
        future: Future[T] = Future()
        return cls(future, operation), future

    @classmethod
    def completed(cls, result: T, operation: str = "control.request") -> ControlRequest[T]:
        future: Future[T] = Future()
        future.set_result(result)
        return cls(future, operation)

    @classmethod
    def failed(cls, error: BaseException, operation: str = "control.request") -> ControlRequest[T]:
        future: Future[T] = Future()
        future.set_exception(_portable_control_error(error, operation=operation))
        return cls(future, operation)

    @property
    def done(self) -> bool:
        return self._future.done()

    def _add_done_callback(self, callback: Callable[[ControlRequest[T]], None]) -> None:
        """Attach a contained core callback without exposing the Future."""

        if not callable(callback):
            raise TypeError("control request callback must be callable")

        def dispatch(_: Future[T]) -> None:
            try:
                callback(self)
            except BaseException:
                # Coordination ownership callbacks are best-effort triggers;
                # their implementations retain any required recovery state.
                return

        self._future.add_done_callback(dispatch)

    def result(self, timeout: float | None = None) -> T:
        timeout = _normalize_timeout(timeout)
        failure: BaseException | None = None
        try:
            return self._future.result(timeout)
        except FutureTimeoutError as error:
            del error
            failure = ControlTicketTimeoutError("control coordination request exceeded caller timeout")
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as error:
            failure = _portable_control_error(error, operation=self._operation)
        assert failure is not None
        raise failure

    async def async_result(self, timeout: float | None = None) -> T:
        timeout = _normalize_timeout(timeout)
        wrapped = asyncio.wrap_future(self._future)
        failure: BaseException | None = None
        try:
            if timeout is None:
                return await asyncio.shield(wrapped)
            return await asyncio.wait_for(asyncio.shield(wrapped), timeout)
        except asyncio.CancelledError:
            raise
        except TimeoutError as error:
            del error
            failure = ControlTicketTimeoutError("control coordination request exceeded caller timeout")
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as error:
            failure = _portable_control_error(error, operation=self._operation)
        assert failure is not None
        raise failure


def _normalize_timeout(timeout: float | None) -> float | None:
    if timeout is None:
        return None
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
        raise ValueError("timeout must be finite, non-negative, and within the platform wait range")
    try:
        converted = float.__float__(timeout) if isinstance(timeout, float) else float(int.__int__(timeout))
    except (OverflowError, TypeError, ValueError) as error:
        raise ValueError("timeout must be finite, non-negative, and within the platform wait range") from error
    if not math.isfinite(converted) or converted < 0.0 or converted > threading.TIMEOUT_MAX:
        raise ValueError("timeout must be finite, non-negative, and within the platform wait range")
    return converted


__all__ = (
    "ChunkCompletionSink",
    "ChunkProgress",
    "ChunkTicket",
    "ControlOperationTicket",
    "ControlRequest",
)
