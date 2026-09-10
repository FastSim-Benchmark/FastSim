from __future__ import annotations

import threading
from contextlib import suppress

import pytest

from fastsim.runtime import (
    BackendTick,
    InvalidRuntimeStateError,
    RuntimeEventKind,
    RuntimeFailedError,
    RuntimeKernel,
    RuntimeOptions,
    RuntimeState,
)


class _Backend:
    def __init__(self, *, block_start: bool = False, block_step: bool = False) -> None:
        self.tick = 0
        self.step_count = 0
        self.block_start = block_start
        self.block_step = block_step
        self.start_entered = threading.Event()
        self.start_release = threading.Event()
        self.step_entered = threading.Event()
        self.step_release = threading.Event()

    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        del plan, seed
        return BackendTick(0, 0.0)

    def start(self) -> None:
        self.start_entered.set()
        if self.block_start and not self.start_release.wait(2.0):
            raise TimeoutError("test did not release Runtime start")

    def reset(self, *, seed: int) -> BackendTick:
        del seed
        self.tick = 0
        return BackendTick(0, 0.0)

    def step(self) -> BackendTick:
        self.step_entered.set()
        if self.block_step and not self.step_release.wait(2.0):
            raise TimeoutError("test did not release Runtime physics")
        self.step_count += 1
        self.tick += 1
        return BackendTick(self.tick, self.tick * 0.01)

    def read_observation(self, entity_id: str, provider_key: str) -> object:
        raise AssertionError((entity_id, provider_key))

    def close(self) -> None:
        return None


class _Marker:
    def __init__(self, name: str, trace: list[tuple[str, int]]) -> None:
        self.operation = f"tests.{name}"
        self._name = name
        self._trace = trace

    def execute(self, backend: object, context: object) -> None:
        del backend
        self._trace.append((self._name, context.tick))


class _FailingMarker:
    operation = "tests.fail-before-pause"

    def execute(self, backend: object, context: object) -> None:
        del backend, context
        raise RuntimeError("pause-prefix mutation failed")


def _kernel(backend: _Backend) -> RuntimeKernel:
    return RuntimeKernel(
        {"runtime": {"seed": 3, "physics_hz": 100.0}},
        backend,
        run_id="priority-pause-test",
        options=RuntimeOptions(mailbox_batch_limit=1, step_pacing_seconds=None),
    )


def test_pause_accepted_between_ticks_drains_full_prefix_without_starting_physics() -> None:
    backend = _Backend(block_start=True)
    runtime = _kernel(backend)
    trace: list[tuple[str, int]] = []
    pause_tickets = []
    runtime.add_callback(
        RuntimeEventKind.STARTED,
        lambda event: pause_tickets.append(runtime.request_pause()),
        name="pause-at-started-boundary",
    )
    runtime.prepare(1.0)
    start = runtime.request_start()
    assert backend.start_entered.wait(1.0)
    first = runtime.submit_authority(_Marker("first", trace))
    second = runtime.submit_authority(_Marker("second", trace))
    backend.start_release.set()
    start.result(1.0)

    assert len(pause_tickets) == 1
    paused = pause_tickets[0].result(1.0)
    first.result(0.0)
    second.result(0.0)
    assert paused.state is RuntimeState.PAUSED
    assert paused.tick == 0
    assert backend.step_count == 0
    assert trace == [("first", 0), ("second", 0)]

    accepted = {
        event.details["operation"]: event.details["submission_sequence"]
        for event in runtime.event_history
        if event.kind is RuntimeEventKind.COMMAND_ACCEPTED
        and event.details.get("operation") in {"tests.first", "tests.second", "pause"}
    }
    assert accepted["tests.first"] < accepted["tests.second"] < accepted["pause"]
    runtime.close(1.0)


