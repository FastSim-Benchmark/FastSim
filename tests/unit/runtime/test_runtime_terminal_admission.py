from __future__ import annotations

import threading

import pytest

from fastsim.runtime import (
    InvalidRuntimeStateError,
    MailboxOverflowPolicy,
    RuntimeCommandError,
    RuntimeFailedError,
    RuntimeKernel,
    RuntimeOptions,
    RuntimeState,
)

from .test_runtime_ordering_and_cancellation import AtomicCommand, Backend, runtime_for


class SubmissionGate:
    """Suspend selected callers immediately before the real submission lock."""

    def __init__(self, lock: object, count: int) -> None:
        self.lock = lock
        self.arrived = threading.Barrier(count + 1)
        self.release = threading.Event()

    def __enter__(self) -> object:
        if threading.current_thread().name.startswith("late-submitter-"):
            self.arrived.wait(2)
            assert self.release.wait(2)
        return self.lock.__enter__()

    def __exit__(self, *args: object) -> object:
        return self.lock.__exit__(*args)


@pytest.mark.parametrize("submitters", [1, 4])
@pytest.mark.parametrize("terminal", ["close", "stop", "failure"])
def test_shutdown_rejects_submitters_paused_before_admission(submitters: int, terminal: str) -> None:
    backend = Backend()
    runtime: RuntimeKernel = runtime_for(backend)
    runtime.prepare(1)
    gate = SubmissionGate(runtime._submission_lock, submitters)
    runtime._submission_lock = gate
    outcomes: list[object] = []

    def submit(value: int) -> None:
        try:
            outcomes.append(runtime.submit_authority(AtomicCommand(value)))
        except BaseException as error:
            outcomes.append(error)

    threads = [
        threading.Thread(target=submit, args=(index,), name=f"late-submitter-{index}")
        for index in range(submitters)
    ]
    try:
        for thread in threads:
            thread.start()
        gate.arrived.wait(2)
        if terminal == "failure":
            class FailingCommand:
                operation = "audit.fail"

                def execute(self, backend: object, context: object) -> None:
                    raise ValueError("injected failure")

            with pytest.raises(RuntimeCommandError):
                runtime.submit_authority(FailingCommand()).result(1)
            assert runtime.wait_until_terminated(1).state is RuntimeState.FAILED
        else:
            expected = RuntimeState.CLOSED if terminal == "close" else RuntimeState.STOPPED
            assert getattr(runtime, terminal)(1).state is expected
        assert not runtime.authority_thread_alive
    finally:
        gate.release.set()
        for thread in threads:
            thread.join(2)
        runtime.close(1)
    assert all(not thread.is_alive() for thread in threads)
    assert len(outcomes) == submitters
    expected_error = RuntimeFailedError if terminal == "failure" else InvalidRuntimeStateError
    assert all(isinstance(outcome, expected_error) for outcome in outcomes), [
        getattr(outcome, "state", outcome) for outcome in outcomes
    ]
    assert runtime.mailbox_size == 0
    assert backend.applied == []
    with pytest.raises(InvalidRuntimeStateError):
        runtime.submit_authority(AtomicCommand(99))


def test_failure_drains_full_mailbox_without_waiting_for_blocked_submit_timeout() -> None:
    backend = Backend()
    runtime = RuntimeKernel(
        {"runtime": {"physics_hz": 100.0}},
        backend,
        options=RuntimeOptions(
            mailbox_capacity=1,
            mailbox_overflow_policy=MailboxOverflowPolicy.BLOCK_WITH_TIMEOUT,
            mailbox_submit_timeout_seconds=2,
        ),
    )
    runtime.prepare(1)
    entered = threading.Event()
    release = threading.Event()
    putting = threading.Event()

    class FailingCommand:
        operation = "audit.fail_blocked"

        def execute(self, backend: object, context: object) -> None:
            entered.set()
            assert release.wait(2)
            raise ValueError("injected failure")

    failed = runtime.submit_authority(FailingCommand())
    assert entered.wait(1)
    queued = runtime.submit_authority(AtomicCommand(1))
    original_put = runtime._mailbox.put

    def put(*args, **kwargs) -> None:
        putting.set()
        original_put(*args, **kwargs)

    runtime._mailbox.put = put
    submitted: list[object] = []

    def submit() -> None:
        try:
            submitted.append(runtime.submit_authority(AtomicCommand(2)))
        except BaseException as error:
            submitted.append(error)

    thread = threading.Thread(target=submit, name="blocked-mailbox-producer")
    try:
        thread.start()
        assert putting.wait(1)
        release.set()
        with pytest.raises(RuntimeCommandError):
            failed.result(1)
        thread.join(1)
        assert not thread.is_alive()
        assert len(submitted) == 1 and not isinstance(submitted[0], BaseException)
        for ticket in (queued, submitted[0]):
            with pytest.raises(RuntimeFailedError):
                ticket.result(1)
        assert runtime.wait_until_terminated(1).state is RuntimeState.FAILED
        assert runtime.mailbox_size == 0
    finally:
        release.set()
        thread.join(3)
        runtime.close(3)
