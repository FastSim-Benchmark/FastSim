from __future__ import annotations

import asyncio
import concurrent.futures
import gc
import threading
import time
import weakref
from collections.abc import Coroutine
from typing import Any

import pytest

from fastsim.application.event_loop import (
    ApplicationEventLoop,
    ApplicationLoopStateError,
    ApplicationLoopThreadAffinityError,
    ApplicationLoopTimeoutError,
    ApplicationOperationCancelledError,
    ApplicationOperationError,
)


def _application_threads() -> tuple[threading.Thread, ...]:
    return tuple(thread for thread in threading.enumerate() if thread.name.startswith("fastsim-application-"))


def _new_coroutine() -> Coroutine[Any, Any, int]:
    async def operation() -> int:
        return 7

    return operation()


def test_explicit_lifecycle_runs_only_on_the_owned_thread_and_is_idempotent() -> None:
    event_loop = ApplicationEventLoop("run-basic")

    rejected = _new_coroutine()
    with pytest.raises(ApplicationLoopStateError):
        event_loop.submit(rejected)
    assert rejected.cr_frame is None

    event_loop.start()
    event_loop.start()
    assert event_loop.started

    async def inspect_owner() -> tuple[int, int]:
        return threading.get_ident(), id(asyncio.get_running_loop())

    submitted = event_loop.submit(inspect_owner())
    owner_id, asyncio_loop_id = submitted.result(timeout=1.0)
    assert owner_id == event_loop.thread_id == event_loop.application_thread_id
    assert owner_id != threading.get_ident()
    assert asyncio_loop_id > 0
    assert event_loop.run(_new_coroutine(), timeout=1.0) == 7

    event_loop.close()
    event_loop.close()
    assert event_loop.started
    assert event_loop.closed
    assert not any(thread.ident == owner_id and thread.is_alive() for thread in threading.enumerate())

    rejected_after_close = _new_coroutine()
    with pytest.raises(ApplicationLoopStateError):
        event_loop.submit(rejected_after_close)
    assert rejected_after_close.cr_frame is None


def test_owner_thread_cannot_enter_a_synchronous_wait_or_close() -> None:
    event_loop = ApplicationEventLoop("run-affinity")
    event_loop.start()

    async def exercise_affinity_guards() -> tuple[bool, bool]:
        nested = _new_coroutine()
        with pytest.raises(ApplicationLoopThreadAffinityError):
            event_loop.run(nested, timeout=1.0)
        coroutine_was_closed = nested.cr_frame is None
        with pytest.raises(ApplicationLoopThreadAffinityError):
            event_loop.close()
        return coroutine_was_closed, event_loop.closed

    assert event_loop.run(exercise_affinity_guards(), timeout=1.0) == (True, False)
    event_loop.close()


@pytest.mark.parametrize("bad_timeout", [True, -1.0, float("nan"), float("inf"), 10**1000])
def test_invalid_run_timeout_is_rejected_before_submission_and_closes_coroutine(bad_timeout: object) -> None:
    event_loop = ApplicationEventLoop("run-invalid-timeout")
    event_loop.start()
    operation = _new_coroutine()

    with pytest.raises((TypeError, ValueError)):
        event_loop.run(operation, timeout=bad_timeout)  # type: ignore[arg-type]

    assert operation.cr_frame is None
    event_loop.close()


def test_caller_timeout_does_not_cancel_the_submitted_operation() -> None:
    event_loop = ApplicationEventLoop("run-timeout")
    event_loop.start()
    started = threading.Event()
    completed = threading.Event()
    cancelled = threading.Event()

    async def slow_operation() -> None:
        started.set()
        try:
            await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        completed.set()

    with pytest.raises(ApplicationLoopTimeoutError) as caught:
        event_loop.run(slow_operation(), timeout=0.001)

    assert caught.value.timeout_seconds == 0.001
    assert started.wait(1.0)
    assert completed.wait(1.0)
    assert not cancelled.is_set()
    event_loop.close()