def test_pause_during_physics_commits_only_that_tick_and_defers_later_mutation() -> None:
    backend = _Backend(block_step=True)
    runtime = _kernel(backend)
    trace: list[tuple[str, int]] = []
    runtime.prepare(1.0)
    runtime.start(1.0)
    assert backend.step_entered.wait(1.0)

    first = runtime.submit_authority(_Marker("first", trace))
    second = runtime.submit_authority(_Marker("second", trace))
    pause = runtime.request_pause()
    after = runtime.submit_authority(_Marker("after", trace))
    backend.step_release.set()

    paused = pause.result(1.0)
    first.result(0.0)
    second.result(0.0)
    after.result(1.0)
    assert paused.state is RuntimeState.PAUSED
    assert paused.tick == 1
    assert runtime.state is RuntimeState.PAUSED
    assert runtime.snapshot.tick == 1
    assert backend.step_count == 1
    assert trace == [("first", 1), ("second", 1), ("after", 1)]

    accepted = {
        event.details["operation"]: event.details["submission_sequence"]
        for event in runtime.event_history
        if event.kind is RuntimeEventKind.COMMAND_ACCEPTED
        and event.details.get("operation") in {"tests.first", "tests.second", "pause", "tests.after"}
    }
    assert accepted["tests.first"] < accepted["tests.second"] < accepted["pause"] < accepted["tests.after"]
    runtime.close(1.0)


def _assert_fenced_pause_at_between_tick_boundary(iteration: int) -> None:
    backend = _Backend()
    runtime = _kernel(backend)
    trace: list[tuple[str, int]] = []
    step_completed = threading.Event()
    release_boundary = threading.Event()

    def hold_after_commit(event: object) -> None:
        if getattr(event, "tick", None) != 1:
            return
        step_completed.set()
        if not release_boundary.wait(1.0):
            raise TimeoutError("test did not install the fenced pause")

    try:
        runtime.add_callback(
            RuntimeEventKind.STEP_COMPLETED,
            hold_after_commit,
            name=f"hold-after-commit-{iteration}",
        )
        runtime.prepare(1.0)
        runtime.start(1.0)
        assert step_completed.wait(1.0)

        def close_gate_and_submit_boundary():
            boundary = runtime.submit_authority(_Marker("completion-boundary", trace))
            release_boundary.set()
            return boundary

        boundary, paused = runtime._pause_with_fence(close_gate_and_submit_boundary, 1.0)
        boundary.result(0.0)
        committed = runtime.committed_tick
        assert committed is not None
        assert paused.state is RuntimeState.PAUSED
        assert (paused.tick, committed.sim_tick, backend.step_count) == (1, 1, 1)
        assert trace == [("completion-boundary", 1)]
    finally:
        release_boundary.set()
        with suppress(Exception):
            runtime.close(1.0)


def test_fenced_pause_prevents_a_between_tick_mutation_from_committing_the_next_tick_100_times() -> None:
    for iteration in range(100):
        _assert_fenced_pause_at_between_tick_boundary(iteration)


def test_fenced_pause_failure_does_not_install_a_pause_barrier() -> None:
    backend = _Backend(block_step=True)
    runtime = _kernel(backend)
    runtime.prepare(1.0)
    runtime.start(1.0)
    assert backend.step_entered.wait(1.0)

    def fail_fence() -> None:
        raise RuntimeError("injected fence failure")

    with pytest.raises(RuntimeError, match="injected fence failure"):
        runtime._request_pause_with_fence(fail_fence)
    assert runtime.state is RuntimeState.RUNNING
    assert not any(
        event.kind is RuntimeEventKind.COMMAND_ACCEPTED and event.details.get("operation") == "pause"
        for event in runtime.event_history
    )

    pause = runtime.request_pause()
    backend.step_release.set()
    assert pause.result(1.0).state is RuntimeState.PAUSED
    runtime.close(1.0)


def test_fenced_pause_reuses_an_existing_barrier_and_executes_the_fence_once() -> None:
    backend = _Backend(block_step=True)
    runtime = _kernel(backend)
    runtime.prepare(1.0)
    runtime.start(1.0)
    assert backend.step_entered.wait(1.0)
    first = runtime.request_pause()
    fence_calls = 0

    def fence() -> str:
        nonlocal fence_calls
        fence_calls += 1
        return "gate-closed"

    value, reused = runtime._request_pause_with_fence(fence)
    assert value == "gate-closed"
    assert reused is first
    assert fence_calls == 1
    accepted_pauses = [
        event
        for event in runtime.event_history
        if event.kind is RuntimeEventKind.COMMAND_ACCEPTED and event.details.get("operation") == "pause"
    ]
    assert len(accepted_pauses) == 1

    backend.step_release.set()
    assert reused.result(1.0).state is RuntimeState.PAUSED
    runtime.close(1.0)


