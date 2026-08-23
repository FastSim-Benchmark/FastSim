"""Owned asyncio event loop for one FastSim application run.

The public facade is deliberately synchronous while plugin lifecycle hooks are
asynchronous.  This module is the single bridge between those two worlds: one
instance owns one thread and one asyncio loop, and no submitted operation is
ever executed on a caller thread.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time
from collections.abc import Coroutine
from contextlib import suppress
from enum import StrEnum
from typing import Any, TypeVar

from fastsim.runtime._validation import normalize_timeout

_T = TypeVar("_T")
_DEFAULT_CLOSE_TIMEOUT_SECONDS = 5.0
_ERROR_MESSAGE_LIMIT = 1024
_ERROR_TYPE_LIMIT = 128
_RUN_ID_LIMIT = 256


class ApplicationLoopError(RuntimeError):
    """Base class for failures at the synchronous/application-loop boundary."""


class ApplicationLoopStateError(ApplicationLoopError):
    """The requested operation is not valid in the loop's current state."""


class ApplicationLoopThreadAffinityError(ApplicationLoopError):
    """A blocking operation was attempted from the application-loop thread."""


class ApplicationLoopTimeoutError(ApplicationLoopError):
    """A caller-side wait exceeded its timeout without cancelling owned work."""

    __slots__ = ("operation", "timeout_seconds")

    def __init__(self, operation: str, timeout_seconds: float) -> None:
        self.operation = _bounded_exact_text(operation, fallback="application operation", limit=128)
        self.timeout_seconds = timeout_seconds
        super().__init__(f"{self.operation} did not complete within {timeout_seconds:g} seconds")
        self.__cause__ = None
        self.__context__ = None


class ApplicationOperationError(ApplicationLoopError):
    """A submitted coroutine failed, represented only by portable text."""

    __slots__ = ("error_type", "message")

    def __init__(self, error_type: str, message: str) -> None:
        self.error_type = _bounded_exact_text(error_type, fallback="Exception", limit=_ERROR_TYPE_LIMIT)
        self.message = _bounded_exact_text(message, limit=_ERROR_MESSAGE_LIMIT)
        super().__init__(f"application operation failed: {self.error_type}: {self.message}")
        self.__cause__ = None
        self.__context__ = None


class ApplicationOperationCancelledError(ApplicationOperationError):
    """A submitted coroutine was cancelled during application shutdown."""

    def __init__(self) -> None:
        super().__init__("CancelledError", "application operation was cancelled")


class _LoopState(StrEnum):
    NEW = "new"
    STARTING = "starting"
    RUNNING = "running"
    CLOSING = "closing"
    FAILED = "failed"
    CLOSED = "closed"


