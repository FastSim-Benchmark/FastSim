"""Thread-safe tickets for bounded runtime mailbox requests."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Generic, TypeVar, cast

from ._validation import normalize_timeout
from .contracts import TicketState
from .errors import (
    RuntimeCommandError,
    RuntimeKernelError,
    TicketCancelledError,
    TicketExpiredError,
    TicketTimeoutError,
)

T = TypeVar("T")
_TERMINAL = {
    TicketState.SUCCEEDED,
    TicketState.FAILED,
    TicketState.CANCELLED,
    TicketState.EXPIRED,
    TicketState.TIMED_OUT,
}


class RuntimeTicket(Generic[T]):
    """A single authority request with explicit cancel and timeout boundaries."""

    def __init__(
        self,
        operation: str,
        *,
        ticket_id: int,
        submission_sequence: int,
        generation: int,
        cancellation_token: object | None = None,
        on_terminal: Callable[[RuntimeTicket[T]], None] | None = None,
    ):
        self.ticket_id = ticket_id
        self.operation = operation
        self.submission_sequence = submission_sequence
        self.generation = generation
        self.execution_sequence: int | None = None
        self._state = TicketState.PENDING
        self._result: T | None = None
        self._error: BaseException | None = None
        self._condition = threading.Condition()
        self._cancellation_token = cancellation_token
        self._on_terminal = on_terminal

    def _accept(self, submission_sequence: int) -> None:
        if submission_sequence <= 0:
            raise ValueError("submission sequence must be positive")
        with self._condition:
            if self.submission_sequence != 0:
                raise RuntimeError("runtime ticket was accepted more than once")
            self.submission_sequence = submission_sequence

    @property
    def state(self) -> TicketState:
        with self._condition:
            return self._state

    @property
    def done(self) -> bool:
        return self.state in _TERMINAL

    def cancel(self) -> bool:
        notify = False
        with self._condition:
            if self._state is TicketState.PENDING:
                self._state = TicketState.CANCELLED
                self._condition.notify_all()
                notify = True
            elif self._state is TicketState.RUNNING and self._cancellation_token is not None:
                return bool(self._cancellation_token._request())
            else:
                return False
        if notify:
            self._notify_terminal()
        return True

    @property
    def cancellation_requested(self) -> bool:
        token = self._cancellation_token
        return bool(token is not None and token.requested)

    def _begin(self, execution_sequence: int) -> bool:
        with self._condition:
            if self._state is not TicketState.PENDING:
                return False
            self.execution_sequence = execution_sequence
            self._state = TicketState.RUNNING
            return True

    def _succeed(self, result: T) -> None:
        notify = False
        with self._condition:
            if self._state is TicketState.RUNNING:
                self._result = result
                self._state = TicketState.SUCCEEDED
                self._condition.notify_all()
                notify = True
        if notify:
            self._notify_terminal()

    def _cancel_running(self) -> None:
        notify = False
        with self._condition:
            if self._state is TicketState.RUNNING:
                self._state = TicketState.CANCELLED
                self._condition.notify_all()
                notify = True
        if notify:
            self._notify_terminal()

    def _fail(self, error: BaseException) -> None:
        notify = False
        with self._condition:
            if self._state in {TicketState.PENDING, TicketState.RUNNING}:
                self._error = error
                self._state = TicketState.FAILED
                self._condition.notify_all()
                notify = True
        if notify:
            self._notify_terminal()

    def _expire_if_pending(self) -> bool:
        notify = False
        with self._condition:
            if self._state is not TicketState.PENDING:
                return False
            self._state = TicketState.EXPIRED
            self._condition.notify_all()
            notify = True
        if notify:
            self._notify_terminal()
        return True

    def _notify_terminal(self) -> None:
        callback = self._on_terminal
        if callback is not None:
            callback(self)

    def result(self, timeout: float | None = None) -> T:
        timeout = normalize_timeout(timeout, "runtime ticket result timeout")
        with self._condition:
            completed = self._condition.wait_for(lambda: self._state in _TERMINAL, timeout)
            if not completed:
                raise TicketTimeoutError(f"runtime operation {self.operation!r} exceeded its caller deadline")
            state = self._state
            if state is TicketState.SUCCEEDED:
                return cast(T, self._result)
            if state is TicketState.CANCELLED:
                raise TicketCancelledError(f"runtime operation {self.operation!r} was cancelled")
            if state is TicketState.EXPIRED:
                raise TicketExpiredError(f"runtime operation {self.operation!r} expired before execution")
            if state is TicketState.TIMED_OUT:
                raise TicketTimeoutError(f"runtime operation {self.operation!r} timed out")
            assert self._error is not None
            if isinstance(self._error, RuntimeKernelError):
                raise self._error
            raise RuntimeCommandError(self.operation, self._error) from self._error


def completed_ticket(operation: str, result: T) -> RuntimeTicket[T]:
    ticket: RuntimeTicket[T] = RuntimeTicket(
        operation,
        ticket_id=0,
        submission_sequence=0,
        generation=0,
    )
    ticket._begin(0)
    ticket._succeed(result)
    return ticket