def test_concurrent_callers_are_serialized_by_one_asyncio_owner() -> None:
    event_loop = ApplicationEventLoop("run-concurrent")
    event_loop.start()
    barrier = threading.Barrier(17)
    results: list[tuple[int, int, int]] = []
    failures: list[BaseException] = []
    lock = threading.Lock()

    async def operation(caller: int) -> tuple[int, int, int]:
        await asyncio.sleep(0)
        return caller, threading.get_ident(), id(asyncio.get_running_loop())

    def caller(index: int) -> None:
        barrier.wait()
        try:
            result = event_loop.run(operation(index), timeout=2.0)
        except BaseException as error:
            with lock:
                failures.append(error)
        else:
            with lock:
                results.append(result)

    threads = [threading.Thread(target=caller, args=(index,)) for index in range(16)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=3.0)

    assert not any(thread.is_alive() for thread in threads)
    assert failures == []
    assert sorted(result[0] for result in results) == list(range(16))
    assert {result[1] for result in results} == {event_loop.thread_id}
    assert len({result[2] for result in results}) == 1
    event_loop.close()


def test_concurrent_start_calls_create_exactly_one_owner_thread() -> None:
    event_loop = ApplicationEventLoop("run-start-race")
    barrier = threading.Barrier(9)
    failures: list[BaseException] = []
    lock = threading.Lock()

    def starter() -> None:
        barrier.wait()
        try:
            event_loop.start(timeout=2.0)
        except BaseException as error:
            with lock:
                failures.append(error)

    threads = [threading.Thread(target=starter) for _ in range(8)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=3.0)

    assert failures == []
    assert not any(thread.is_alive() for thread in threads)
    assert event_loop.started
    assert event_loop.thread_id is not None
    assert sum(thread.ident == event_loop.thread_id for thread in _application_threads()) == 1
    event_loop.close()


class _NativeHandle:
    pass


class _NativeError(RuntimeError):
    def __init__(self, native: _NativeHandle) -> None:
        self.native = native
        super().__init__("x" * 4096)


def _submit_native_failure(
    event_loop: ApplicationEventLoop,
) -> tuple[concurrent.futures.Future[None], weakref.ReferenceType[_NativeHandle]]:
    native = _NativeHandle()
    native_reference = weakref.ref(native)

    async def fail() -> None:
        raise _NativeError(native)

    return event_loop.submit(fail()), native_reference


def test_operation_failures_are_bounded_sanitized_and_release_native_graphs() -> None:
    event_loop = ApplicationEventLoop("run-sanitized-error")
    event_loop.start()
    future, native_reference = _submit_native_failure(event_loop)

    with pytest.raises(ApplicationOperationError) as caught:
        future.result(timeout=1.0)

    failure = caught.value
    failure.__traceback__ = None
    assert type(failure.error_type) is str
    assert failure.error_type == "_NativeError"
    assert type(failure.message) is str
    assert len(failure.message) <= 1024
    assert failure.__cause__ is None
    assert failure.__context__ is None
    assert not hasattr(failure, "native")

    del future
    event_loop.run(asyncio.sleep(0), timeout=1.0)
    gc.collect()
    assert native_reference() is None
    event_loop.close()


def test_close_cancels_tasks_finalizes_async_generators_and_shuts_down_executor() -> None:
    event_loop = ApplicationEventLoop("run-cleanup")
    event_loop.start()
    operation_started = threading.Event()
    operation_finalized = threading.Event()
    generator_finalized = threading.Event()
    executor_started = threading.Event()
    executor_release = threading.Event()
    executor_finished = threading.Event()

    async def values():
        try:
            yield 1
            await asyncio.Event().wait()
        finally:
            generator_finalized.set()

    def blocking_worker() -> None:
        executor_started.set()
        executor_release.wait(1.0)
        executor_finished.set()

    async def residual_operation() -> None:
        worker = asyncio.create_task(asyncio.to_thread(blocking_worker))
        try:
            async for _ in values():
                operation_started.set()
                await asyncio.Event().wait()
        finally:
            operation_finalized.set()
            await asyncio.gather(worker, return_exceptions=True)

    future = event_loop.submit(residual_operation())
    assert operation_started.wait(1.0)
    assert executor_started.wait(1.0)
    timer = threading.Timer(0.03, executor_release.set)
    timer.start()
    event_loop.close(timeout=2.0)
    timer.join(timeout=1.0)

    assert operation_finalized.is_set()
    assert generator_finalized.is_set()
    assert executor_finished.is_set()
    with pytest.raises(ApplicationOperationCancelledError):
        future.result(timeout=1.0)
    assert event_loop.closed


