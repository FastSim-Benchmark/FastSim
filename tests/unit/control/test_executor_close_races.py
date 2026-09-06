from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from tests.unit.control.test_executor_faults import (
    ControlHarness,
    DependencyProvider,
    DeterministicBackend,
    RecordingActuation,
    _chunk,
    _policy,
    _resource,
)

from fastsim.control import ControlService
from fastsim.control.authority import ControlAuthorityDriver
from fastsim.control.controllers import default_passthrough_registry
from fastsim.control.errors import ControlQueueFullError, ControlRuntimeClosedError, ControlServiceError
from fastsim.control.executor import ControlChunkExecutor, ControlChunkExecutorOptions
from fastsim.runtime import RuntimeKernel, RuntimeState


@pytest.mark.parametrize("queue_before_runtime_close", [False, True])
def test_control_close_succeeds_after_runtime_close_during_result_callback(
    queue_before_runtime_close: bool,
) -> None:
    """A public completion callback may still be returning during teardown."""

    harness = ControlHarness()
    entered = threading.Event()
    release = threading.Event()
    callback_finished = threading.Event()
    try:
        resource = _resource("robots.franka")
        session = ControlService(harness.executor).bind_session_factory(_policy("owner", resource)).open_session()
        submission = session.submit(
            _chunk(session=session, context=session.observe(1.0), resource=resource, chunk_id="close-race")
        )

        def on_result(result) -> None:
            entered.set()
            assert release.wait(3.0)
            callback_finished.set()

        submission.execution.add_done_callback(on_result)
        submission.wait_admitted(1.0)
        harness.runtime.start(timeout=1.0)
        assert entered.wait(1.0)
        assert submission.wait_result(1.0).status.value == "succeeded"
        requests = []
        if queue_before_runtime_close:
            requests = [harness.executor.request_close() for _ in range(3)]
        harness.runtime.close(timeout=1.0)
        assert harness.runtime.state is RuntimeState.CLOSED
        if not queue_before_runtime_close:
            requests = [harness.executor.request_close() for _ in range(3)]
        ordinary = harness.executor.request_start()
        release.set()
        for request in requests:
            request.result(1.0)
        with pytest.raises(ControlRuntimeClosedError):
            ordinary.result(1.0)
        assert callback_finished.wait(1.0)
        ControlService(harness.executor).close(timeout=1.0)
    finally:
        release.set()
        harness.close()


def test_active_close_submission_failure_is_still_reported() -> None:
    holder = {}
    entered = threading.Event()
    release = threading.Event()

    def submit(command, **kwargs):
        if command.operation == "control.close_executor":
            entered.set()
            assert release.wait(3.0)
            raise RuntimeError("injected close submit failure")
        return holder["runtime"].submit_authority(command, **kwargs)

    executor = ControlChunkExecutor(
        "close-failure",
        controller_registry=default_passthrough_registry(),
        dependency_provider=DependencyProvider(),
        authority_submitter=submit,
    )
    runtime = RuntimeKernel(
        SimpleNamespace(runtime={"seed": 0, "physics_hz": 100.0}),
        DeterministicBackend(),
        run_id="close-failure",
        authority_participants=(ControlAuthorityDriver(executor, RecordingActuation()).participant_spec(),),
    )
    holder["runtime"] = runtime
    try:
        executor.request_start().result(1.0)
        runtime.prepare(timeout=1.0)
        requests = [executor.request_close()]
        assert entered.wait(1.0)
        requests.extend(executor.request_close() for _ in range(2))
        release.set()
        for request in requests:
            with pytest.raises(ControlServiceError, match="injected close submit failure"):
                request.result(1.0)
    finally:
        release.set()
        runtime.close(timeout=1.0)
        executor.request_close().result(1.0)


def test_concurrent_close_before_runtime_prepare_succeeds() -> None:
    for _ in range(10):
        holder = {}
        executor = ControlChunkExecutor(
            "before-prepare",
            controller_registry=default_passthrough_registry(),
            dependency_provider=DependencyProvider(),
            authority_submitter=lambda command, _holder=holder, **kwargs: _holder["runtime"].submit_authority(
                command, **kwargs
            ),
        )
        runtime = RuntimeKernel(
            SimpleNamespace(runtime={"seed": 0, "physics_hz": 100.0}),
            DeterministicBackend(),
            run_id="before-prepare",
            authority_participants=(ControlAuthorityDriver(executor, RecordingActuation()).participant_spec(),),
        )
        holder["runtime"] = runtime
        try:
            executor.request_start().result(1.0)
            requests = [executor.request_close() for _ in range(16)]
            for request in requests:
                request.result(1.0)
        finally:
            runtime.close(timeout=1.0)


def test_control_close_preserves_queue_full_rejection_and_can_be_retried() -> None:
    harness = ControlHarness(options=ControlChunkExecutorOptions(ingress_capacity=1))
    entered = threading.Event()
    release = threading.Event()
    try:
        resource = _resource("robots.franka")
        session = ControlService(harness.executor).bind_session_factory(_policy("owner", resource)).open_session()
        submission = session.submit(
            _chunk(session=session, context=session.observe(1.0), resource=resource, chunk_id="queue-full")
        )

        def on_result(result) -> None:
            entered.set()
            release.wait(3.0)

        submission.execution.add_done_callback(on_result)
        submission.wait_admitted(1.0)
        harness.runtime.start(timeout=1.0)
        assert entered.wait(1.0)
        ordinary = harness.executor.request_start()
        with pytest.raises(ControlQueueFullError):
            ControlService(harness.executor).close(timeout=1.0)
        release.set()
        ordinary.result(1.0)
        ControlService(harness.executor).close(timeout=1.0)
    finally:
        release.set()
        harness.close()
