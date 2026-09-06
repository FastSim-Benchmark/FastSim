from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from tests.unit.control.test_executor_faults import ControlHarness, DeterministicBackend, _chunk, _policy, _resource

from fastsim.control import ControlGenerationError, ControlService, ControlServiceError
from fastsim.control.tickets import ControlRequest
from fastsim.runtime import RuntimeGenerationChangedError, RuntimeState


class ResetBarrierBackend(DeterministicBackend):
    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def reset(self, *, seed):
        self.entered.set()
        assert self.release.wait(3.0), "reset barrier was not released"
        return super().reset(seed=seed)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_public_heartbeat_generation_rejection_keeps_session_usable(asynchronous):
    backend = ResetBarrierBackend()
    harness = ControlHarness(backend=backend)
    try:
        resource = _resource("robots.franka")
        session = ControlService(harness.executor).bind_session_factory(_policy("owner", resource)).open_session()
        with ThreadPoolExecutor(max_workers=1) as workers:
            for generation in (1, 2, 3):
                old_context = session.observe(1.0)
                assert old_context.generation == generation
                backend.entered.clear()
                backend.release.clear()
                reset = workers.submit(harness.runtime.reset, timeout=2.0)
                assert backend.entered.wait(1.0)
                try:
                    # Coordination returns only after the real Runtime has
                    # accepted this authority ticket in the old generation.
                    heartbeat = session.heartbeat(1.0)
                    assert not heartbeat.done
                finally:
                    backend.release.set()
                reset.result(2.0)
                with pytest.raises(ControlGenerationError) as rejected:
                    if asynchronous:
                        asyncio.run(heartbeat.async_result(1.0))
                    else:
                        heartbeat.result(1.0)
                assert rejected.value.__cause__ is None
                assert rejected.value.__context__ is None
                assert harness.runtime.state is RuntimeState.READY
                assert harness.runtime.snapshot.generation == generation + 1
                session.heartbeat(1.0).result(1.0)
                stale = session.submit(
                    _chunk(session=session, context=old_context, resource=resource, chunk_id=f"stale-{generation}")
                )
                with pytest.raises(ControlGenerationError):
                    stale.wait_admitted(1.0)
                assert not harness.actuation.frames
        current = session.observe(1.0)
        submission = session.submit(_chunk(session=session, context=current, resource=resource, chunk_id="fresh"))
        submission.wait_admitted(1.0)
        harness.runtime.start(timeout=1.0)
        assert submission.wait_result(1.0).status.value == "succeeded"
        assert harness.actuation.frames
    finally:
        backend.release.set()
        harness.close()


@pytest.mark.parametrize("operation", ["control.heartbeat", "control.completion_boundary", "executor.close"])
@pytest.mark.parametrize("asynchronous", [False, True])
def test_known_generation_rejection_is_copied_without_exception_graph(operation, asynchronous):
    source = RuntimeGenerationChangedError("accepted generation 1 differs from 2")
    source.native = object()
    source.__cause__ = RuntimeError("native reset detail")
    request = ControlRequest.failed(source, operation)
    with pytest.raises(ControlGenerationError) as captured:
        if asynchronous:
            asyncio.run(request.async_result(1.0))
        else:
            request.result(1.0)
    assert str(captured.value) == str(source)
    assert captured.value is not source
    assert captured.value.__cause__ is None and captured.value.__context__ is None
    assert not hasattr(captured.value, "native")


@pytest.mark.parametrize("disguise", ["text", "same_name", "wrapped", "subclass"])
def test_arbitrary_generation_looking_failure_does_not_become_expected_rejection(disguise):
    if disguise == "same_name":
        error = type("RuntimeGenerationChangedError", (RuntimeError,), {})("reset")
    elif disguise == "subclass":

        class CustomGenerationFailure(RuntimeGenerationChangedError):
            pass

        error = CustomGenerationFailure("custom failure is not a Runtime barrier outcome")
    else:
        error = RuntimeError("RuntimeGenerationChangedError: accepted generation differs")
        if disguise == "wrapped":
            error.__cause__ = RuntimeGenerationChangedError("reset")
    request = ControlRequest.failed(error, "control.heartbeat")
    with pytest.raises(ControlServiceError):
        request.result(1.0)
