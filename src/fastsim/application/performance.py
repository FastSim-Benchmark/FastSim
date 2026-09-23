"""Owner-loop, demand-created performance observation leases."""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Callable

from fastsim.runtime import RuntimeSnapshot, RuntimeState, SimulationQueryError, SimulationQueryErrorCode

_OBSERVER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_MAX_OBSERVERS = 64
_MAX_LEASE_SECONDS = 5.0
_EXPIRY_TIMEOUT_SECONDS = 0.25
_DISABLE_RETRY_SECONDS = 1.0


def _performance_observer_id(value: str) -> str:
    if type(value) is not str or _OBSERVER_ID.fullmatch(value) is None:
        raise ValueError("performance observer_id must be a bounded canonical identifier")
    return value


def _performance_lease_seconds(value: float) -> float:
    if type(value) not in {float, int} or not math.isfinite(value) or not 0.0 < value <= _MAX_LEASE_SECONDS:
        raise ValueError("performance observation lease_seconds must be finite and in (0, 5]")
    return float(value)


class _PerformanceObservationLeases:
    """One timer only while observed or retrying a failed disable; no worker/task.

    Every method is synchronous and confined to the existing composition owner
    loop. Renewals update a local deadline only; native control happens solely
    on first activation, final release, or a failed-disable retry.
    """

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        snapshot: Callable[[], RuntimeSnapshot],
        control: Callable[[bool, float | None], None],
        report_failure: Callable[[BaseException], None],
    ) -> None:
        self._loop = loop
        self._snapshot = snapshot
        self._control = control
        self._report_failure = report_failure
        self._observers: dict[str, float] = {}
        self._timer: asyncio.TimerHandle | None = None
        self._generation = 0
        self._possibly_enabled = False
        self._closed = False

    def observe(self, observer_id: str, lease_seconds: float, timeout: float | None) -> None:
        observer_id = _performance_observer_id(observer_id)
        lease_seconds = _performance_lease_seconds(lease_seconds)
        current = self._snapshot()
        if self._closed or current.state not in {RuntimeState.READY, RuntimeState.RUNNING, RuntimeState.PAUSED}:
            raise SimulationQueryError(
                SimulationQueryErrorCode.CLOSED if self._closed else SimulationQueryErrorCode.UNAVAILABLE,
                "performance observation requires an already prepared Run",
                run_id=current.run_id,
                generation=current.generation,
            ) from None
        if current.generation != self._generation:
            self._observers.clear()
            self._generation = current.generation
        now = self._loop.time()
        self._observers = {key: expiry for key, expiry in self._observers.items() if expiry > now}
        if observer_id not in self._observers and len(self._observers) >= _MAX_OBSERVERS:
            raise SimulationQueryError(
                SimulationQueryErrorCode.UNAVAILABLE,
                "performance observation capacity is exhausted",
                run_id=current.run_id,
                generation=current.generation,
            ) from None
        if not self._observers:
            if self._possibly_enabled:
                self._disable(timeout)
            self._possibly_enabled = True  # A timed-out command may still finish natively.
            try:
                self._control(True, timeout)
            except BaseException as error:
                if isinstance(error, SimulationQueryError) and error.code is SimulationQueryErrorCode.UNSUPPORTED:
                    self._possibly_enabled = False
                else:
                    self._report_failure(error)
                self._arm()
                raise
        self._observers[observer_id] = now + lease_seconds
        self._arm()

    def stop(self, observer_id: str, timeout: float | None) -> None:
        observer_id = _performance_observer_id(observer_id)
        self._observers.pop(observer_id, None)
        try:
            if not self._observers and self._possibly_enabled:
                self._disable(timeout)
        finally:
            self._arm()

    def fence_generation(self, generation: int) -> None:
        if generation == self._generation:
            return
        self._observers.clear()
        self._generation = generation
        try:
            if self._possibly_enabled:
                self._disable(_EXPIRY_TIMEOUT_SECONDS)
        except BaseException:
            # Failure was reported; keep the retry timer without failing reset.
            pass
        self._arm()

    def close(self, deadline: float | None = None) -> None:
        self._closed = True
        self._observers.clear()
        self._cancel_timer()
        if self._possibly_enabled:
            timeout = _EXPIRY_TIMEOUT_SECONDS if deadline is None else max(0.0, deadline - self._loop.time())
            # OwnershipLedger reports a failure and still closes the World.
            self._disable(timeout)

    def _disable(self, timeout: float | None) -> None:
        try:
            self._control(False, timeout)
        except BaseException as error:
            self._report_failure(error)
            raise
        self._possibly_enabled = False

    def _cancel_timer(self) -> None:
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()

    def _arm(self) -> None:
        self._cancel_timer()
        if self._closed:
            return
        if self._observers:
            delay = max(0.0, min(self._observers.values()) - self._loop.time())
        elif self._possibly_enabled:
            delay = _DISABLE_RETRY_SECONDS
        else:
            return
        self._timer = self._loop.call_later(delay, self._expire)

    def _expire(self) -> None:
        self._timer = None
        now = self._loop.time()
        self._observers = {key: expiry for key, expiry in self._observers.items() if expiry > now}
        try:
            if not self._observers and self._possibly_enabled:
                self._disable(_EXPIRY_TIMEOUT_SECONDS)
        except BaseException:
            pass  # _disable reports the bounded public failure; _arm retries it.
        self._arm()
