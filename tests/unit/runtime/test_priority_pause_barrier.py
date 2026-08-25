from __future__ import annotations

import threading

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