class ApplicationEventLoop:
    """One explicitly started asyncio-loop thread owned by a single Run.

    ``submit`` is non-blocking and safe from any thread. ``run`` is the
    synchronous convenience boundary and therefore rejects calls made by the
    owner thread. A timeout from ``run`` abandons only the caller's wait; it
    intentionally leaves the submitted operation running.
    """

    __slots__ = (
        "_bridge_futures",
        "_bridge_lock",
        "_close_timeout_seconds",
        "_closed_event",
        "_ever_started",
        "_lock",
        "_loop",
        "_owner_thread_id",
        "_run_id",
        "_shutdown_completed",
        "_shutdown_started",
        "_started_event",
        "_startup_failure",
        "_state",
        "_terminal_event",
        "_terminal_failure",
        "_thread",
        "_thread_name",
    )

    def __init__(
        self,
        run_id: str,
        *,
        close_timeout_seconds: float = _DEFAULT_CLOSE_TIMEOUT_SECONDS,
    ) -> None:
        if type(run_id) is not str or not run_id or len(run_id) > _RUN_ID_LIMIT or "\x00" in run_id:
            raise TypeError("application loop run_id must be an exact non-empty bounded string")
        normalized_close_timeout = normalize_timeout(
            close_timeout_seconds,
            "application loop close timeout",
            allow_none=False,
            positive=True,
        )
        assert normalized_close_timeout is not None

        self._run_id = run_id
        self._close_timeout_seconds = normalized_close_timeout
        self._thread_name = f"fastsim-application-{run_id[:48]}"
        self._lock = threading.Lock()
        self._bridge_lock = threading.Lock()
        self._bridge_futures: set[concurrent.futures.Future[Any]] = set()
        self._started_event = threading.Event()
        self._closed_event = threading.Event()
        self._terminal_event = threading.Event()
        self._state = _LoopState.NEW
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._owner_thread_id: int | None = None
        self._ever_started = False
        self._startup_failure: tuple[str, str] | None = None
        self._shutdown_started = False
        self._shutdown_completed = False
        self._terminal_failure: tuple[str, str] | None = None

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def thread_id(self) -> int | None:
        """Return the stable owner identity once its thread has initialized."""

        with self._lock:
            return self._owner_thread_id

    @property
    def application_thread_id(self) -> int | None:
        """Explicit alias used when constructing public application snapshots."""

        return self.thread_id

    @property
    def started(self) -> bool:
        with self._lock:
            return self._ever_started

    @property
    def closed(self) -> bool:
        return self._closed_event.is_set()

    def start(self, timeout: float | None = None) -> None:
        """Create the dedicated thread and wait until its event loop is ready."""

        wait_timeout = _lifecycle_timeout(timeout, self._close_timeout_seconds, "application loop start timeout")
        leader = False
        thread: threading.Thread | None = None

        with self._lock:
            if self._state is _LoopState.RUNNING:
                return
            if self._state in {_LoopState.CLOSING, _LoopState.CLOSED}:
                raise ApplicationLoopStateError("a closing or closed application loop cannot be started")
            if self._state is _LoopState.FAILED:
                raise self._startup_state_error()
            if self._state is _LoopState.NEW:
                self._state = _LoopState.STARTING
                thread = threading.Thread(target=self._thread_main, name=self._thread_name, daemon=False)
                self._thread = thread
                leader = True

        if leader:
            assert thread is not None
            failure: tuple[str, str] | None = None
            try:
                thread.start()
            except BaseException as error:
                failure = _exception_data(error)
            if failure is not None:
                with self._lock:
                    self._startup_failure = failure
                    self._state = _LoopState.FAILED
                    self._started_event.set()
                    self._terminal_event.set()
                raise ApplicationOperationError(*failure)

        if not self._started_event.wait(wait_timeout):
            raise ApplicationLoopTimeoutError("application loop start", wait_timeout)

        with self._lock:
            if self._state is _LoopState.RUNNING:
                return
            if self._state is _LoopState.FAILED:
                raise self._startup_state_error()
            if self._state is _LoopState.CLOSING:
                raise ApplicationLoopStateError("application loop was closed while it was starting")
            if self._state is _LoopState.CLOSED:
                raise ApplicationLoopStateError("application loop exited while it was starting")
            raise ApplicationLoopStateError("application loop did not enter its running state")

    def submit(self, operation: Coroutine[Any, Any, _T]) -> concurrent.futures.Future[_T]:
        """Schedule one coroutine without exposing asyncio or raw failures.

        The returned concurrent future is deliberately detached from asyncio's
        bridge future. Cancelling it only abandons that caller's interest; the
        operation remains owned by this loop until completion or ``close``.
        """

        if not asyncio.iscoroutine(operation):
            raise TypeError("application loop submit requires a coroutine object")

        public_future: concurrent.futures.Future[_T] = concurrent.futures.Future()
        scheduling_failure: tuple[str, str] | None = None
        rejection: str | None = None

        with self._lock:
            loop = self._loop
            if self._state is not _LoopState.RUNNING or loop is None:
                rejection = f"application loop is not accepting work in state {self._state.value!r}"
            else:
                try:
                    bridge_future = asyncio.run_coroutine_threadsafe(operation, loop)
                except BaseException as error:
                    scheduling_failure = _exception_data(error)
                else:
                    with self._bridge_lock:
                        self._bridge_futures.add(bridge_future)
                    bridge_future.add_done_callback(lambda completed: self._complete_bridge(completed, public_future))

        if rejection is not None:
            _close_rejected_coroutine(operation)
            raise ApplicationLoopStateError(rejection)
        if scheduling_failure is not None:
            _close_rejected_coroutine(operation)
            raise ApplicationOperationError(*scheduling_failure)
        return public_future

    def run(self, operation: Coroutine[Any, Any, _T], timeout: float | None = None) -> _T:
        """Submit a coroutine and synchronously wait for its portable outcome."""

        if not asyncio.iscoroutine(operation):
            raise TypeError("application loop run requires a coroutine object")
        if self._is_owner_thread():
            _close_rejected_coroutine(operation)
            raise ApplicationLoopThreadAffinityError(
                "the application-loop owner cannot synchronously wait on its own loop"
            )

        try:
            wait_timeout = normalize_timeout(timeout, "application operation timeout")
        except (TypeError, ValueError):
            _close_rejected_coroutine(operation)
            raise

        future = self.submit(operation)
        del operation
        timed_out = False
        caller_cancelled = False
        try:
            return future.result(timeout=wait_timeout)
        except concurrent.futures.TimeoutError:
            timed_out = True
        except concurrent.futures.CancelledError:
            caller_cancelled = True

        if timed_out:
            assert wait_timeout is not None
            raise ApplicationLoopTimeoutError("application operation", wait_timeout)
        if caller_cancelled:
            raise ApplicationOperationCancelledError()
        raise AssertionError("unreachable application future state")

    def close(self, timeout: float | None = None) -> None:
        """Boundedly cancel residual work and terminate the owned thread.

        Closing is idempotent and safe when multiple caller threads race. The
        first caller owns shutdown; followers only wait for the same terminal
        event. Async generators and the loop's default executor are shut down
        before the thread is stopped on the normal path.
        """

        if self._is_owner_thread():
            raise ApplicationLoopThreadAffinityError(
                "the application-loop owner cannot synchronously close its own loop"
            )
        wait_timeout = _lifecycle_timeout(timeout, self._close_timeout_seconds, "application loop close timeout")
        deadline = time.monotonic() + wait_timeout
        leader = False

        with self._lock:
            if self._state is _LoopState.CLOSED:
                return
            if self._state is _LoopState.NEW:
                self._state = _LoopState.CLOSED
                self._started_event.set()
                self._closed_event.set()
                self._terminal_event.set()
                return
            if self._state is _LoopState.FAILED and (self._thread is None or not self._thread.is_alive()):
                if self._terminal_failure is not None:
                    raise ApplicationLoopStateError(
                        f"application loop terminated without a clean close: {self._terminal_failure[0]}: "
                        f"{self._terminal_failure[1]}"
                    )
                self._state = _LoopState.CLOSED
                self._closed_event.set()
                self._terminal_event.set()
                return
            if not self._shutdown_started:
                self._shutdown_started = True
                self._state = _LoopState.CLOSING
                leader = True

        if not leader:
            if not self._terminal_event.wait(_remaining(deadline)):
                raise ApplicationLoopTimeoutError("application loop close", wait_timeout)
            with self._lock:
                state = self._state
                terminal_failure = self._terminal_failure
            if state is _LoopState.CLOSED:
                return
            if terminal_failure is not None:
                raise ApplicationOperationError(*terminal_failure)
            raise ApplicationLoopStateError("application loop terminated without completing close")

        if not self._started_event.wait(_remaining(deadline)):
            self._force_stop()
            raise ApplicationLoopTimeoutError("application loop close", wait_timeout)

        with self._lock:
            loop = self._loop
            thread = self._thread

        shutdown_failure: tuple[str, str] | None = None
        shutdown_timed_out = False
        if loop is not None and not loop.is_closed():
            try:
                shutdown_future = asyncio.run_coroutine_threadsafe(self._shutdown(), loop)
            except BaseException as error:
                shutdown_failure = _exception_data(error)
            else:
                try:
                    shutdown_future.result(timeout=_shutdown_wait_budget(deadline, wait_timeout))
                except concurrent.futures.TimeoutError:
                    shutdown_timed_out = True
                except BaseException as error:
                    shutdown_failure = _exception_data(error)

        if shutdown_timed_out or shutdown_failure is not None:
            with self._lock:
                if shutdown_timed_out:
                    self._terminal_failure = (
                        "ApplicationLoopTimeoutError",
                        f"application loop cleanup exceeded {wait_timeout:g} seconds",
                    )
                else:
                    self._terminal_failure = shutdown_failure
            self._force_stop()
        else:
            _request_loop_stop(loop)

        if thread is not None and thread.is_alive():
            thread.join(_remaining(deadline))

        if thread is not None and thread.is_alive():
            with self._lock:
                self._terminal_failure = (
                    "ApplicationLoopTimeoutError",
                    f"application loop thread did not terminate within {wait_timeout:g} seconds",
                )
            self._force_stop()
            raise ApplicationLoopTimeoutError("application loop close", wait_timeout)
        if shutdown_timed_out:
            raise ApplicationLoopTimeoutError("application loop close", wait_timeout)
        if shutdown_failure is not None:
            raise ApplicationOperationError(*shutdown_failure)

    async def _shutdown(self) -> None:
        current = asyncio.current_task()
        pending = tuple(task for task in asyncio.all_tasks() if task is not current and not task.done())
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        loop = asyncio.get_running_loop()
        await loop.shutdown_asyncgens()
        await loop.shutdown_default_executor()
        # Let task/future chaining callbacks publish all terminal outcomes before
        # the caller is allowed to stop this event loop.
        await asyncio.sleep(0)
        with self._lock:
            self._shutdown_completed = True

    def _thread_main(self) -> None:
        loop: asyncio.AbstractEventLoop | None = None
        startup_failure: tuple[str, str] | None = None
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
        except BaseException as error:
            startup_failure = _exception_data(error)

        if startup_failure is not None or loop is None:
            with self._lock:
                self._startup_failure = startup_failure or ("RuntimeError", "event loop creation failed")
                self._state = _LoopState.FAILED
                self._started_event.set()
                self._terminal_event.set()
            return

        with self._lock:
            self._loop = loop
            self._owner_thread_id = threading.get_ident()
            self._ever_started = True
            if self._state is _LoopState.STARTING:
                self._state = _LoopState.RUNNING
        self._started_event.set()

        try:
            loop.run_forever()
        finally:
            _emergency_loop_cleanup(loop)
            with self._bridge_lock:
                residual_bridges = tuple(self._bridge_futures)
            for bridge in residual_bridges:
                bridge.cancel()
            asyncio.set_event_loop(None)
            loop.close()
            with self._lock:
                self._loop = None
                clean_close = self._shutdown_completed
                if clean_close:
                    self._state = _LoopState.CLOSED
                else:
                    self._state = _LoopState.FAILED
                    if self._terminal_failure is None:
                        self._terminal_failure = (
                            "ApplicationLoopStateError",
                            "application loop exited before cleanup completed",
                        )
            if clean_close:
                self._closed_event.set()
            self._terminal_event.set()

    def _force_stop(self) -> None:
        with self._lock:
            loop = self._loop
        _request_loop_stop(loop)

    def _complete_bridge(
        self,
        completed: concurrent.futures.Future[_T],
        public_future: concurrent.futures.Future[_T],
    ) -> None:
        _transfer_outcome(completed, public_future)
        with self._bridge_lock:
            self._bridge_futures.discard(completed)

    def _is_owner_thread(self) -> bool:
        with self._lock:
            owner_thread = self._thread
            state = self._state
        return (
            owner_thread is not None and state is not _LoopState.CLOSED and threading.current_thread() is owner_thread
        )

    def _startup_state_error(self) -> ApplicationLoopStateError:
        failure = self._startup_failure
        if failure is None:
            return ApplicationLoopStateError("application loop failed to start")
        return ApplicationLoopStateError(f"application loop failed to start: {failure[0]}: {failure[1]}")


