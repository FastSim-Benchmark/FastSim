"""Private exact-once ownership ledger for one composed FastSim run."""

from __future__ import annotations

import asyncio
import inspect
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import IntEnum

from fastsim.api.snapshots import ApplicationFailureRecord


class CleanupOrder(IntEnum):
    """Frozen terminal cleanup order; larger values run first."""

    BROKER_CLOSE = 10
    RUNTIME_BUNDLE_CLOSE = 20
    PLUGIN_HOST_CLOSE = 30
    PLUGIN_GRANTS_REVOKE = 40
    PLUGIN_HOST_STOP = 50
    APPLICATION_KINEMATICS_CLOSE = 55
    RUNTIME_MONITOR_STOP = 60


class ApplicationLifecycleError(RuntimeError):
    """Portable aggregate raised after every applicable cleanup was attempted."""

    __slots__ = ("failures", "operation")

    def __init__(self, operation: str, failures: tuple[ApplicationFailureRecord, ...]) -> None:
        if type(operation) is not str or not operation:
            raise TypeError("application lifecycle operation must be an exact non-empty string")
        if not failures or any(type(item) is not ApplicationFailureRecord for item in failures):
            raise TypeError("application lifecycle failures must be a non-empty tuple")
        self.operation = operation
        self.failures = failures
        first = failures[0]
        suffix = "" if len(failures) == 1 else f" (+{len(failures) - 1} cleanup failures)"
        super().__init__(f"application {operation} failed: {first.error_type}: {first.message}{suffix}")
        self.__cause__ = None
        self.__context__ = None


_Closer = Callable[[], object | Awaitable[object]]
_DeadlineCloser = Callable[[float | None], object | Awaitable[object]]


@dataclass(slots=True)
class _OwnedCloser:
    name: str
    order: CleanupOrder
    sequence: int
    closer: _Closer | _DeadlineCloser
    deadline_aware: bool
    attempted: bool = False


class OwnershipLedger:
    """Own private closers without exposing the resources captured by them.

    Registration order never defines the cross-layer teardown contract.  The
    explicit :class:`CleanupOrder` does, while ``sequence`` gives deterministic
    reverse-acquisition ordering between resources in the same layer.
    """

    __slots__ = ("_closed", "_failures", "_lock", "_records", "_sequence")

    def __init__(self) -> None:
        self._records: list[_OwnedCloser] = []
        self._sequence = 0
        self._closed = False
        self._failures: tuple[ApplicationFailureRecord, ...] = ()
        self._lock = asyncio.Lock()

    def register(
        self,
        name: str,
        order: CleanupOrder,
        closer: _Closer | _DeadlineCloser,
        *,
        deadline_aware: bool = False,
    ) -> None:
        if type(name) is not str or not name:
            raise TypeError("owned closer name must be an exact non-empty string")
        if type(order) is not CleanupOrder:
            raise TypeError("owned closer order must be CleanupOrder")
        if not callable(closer):
            raise TypeError("owned closer must be callable")
        if type(deadline_aware) is not bool:
            raise TypeError("owned closer deadline_aware must be boolean")
        if self._closed:
            raise RuntimeError("cannot register a resource after ownership cleanup began")
        self._sequence += 1
        self._records.append(_OwnedCloser(name, order, self._sequence, closer, deadline_aware))

    async def close_all(self, *, deadline: float | None = None) -> tuple[ApplicationFailureRecord, ...]:
        """Attempt every closer once under one optional absolute wall deadline."""

        if deadline is not None:
            if type(deadline) not in {int, float} or not math.isfinite(float(deadline)):
                raise TypeError("ownership cleanup deadline must be finite numeric or None")
            absolute_deadline = float(deadline)
        else:
            absolute_deadline = None

        async with self._lock:
            if self._closed:
                return self._failures
            self._closed = True
            failures: list[ApplicationFailureRecord] = []
            records = sorted(
                self._records,
                key=lambda item: (int(item.order), item.sequence),
                reverse=True,
            )
            for record in records:
                if record.attempted:
                    continue
                record.attempted = True
                error: BaseException | None = None
                try:
                    if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
                        raise TimeoutError(f"owned closer {record.name!r} had no global terminal budget remaining")
                    outcome = record.closer(absolute_deadline) if record.deadline_aware else record.closer()
                    if inspect.isawaitable(outcome):
                        if absolute_deadline is None:
                            await outcome
                        else:
                            task = asyncio.ensure_future(outcome)
                            remaining = max(0.0, absolute_deadline - time.monotonic())
                            done, _ = await asyncio.wait((task,), timeout=remaining)
                            if not done:
                                task.cancel()
                                task.add_done_callback(_consume_cleanup_outcome)
                                raise TimeoutError(
                                    f"owned closer {record.name!r} exceeded the global terminal deadline"
                                )
                            task.result()
                except BaseException as caught:
                    error = caught
                if error is not None:
                    failures.append(
                        ApplicationFailureRecord.from_exception(
                            error,
                            operation=record.name,
                            fatal=True,
                        )
                    )
            self._failures = tuple(failures)
            return self._failures


def _consume_cleanup_outcome(task: asyncio.Future[object]) -> None:
    if task.cancelled():
        return
    try:
        task.exception()
    except BaseException:
        return


__all__ = (
    "ApplicationLifecycleError",
    "CleanupOrder",
    "OwnershipLedger",
)