def test_failing_prefix_mutation_fails_pause_without_starting_an_extra_tick() -> None:
    backend = _Backend(block_start=True)
    runtime = _kernel(backend)
    pause_tickets = []
    runtime.add_callback(
        RuntimeEventKind.STARTED,
        lambda event: pause_tickets.append(runtime.request_pause()),
        name="pause-after-failing-prefix",
    )
    runtime.prepare(1.0)
    start = runtime.request_start()
    assert backend.start_entered.wait(1.0)
    failed = runtime.submit_authority(_FailingMarker())
    backend.start_release.set()
    start.result(1.0)

    with pytest.raises(RuntimeError, match="pause-prefix mutation failed"):
        failed.result(1.0)
    with pytest.raises(RuntimeFailedError):
        pause_tickets[0].result(1.0)
    assert runtime.state is RuntimeState.FAILED
    assert backend.step_count == 0
    runtime.close(1.0)


def test_public_pause_rejects_an_already_paused_runtime_without_side_effects() -> None:
    backend = _Backend(block_start=True)
    runtime = _kernel(backend)
    pause_tickets = []
    runtime.add_callback(
        RuntimeEventKind.STARTED,
        lambda event: pause_tickets.append(runtime.request_pause()),
        name="pause-at-started-boundary",
    )
    runtime.prepare(1.0)
    start = runtime.request_start()
    assert backend.start_entered.wait(1.0)
    backend.start_release.set()
    start.result(1.0)
    assert pause_tickets[0].result(1.0).state is RuntimeState.PAUSED

    before_snapshot = runtime.snapshot
    before_events = runtime.event_history
    with pytest.raises(InvalidRuntimeStateError) as captured:
        runtime.pause(0.1)

    assert captured.value.operation == "pause"
    assert captured.value.current_state == "paused"
    assert captured.value.allowed_states == ("running",)
    after_snapshot = runtime.snapshot
    assert (
        after_snapshot.state,
        after_snapshot.generation,
        after_snapshot.tick,
        after_snapshot.sim_time_seconds,
    ) == (
        before_snapshot.state,
        before_snapshot.generation,
        before_snapshot.tick,
        before_snapshot.sim_time_seconds,
    )
    assert runtime.event_history == before_events
    assert backend.step_count == 0
    runtime.close(1.0)


def test_pause_during_mailbox_drain_preserves_later_mutations_25_times() -> None:
    """A post-pause mutation already dequeued while RUNNING must run PAUSED."""
    for iteration in range(25):
        entered = threading.Event()
        release = threading.Event()

        class GatedKernel(RuntimeKernel):
            gated = False

            def _next_mailbox_envelope(self, entered=entered, release=release):
                if self.state is RuntimeState.RUNNING and not self.gated:
                    self.gated = True
                    entered.set()
                    if not release.wait(2.0):
                        raise TimeoutError("test did not release mailbox drain")
                return super()._next_mailbox_envelope()

        backend = _Backend()
        runtime = GatedKernel(
            {"runtime": {"seed": 3, "physics_hz": 100.0}}, backend,
            run_id=f"pause-mailbox-race-{iteration}",
            options=RuntimeOptions(mailbox_batch_limit=1, step_pacing_seconds=None),
        )
        trace = []
        try:
            runtime.prepare(1.0)
            runtime.start(1.0)
            assert entered.wait(1.0)
            pause = runtime.request_pause()
            later = runtime.submit_authority(_Marker("after-pause", trace))
            release.set()
            paused = pause.result(1.0)
            later.result(0.2)
            assert paused.state is RuntimeState.PAUSED
            assert runtime.state is RuntimeState.PAUSED
            assert trace == [("after-pause", paused.tick)]
            assert backend.step_count == paused.tick
        finally:
            release.set()
            runtime.close(1.0)
