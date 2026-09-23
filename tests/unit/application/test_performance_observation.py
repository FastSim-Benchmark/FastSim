from __future__ import annotations

from dataclasses import replace

import pytest

from fastsim.application.performance import _PerformanceObservationLeases
from fastsim.runtime import RuntimeSnapshot, RuntimeState, SimulationQueryError, SimulationQueryErrorCode


class _Handle:
    def __init__(self, deadline, callback):
        self.deadline = deadline
        self.callback = callback
        self.cancelled = False

    def cancel(self):
        self.cancelled = True


class _Loop:
    now = 0.0

    def __init__(self):
        self.handles = []

    def time(self):
        return self.now

    def call_later(self, delay, callback):
        handle = _Handle(self.now + delay, callback)
        self.handles.append(handle)
        return handle

    def advance(self, now):
        self.now = now
        for handle in tuple(self.handles):
            if not handle.cancelled and handle.deadline <= now:
                handle.cancelled = True
                handle.callback()


def _manager(control=None):
    loop = _Loop()
    calls = []
    failures = []
    current = [RuntimeSnapshot("lease-run", RuntimeState.RUNNING, 10, 1.0, 0.0, 1)]
    manager = _PerformanceObservationLeases(
        loop=loop,
        snapshot=lambda: current[0],
        control=control or (lambda enabled, timeout: calls.append(enabled)),
        report_failure=failures.append,
    )
    return manager, loop, calls, failures, current


def test_default_off_renew_multiple_observers_and_final_release_have_one_timer_only():
    manager, loop, calls, failures, _ = _manager()
    assert manager._timer is None and not loop.handles and not calls
    manager.observe("one", 5, 1)
    loop.advance(1)
    manager.observe("one", 5, 1)
    manager.observe("two", 2, 1)
    assert calls == [True]
    assert sum(not handle.cancelled for handle in loop.handles) == 1
    loop.advance(3)
    assert calls == [True] and set(manager._observers) == {"one"}
    manager.stop("absent", 1)
    assert calls == [True]
    manager.stop("one", 1)
    manager.stop("one", 1)
    assert calls == [True, False]
    assert manager._timer is None and not failures
    assert not any(not handle.cancelled for handle in loop.handles)


def test_expiry_disables_while_runtime_is_still_running_and_clears_timer():
    manager, loop, calls, _, current = _manager()
    manager.observe("one", 5, 1)
    loop.advance(4.999)
    assert calls == [True]
    loop.advance(5)
    assert calls == [True, False]
    assert current[0].state is RuntimeState.RUNNING
    assert manager._timer is None and not manager._observers


@pytest.mark.parametrize("duration", [0, -1, 5.001, True, float("nan"), float("inf"), "5"])
def test_invalid_lease_cannot_enable_or_create_timer(duration):
    manager, loop, calls, _, _ = _manager()
    with pytest.raises(ValueError):
        manager.observe("one", duration, 1)
    assert not calls and not loop.handles


@pytest.mark.parametrize("observer", ["", "a" * 129, "bad id", "x\x00", 1])
def test_invalid_observer_cannot_enable(observer):
    manager, loop, calls, _, _ = _manager()
    with pytest.raises(ValueError):
        manager.observe(observer, 1, 1)
    assert not calls and not loop.handles


def test_bounded_capacity_does_not_toggle_or_discard_live_observers():
    manager, _, calls, _, _ = _manager()
    for index in range(64):
        manager.observe(str(index), 5, 1)
    with pytest.raises(SimulationQueryError) as error:
        manager.observe("overflow", 5, 1)
    assert error.value.code is SimulationQueryErrorCode.UNAVAILABLE
    manager.observe("0", 5, 1)
    assert len(manager._observers) == 64 and calls == [True]
    manager.close()
    assert calls == [True, False] and manager._timer is None


def test_expiry_disable_failure_is_visible_and_retried_without_observers():
    attempts = []

    def control(enabled, timeout):
        attempts.append(enabled)
        if attempts == [True, False]:
            raise SimulationQueryError(SimulationQueryErrorCode.TIMEOUT, "deadline")

    manager, loop, _, failures, _ = _manager(control)
    manager.observe("one", 5, 1)
    loop.advance(5)
    assert len(failures) == 1 and manager._possibly_enabled
    assert not manager._observers and manager._timer is not None
    loop.advance(6)
    assert attempts == [True, False, False]
    assert not manager._possibly_enabled and manager._timer is None


def test_failed_activation_is_followed_by_disable_and_has_no_unleased_instrumentation():
    attempts = []

    def control(enabled, timeout):
        attempts.append(enabled)
        if enabled:
            raise SimulationQueryError(SimulationQueryErrorCode.TIMEOUT, "uncertain activation")

    manager, loop, _, failures, _ = _manager(control)
    with pytest.raises(SimulationQueryError):
        manager.observe("one", 5, 1)
    assert not manager._observers and len(failures) == 1
    loop.advance(1)
    assert attempts == [True, False]
    assert manager._timer is None


def test_reset_revokes_old_leases_and_requires_explicit_reactivation():
    manager, _, calls, _, current = _manager()
    manager.observe("one", 5, 1)
    current[0] = replace(current[0], generation=2)
    manager.fence_generation(2)
    assert calls == [True, False] and not manager._observers and manager._timer is None
    manager.observe("one", 5, 1)
    assert calls == [True, False, True]
    manager.close()


def test_close_failure_cancels_retry_timer_and_propagates_for_ledger_world_cleanup():
    def control(enabled, timeout):
        if not enabled:
            raise SimulationQueryError(SimulationQueryErrorCode.UNAVAILABLE, "disable unavailable")

    manager, _, _, failures, _ = _manager(control)
    manager.observe("one", 5, 1)
    with pytest.raises(SimulationQueryError):
        manager.close()
    assert manager._closed and manager._timer is None and len(failures) == 1