def _lifecycle_timeout(value: float | None, default: float, label: str) -> float:
    if value is None:
        return default
    normalized = normalize_timeout(value, label, allow_none=False, positive=True)
    assert normalized is not None
    return normalized


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


def _shutdown_wait_budget(deadline: float, timeout: float) -> float:
    remaining = _remaining(deadline)
    force_stop_reserve = min(0.05, timeout * 0.25)
    return max(0.0, remaining - force_stop_reserve)


def _close_rejected_coroutine(operation: Coroutine[Any, Any, object]) -> None:
    with suppress(BaseException):
        operation.close()


def _request_loop_stop(loop: asyncio.AbstractEventLoop | None) -> None:
    if loop is None or loop.is_closed():
        return
    with suppress(BaseException):
        loop.call_soon_threadsafe(loop.stop)


def _emergency_loop_cleanup(loop: asyncio.AbstractEventLoop) -> None:
    """Best-effort finite cleanup after an unexpected or forced loop stop."""

    try:
        pending = tuple(task for task in asyncio.all_tasks(loop) if not task.done())
    except BaseException:
        return
    for task in pending:
        task.cancel()
    if not pending:
        return
    # A bounded number of turns lets normal cancellation ``finally`` blocks run
    # without allowing a cancellation-hostile task to trap the owner thread.
    for _ in range(3):
        if all(task.done() for task in pending):
            break
        try:
            loop.run_until_complete(asyncio.sleep(0))
        except BaseException:
            break


