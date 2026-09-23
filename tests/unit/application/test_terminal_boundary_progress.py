from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from fastsim.api import RunTerminalPolicy
from fastsim.application.composition import CompositionRoot
from fastsim.control.errors import ControlBackendError, ControlTicketTimeoutError
from fastsim.runtime import RuntimeState


@pytest.mark.parametrize("phase", ["fence", "coordination", "authority", "pause"])
def test_terminal_boundary_waits_allow_owner_loop_progress(phase: str) -> None:
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        progressed = threading.Event()
        receipt = SimpleNamespace(generation=1, sim_tick=42, sim_time_s=0.7)

        def wait_on_owner_loop(current: str, timeout: float) -> None:
            if current == phase:
                loop.call_soon_threadsafe(progressed.set)
                if not progressed.wait(timeout):
                    raise ControlTicketTimeoutError("owner loop was blocked by terminal wait")

        class Operation:
            def result(self, timeout):
                wait_on_owner_loop("authority", timeout)
                return receipt

        class Request:
            def result(self, timeout):
                wait_on_owner_loop("coordination", timeout)
                return Operation()

        class Runtime:
            state = RuntimeState.RUNNING if phase in {"fence", "pause"} else RuntimeState.PAUSED
            committed_tick = receipt

            def _pause_with_fence(self, fence, timeout):
                request = fence()
                wait_on_owner_loop("fence", timeout)
                if phase != "pause":
                    self.state = RuntimeState.PAUSED
                return request, None

            def pause(self, timeout):
                wait_on_owner_loop("pause", timeout)
                self.state = RuntimeState.PAUSED

        root = CompositionRoot.__new__(CompositionRoot)
        root._terminal_policy = RunTerminalPolicy()
        root._terminal_coordinator = None
        root._bundle = SimpleNamespace(
            runtime=Runtime(), control=SimpleNamespace(request_completion_boundary=Request),
        )
        result = await root._settle_control_completion_boundary(time.monotonic() + 10.5)
        assert result is receipt
        assert progressed.is_set()

    asyncio.run(scenario())


@pytest.mark.parametrize("iteration", range(25))
def test_real_completion_command_queued_after_pause_settles_without_physics(monkeypatch, iteration) -> None:
    # Reuse the real Runtime/Control fixture, including its HOLD and audit port.
    from tests.unit.control.test_completion_boundary import _chunk, _Harness

    async def scenario() -> None:
        harness = _Harness(step_pacing_seconds=None)
        entered = threading.Event()
        release = threading.Event()
        queued = threading.Event()
        original_next = harness.runtime._next_mailbox_envelope
        original_submit = harness.executor._submit_authority
        gated = False

        def next_envelope():
            nonlocal gated
            if harness.runtime.state is RuntimeState.RUNNING and not gated:
                gated = True
                entered.set()
                if not release.wait(2.0):
                    raise TimeoutError("test did not release mailbox drain")
            return original_next()

        def submit(command, **kwargs):
            if command.operation == "control.completion_boundary":
                # Force pause to be accepted before the completion command.
                assert pause_accepted.wait(2.0)
                ticket = original_submit(command, **kwargs)
                queued.set()
                return ticket
            return original_submit(command, **kwargs)

        pause_accepted = threading.Event()
        original_pause = harness.runtime._request_pause_with_fence

        def request_pause(fence):
            value = original_pause(fence)
            pause_accepted.set()
            return value

        monkeypatch.setattr(harness.runtime, "_next_mailbox_envelope", next_envelope)
        monkeypatch.setattr(harness.runtime, "_request_pause_with_fence", request_pause)
        monkeypatch.setattr(harness.executor, "_submit_authority", submit)
        root = CompositionRoot.__new__(CompositionRoot)
        root._bundle = SimpleNamespace(runtime=harness.runtime, control=harness.service)
        root._terminal_policy = RunTerminalPolicy()
        root._terminal_coordinator = None
        task = None
        try:
            session = harness.bound.open_session()
            context = session.observe(1.0)
            chunk = session.submit(_chunk(session, context, f"queued-at-terminal-{iteration}", (harness.arm,)))
            chunk.wait_admitted(1.0)
            harness.runtime.start(1.0)
            assert entered.wait(1.0)
            task = asyncio.create_task(root._settle_control_completion_boundary(time.monotonic() + 11.0))
            assert await asyncio.to_thread(queued.wait, 2.0)
            # This release requires owner-loop progress during fenced pause.
            release.set()
            receipt = await task
            committed = harness.runtime.committed_tick
            assert committed is not None
            assert (receipt.generation, receipt.sim_tick, receipt.sim_time_s) == (
                committed.generation, committed.sim_tick, committed.sim_time_s,
            )
            assert receipt.sim_tick == harness.backend.tick == 0
            assert harness.runtime.state is RuntimeState.PAUSED
            assert receipt.queued_cancelled == receipt.terminal_result_count == 1
            assert chunk.wait_result(0.0).reason_code == "control.run_completing"
            assert harness.service.request_completion_boundary().result(0.0).result(0.0) == receipt
        finally:
            release.set()
            pause_accepted.set()
            if task is not None and not task.done():
                await asyncio.gather(task, return_exceptions=True)
            harness.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [None, ControlBackendError, ControlTicketTimeoutError])
def test_cancelled_terminal_wait_retains_worker_until_boundary_settles(monkeypatch, failure) -> None:
    async def scenario() -> None:
        entered = threading.Event()
        release = threading.Event()
        settled = threading.Event()

        def blocking(self, deadline):
            entered.set()
            assert release.wait(max(0.0, deadline - time.monotonic()))
            settled.set()
            if failure is not None:
                raise failure("original boundary failure")
            return object()

        monkeypatch.setattr(CompositionRoot, "_settle_control_completion_boundary_blocking", blocking)
        root = CompositionRoot.__new__(CompositionRoot)
        task = asyncio.create_task(root._settle_control_completion_boundary(time.monotonic() + 2.0))
        try:
            assert await asyncio.to_thread(entered.wait, 1.0)
            for _ in range(2):
                task.cancel()
                # A loop barrier lets the cancellation reach the awaiting task.
                checkpoint = asyncio.get_running_loop().create_future()
                asyncio.get_running_loop().call_soon(checkpoint.set_result, None)
                await checkpoint
                assert not task.done()
                assert not settled.is_set()
            release.set()
            with pytest.raises(asyncio.CancelledError if failure is None else failure):
                await task
            assert settled.is_set()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