def test_many_concurrent_close_calls_have_one_terminal_outcome() -> None:
    event_loop = ApplicationEventLoop("run-close-race")
    event_loop.start()
    started = threading.Event()

    async def residual() -> None:
        started.set()
        await asyncio.Event().wait()

    future = event_loop.submit(residual())
    assert started.wait(1.0)
    barrier = threading.Barrier(9)
    failures: list[BaseException] = []
    lock = threading.Lock()

    def closer() -> None:
        barrier.wait()
        try:
            event_loop.close(timeout=2.0)
        except BaseException as error:
            with lock:
                failures.append(error)

    threads = [threading.Thread(target=closer) for _ in range(8)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=3.0)

    assert failures == []
    assert not any(thread.is_alive() for thread in threads)
    assert event_loop.closed
    with pytest.raises(ApplicationOperationCancelledError):
        future.result(timeout=1.0)


def test_submit_close_race_settles_every_accepted_public_future() -> None:
    event_loop = ApplicationEventLoop("run-submit-close-race")
    event_loop.start()
    barrier = threading.Barrier(9)
    accepted: list[concurrent.futures.Future[None]] = []
    failures: list[BaseException] = []
    lock = threading.Lock()

    async def residual() -> None:
        await asyncio.Event().wait()

    def submitter() -> None:
        barrier.wait()
        for _ in range(32):
            operation = residual()
            try:
                future = event_loop.submit(operation)
            except ApplicationLoopStateError:
                assert operation.cr_frame is None
            except BaseException as error:
                with lock:
                    failures.append(error)
            else:
                with lock:
                    accepted.append(future)

    threads = [threading.Thread(target=submitter) for _ in range(8)]
    for thread in threads:
        thread.start()
    barrier.wait()
    event_loop.close(timeout=2.0)
    for thread in threads:
        thread.join(timeout=3.0)

    assert failures == []
    assert not any(thread.is_alive() for thread in threads)
    assert event_loop.closed
    for future in accepted:
        with pytest.raises(ApplicationOperationCancelledError):
            future.result(timeout=1.0)


def test_one_hundred_lifecycles_restore_application_thread_baseline() -> None:
    baseline = {thread.ident for thread in _application_threads()}

    for index in range(100):
        event_loop = ApplicationEventLoop(f"soak-{index}")
        event_loop.start()
        assert event_loop.run(_new_coroutine(), timeout=1.0) == 7
        event_loop.close(timeout=1.0)

    gc.collect()
    remaining = {thread.ident for thread in _application_threads()}
    assert remaining == baseline


def test_close_before_start_is_terminal_without_allocating_a_thread() -> None:
    baseline = {thread.ident for thread in _application_threads()}
    event_loop = ApplicationEventLoop("run-never-started")

    event_loop.close()
    event_loop.close()

    assert event_loop.closed
    assert event_loop.thread_id is None
    assert not event_loop.started
    assert {thread.ident for thread in _application_threads()} == baseline
    with pytest.raises(ApplicationLoopStateError):
        event_loop.start()


def test_public_future_cancellation_does_not_cancel_owned_operation() -> None:
    event_loop = ApplicationEventLoop("run-detached-future")
    event_loop.start()
    completed = threading.Event()

    async def operation() -> int:
        await asyncio.sleep(0.02)
        completed.set()
        return 42

    future = event_loop.submit(operation())
    assert future.cancel()
    assert completed.wait(1.0)
    assert future.cancelled()
    event_loop.close()


def test_close_timeout_is_bounded_and_typed() -> None:
    event_loop = ApplicationEventLoop("run-bounded-close")
    event_loop.start()
    entered_finally = threading.Event()
    release_finally = threading.Event()

    async def cancellation_slow() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            entered_finally.set()
            while not release_finally.is_set():
                await asyncio.sleep(0.001)

    owner_id = event_loop.thread_id
    future = event_loop.submit(cancellation_slow())
    started_at = time.monotonic()
    with pytest.raises(ApplicationLoopTimeoutError):
        event_loop.close(timeout=0.02)
    elapsed = time.monotonic() - started_at
    release_finally.set()

    assert elapsed < 0.5
    assert entered_finally.wait(1.0)
    assert not event_loop.closed
    assert owner_id is not None
    assert not any(thread.ident == owner_id and thread.is_alive() for thread in threading.enumerate())
    with pytest.raises(ApplicationOperationCancelledError):
        future.result(timeout=1.0)

    # Numeric thread identifiers may be reused after an owner exits. Affinity
    # follows the retained Thread object, not that stale integer.
    event_loop._owner_thread_id = threading.get_ident()
    with pytest.raises(ApplicationLoopStateError, match="without a clean close"):
        event_loop.close()