def _transfer_outcome(
    completed: concurrent.futures.Future[_T],
    public_future: concurrent.futures.Future[_T],
) -> None:
    outcome = _read_bridge_outcome(completed)
    if public_future.done():
        return
    kind = outcome[0]
    try:
        if kind == "success":
            public_future.set_result(outcome[1])
        elif kind == "cancelled":
            public_future.set_exception(ApplicationOperationCancelledError())
        else:
            public_future.set_exception(ApplicationOperationError(outcome[1], outcome[2]))
    except concurrent.futures.InvalidStateError:
        # A public caller may cancel its detached future concurrently. The
        # asyncio operation remains owned and its result was already consumed.
        pass


def _read_bridge_outcome(completed: concurrent.futures.Future[_T]) -> tuple[Any, ...]:
    try:
        return ("success", completed.result())
    except concurrent.futures.CancelledError:
        return ("cancelled",)
    except BaseException as error:
        error_type, message = _exception_data(error)
        return ("error", error_type, message)


def _exception_data(error: BaseException) -> tuple[str, str]:
    try:
        name = type.__getattribute__(type(error), "__name__")
    except BaseException:
        name = "Exception"
    try:
        rendered = str(error)
        rendered = str.__str__(rendered)
    except BaseException:
        rendered = "<unprintable exception>"
    return (
        _bounded_exact_text(name, fallback="Exception", limit=_ERROR_TYPE_LIMIT),
        _bounded_exact_text(rendered, limit=_ERROR_MESSAGE_LIMIT),
    )


def _bounded_exact_text(value: object, *, fallback: str = "", limit: int) -> str:
    try:
        text = str.__str__(value) if isinstance(value, str) else fallback
    except BaseException:
        text = fallback
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return f"{text[: limit - 1]}…"


__all__ = (
    "ApplicationEventLoop",
    "ApplicationLoopError",
    "ApplicationLoopStateError",
    "ApplicationLoopThreadAffinityError",
    "ApplicationLoopTimeoutError",
    "ApplicationOperationCancelledError",
    "ApplicationOperationError",
)
