from __future__ import annotations

import sys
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
    _wait_until,
)

from fastsim.control import ControlService
from fastsim.control.authority import ControlAuthorityDriver
from fastsim.control.controllers import default_passthrough_registry
from fastsim.control.errors import ControlQueueFullError, ControlRuntimeClosedError, ControlServiceError
from fastsim.control.executor import ControlChunkExecutor, ControlChunkExecutorOptions
from fastsim.runtime import RuntimeKernel, RuntimeState


@pytest.mark.parametrize("termination", ["close", "backend_failure"])
def test_submit_crossing_final_drain_cannot_strand_public_tickets(termination: str) -> None:
    class Backend(DeterministicBackend):
        def step(self):
            if termination == "backend_failure":
                raise RuntimeError("backend failed while caller was preparing submission")
            return super().step()

    harness = ControlHarness(backend=Backend())
    entered = threading.Event()
    release = threading.Event()
    submissions = []
    errors = []
    service = ControlService(harness.executor)
    resource = _resource("robots.arm")
    session = service.bind_session_factory(_policy("ingress", resource)).open_session()
    chunk = _chunk(session=session, context=session.observe(1.0), resource=resource, chunk_id="crossing-close")

    def submit():
        paused = False

        def trace(frame, event, arg):
            nonlocal paused
            del arg
            # Scheduling instrumentation only: no helper is replaced and no
            # private state is changed. Pause this public client's thread after
            # start validation but before its queue publication.
            if (
                not paused
                and event == "line"
                and frame.f_code is ControlChunkExecutor._enqueue.__code__
                and frame.f_locals.get("operation") == "control.submit"
                and "envelope" in frame.f_locals
            ):
                paused = True
                entered.set()
                assert release.wait(3.0)
            return trace

        sys.settrace(trace)
        try:
            submissions.append(session.submit(chunk))
        except BaseException as error:
            errors.append(error)
        finally:
            sys.settrace(None)

    worker = threading.Thread(target=submit, name="public-control-submit-client")
    try:
        worker.start()
        assert entered.wait(1.0)
        if termination == "close":
            service.close(timeout=1.0)
            harness.runtime.close(timeout=1.0)
        else:
            harness.runtime.start(timeout=1.0)
            assert harness.runtime.wait_until_terminated(timeout=1.0).state is RuntimeState.FAILED
        _wait_until(lambda: harness.executor.closed)
        release.set()
        worker.join(1.0)
        assert not worker.is_alive()
        assert not errors
        assert len(submissions) == 1
        with pytest.raises(ControlRuntimeClosedError):
            submissions[0].wait_admitted(0.2)
        result = submissions[0].wait_result(0.2)
        assert result.status.value == "rejected"
        assert result.applied_frames == 0
        # A terminal handle remains readable after the resource owner stops.
        assert submissions[0].wait_result(0.0) == result
    finally:
        release.set()
        worker.join(1.0)
        harness.close()


@pytest.mark.parametrize("submission_failure", [False, True])
def test_blocked_authority_submission_and_full_ingress_do_not_deadlock_shutdown(submission_failure: bool) -> None:
    entered = threading.Event()
    release = threading.Event()
    holder = {}

    def submit(command, **kwargs):
        if command.operation == "control.submit_chunk":
            entered.set()
            assert release.wait(3.0)
            if submission_failure:
                raise RuntimeError("blocked authority submit failed")
        return holder["runtime"].submit_authority(command, **kwargs)

    executor = ControlChunkExecutor(
        "blocked-submit",
        controller_registry=default_passthrough_registry(),
        dependency_provider=DependencyProvider(),
        authority_submitter=submit,
        options=ControlChunkExecutorOptions(ingress_capacity=1),
    )
    runtime = RuntimeKernel(
        SimpleNamespace(runtime={"seed": 0, "physics_hz": 100.0}),
        DeterministicBackend(),
        run_id="blocked-submit",
        authority_participants=(ControlAuthorityDriver(executor, RecordingActuation()).participant_spec(),),
    )
    holder["runtime"] = runtime
    try:
        executor.request_start().result(1.0)
        runtime.prepare(timeout=1.0)
        resource = _resource("robots.arm")
        session = ControlService(executor).bind_session_factory(_policy("blocked", resource)).open_session()
        submission = session.submit(
            _chunk(session=session, context=session.observe(1.0), resource=resource, chunk_id="blocked")
        )
        assert entered.wait(1.0)
        closing = executor.request_close()
        with pytest.raises(ControlQueueFullError):
            executor.request_start().result(1.0)
        # This must complete while the coordination submitter is still blocked:
        # admission locks must never span authority submission or ticket waits.
        runtime.close(timeout=1.0)
        assert runtime.state is RuntimeState.CLOSED
        release.set()
        with pytest.raises(ControlServiceError) as failure:
            submission.wait_admitted(1.0)
        if submission_failure:
            assert "blocked authority submit failed" in str(failure.value)
        assert submission.wait_result(1.0).status.value == "rejected"
        closing.result(1.0)
        _wait_until(lambda: executor.closed)
    finally:
        release.set()
        runtime.close(timeout=1.0)
        executor.request_close().result(1.0)
