from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import pytest

from fastsim.runtime import (
    BackendTick,
    CooperativeExecutionContext,
    ObservationGenerationBarrier,
    ObservationHub,
    ObservationSnapshot,
    RuntimeEventKind,
    RuntimeKernel,
    RuntimeOptions,
    SubscriptionOverflowPolicy,
    TicketCancelledError,
    TicketExpiredError,
    TicketState,
)


class Backend:
    def __init__(self) -> None:
        self.applied: list[int] = []
        self.tick = 0

    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        return BackendTick(0, 0.0)

    def reset(self, *, seed: int) -> BackendTick:
        self.tick = 0
        return BackendTick(0, 0.0)

    def step(self) -> BackendTick:
        self.tick += 1
        return BackendTick(self.tick, self.tick * 0.01)

    def read_observation(self, entity_id: str, provider_key: str) -> object:
        raise AssertionError("round-3 tests register no providers")

    def close(self) -> None:
        pass


@dataclass
class AtomicCommand:
    value: int
    entered: threading.Event | None = None
    release: threading.Event | None = None

    @property
    def operation(self) -> str:
        return f"round3.atomic.{self.value}"

    def execute(self, backend: Backend, context: object) -> int:
        if self.entered is not None:
            self.entered.set()
        if self.release is not None and not self.release.wait(2):
            raise TimeoutError("atomic command gate timed out")
        backend.applied.append(self.value)
        return self.value


@dataclass
class CooperativeCommand:
    value: int
    entered: threading.Event | None = None
    release: threading.Event | None = None

    @property
    def operation(self) -> str:
        return f"round3.cooperative.{self.value}"

    def execute_cooperatively(
        self,
        backend: Backend,
        context: CooperativeExecutionContext,
    ) -> int:
        if self.entered is not None:
            self.entered.set()
        if self.release is not None and not self.release.wait(2):
            raise TimeoutError("cooperative command gate timed out")
        context.safe_point("before_backend_append")
        backend.applied.append(self.value)
        return self.value


def runtime_for(
    backend: Backend,
    *,
    mailbox_capacity: int = 64,
    event_history_capacity: int = 4096,
) -> RuntimeKernel:
    return RuntimeKernel(
        {"runtime": {"seed": 73, "physics_hz": 100.0}},
        backend,
        options=RuntimeOptions(
            mailbox_capacity=mailbox_capacity,
            mailbox_batch_limit=64,
            event_history_capacity=event_history_capacity,
        ),
    )


def command_events(runtime: RuntimeKernel, ticket_id: int):
    return [
        event
        for event in runtime.event_history
        if event.kind
        in {
            RuntimeEventKind.COMMAND_ACCEPTED,
            RuntimeEventKind.COMMAND_STARTED,
            RuntimeEventKind.COMMAND_TERMINATED,
        }
        and event.details["ticket_id"] == ticket_id
    ]


def test_con_009_queued_running_atomic_and_cooperative_cancellation() -> None:
    backend = Backend()
    runtime = runtime_for(backend)
    runtime.prepare(1)

    atomic_entered = threading.Event()
    atomic_release = threading.Event()
    atomic = runtime.submit_authority(AtomicCommand(1, atomic_entered, atomic_release))
    assert atomic_entered.wait(1)
    queued = runtime.submit_authority(CooperativeCommand(2))
    assert queued.cancel() is True
    atomic_release.set()
    assert atomic.result(1) == 1
    with pytest.raises(TicketCancelledError):
        queued.result(1)
    assert backend.applied == [1]

    atomic_entered = threading.Event()
    atomic_release = threading.Event()
    atomic = runtime.submit_authority(AtomicCommand(3, atomic_entered, atomic_release))
    assert atomic_entered.wait(1)
    assert atomic.state is TicketState.RUNNING
    assert atomic.cancel() is False
    atomic_release.set()
    assert atomic.result(1) == 3

    cooperative_entered = threading.Event()
    cooperative_release = threading.Event()
    cooperative = runtime.submit_authority(CooperativeCommand(4, cooperative_entered, cooperative_release))
    assert cooperative_entered.wait(1)
    assert cooperative.state is TicketState.RUNNING
    assert cooperative.cancel() is True
    assert cooperative.cancellation_requested is True
    cooperative_release.set()
    with pytest.raises(TicketCancelledError):
        cooperative.result(1)
    assert cooperative.state is TicketState.CANCELLED
    assert backend.applied == [1, 3]
    runtime.close(1)


def test_con_009_completion_cancel_race_has_one_terminal_event() -> None:
    backend = Backend()
    runtime = runtime_for(backend)
    runtime.prepare(1)
    for value in range(100):
        entered = threading.Event()
        release = threading.Event()
        ticket = runtime.submit_authority(CooperativeCommand(value, entered, release))
        assert entered.wait(1)
        cancel_result: list[bool] = []

        def cancel(local_ticket=ticket, results=cancel_result) -> None:
            results.append(local_ticket.cancel())

        canceller = threading.Thread(target=cancel)
        canceller.start()
        release.set()
        canceller.join(1)
        assert not canceller.is_alive()
        try:
            ticket.result(1)
        except TicketCancelledError:
            assert ticket.state is TicketState.CANCELLED
        else:
            assert ticket.state is TicketState.SUCCEEDED
        terminal = [
            event
            for event in command_events(runtime, ticket.ticket_id)
            if event.kind is RuntimeEventKind.COMMAND_TERMINATED
        ]
        assert len(terminal) == 1
        assert cancel_result in ([True], [False])
    runtime.close(1)


def test_obs_013_initial_snapshot_then_reset_barrier_then_tick_zero() -> None:
    backend = Backend()
    runtime = runtime_for(backend)
    subscription = runtime.observations.subscribe(capacity=8)
    prepared = runtime.prepare(1)
    first = subscription.get(1)
    assert isinstance(first, ObservationSnapshot)
    assert (first.run_id, first.generation, first.sim_tick, first.sequence) == (
        prepared.run_id,
        1,
        0,
        1,
    )

    runtime.reset(1)
    barrier = subscription.get(1)
    snapshot = subscription.get(1)
    assert isinstance(barrier, ObservationGenerationBarrier)
    assert barrier.run_id == prepared.run_id
    assert (barrier.previous_generation, barrier.generation, barrier.sequence) == (1, 2, 2)
    assert barrier.captured_monotonic_ns > 0 and barrier.schema_version
    assert isinstance(snapshot, ObservationSnapshot)
    assert (snapshot.generation, snapshot.sim_tick, snapshot.sequence) == (2, 0, 3)
    assert snapshot.sequence > barrier.sequence

    runtime.reset(1)
    second_barrier = subscription.get(1)
    second_snapshot = subscription.get(1)
    assert isinstance(second_barrier, ObservationGenerationBarrier)
    assert (second_barrier.previous_generation, second_barrier.generation) == (2, 3)
    assert isinstance(second_snapshot, ObservationSnapshot)
    assert second_barrier.sequence < second_snapshot.sequence
    subscription.close()
    runtime.close(1)


@pytest.mark.parametrize("overflow", list(SubscriptionOverflowPolicy))
def test_obs_013_overflow_never_retains_an_orphan_new_generation_snapshot(
    overflow: SubscriptionOverflowPolicy,
) -> None:
    hub = ObservationHub(history_capacity=4, run_id=f"overflow-{overflow.value}")
    subscription = hub.subscribe(capacity=1, overflow=overflow)
    hub.begin_generation(1)
    hub.collect(tick=0, sim_time_seconds=0, generation=1, read=lambda *_: None)
    hub.begin_generation(2)
    hub.collect(tick=0, sim_time_seconds=0, generation=2, read=lambda *_: None)

    retained = []
    while not subscription.closed:
        try:
            retained.append(subscription.get(0.01))
        except TimeoutError:
            break
    for index, item in enumerate(retained):
        if isinstance(item, ObservationSnapshot) and item.generation == 2:
            assert any(
                isinstance(previous, ObservationGenerationBarrier) and previous.generation == 2
                for previous in retained[:index]
            )
    subscription.close()
    hub.close()


@pytest.mark.parametrize("overflow", list(SubscriptionOverflowPolicy))
def test_obs_013_hundred_resets_keep_slow_stream_causally_valid(
    overflow: SubscriptionOverflowPolicy,
) -> None:
    backend = Backend()
    runtime = runtime_for(backend)
    subscription = runtime.observations.subscribe(capacity=2, overflow=overflow)
    runtime.prepare(1)
    for _ in range(100):
        runtime.reset(1)
    retained = []
    while not subscription.closed:
        try:
            retained.append(subscription.get(0.01))
        except TimeoutError:
            break
    seen_generations = {1}
    for item in retained:
        if isinstance(item, ObservationGenerationBarrier):
            seen_generations.add(item.generation)
        else:
            assert item.generation in seen_generations
    subscription.close()
    runtime.close(1)


def test_det_005_public_command_trace_is_complete_and_replayable_under_concurrency() -> None:
    backend = Backend()
    runtime = runtime_for(backend, mailbox_capacity=2048, event_history_capacity=8192)
    runtime.prepare(1)
    tickets = []
    ticket_lock = threading.Lock()

    def producer(base: int) -> None:
        local = [runtime.submit_authority(AtomicCommand(base + offset)) for offset in range(100)]
        with ticket_lock:
            tickets.extend(local)

    producers = [threading.Thread(target=producer, args=(index * 100,)) for index in range(16)]
    for producer_thread in producers:
        producer_thread.start()
    for producer_thread in producers:
        producer_thread.join(5)
        assert not producer_thread.is_alive()
    assert len(tickets) == 1600
    for ticket in tickets:
        assert ticket.result(5) == int(ticket.operation.rsplit(".", 1)[1])

    command_ticket_ids = {ticket.ticket_id for ticket in tickets}
    events = [event for event in runtime.event_history if event.details.get("ticket_id") in command_ticket_ids]
    accepted = [event for event in events if event.kind is RuntimeEventKind.COMMAND_ACCEPTED]
    started = [event for event in events if event.kind is RuntimeEventKind.COMMAND_STARTED]
    terminal = [event for event in events if event.kind is RuntimeEventKind.COMMAND_TERMINATED]
    assert len(accepted) == len(started) == len(terminal) == 1600
    submission_sequences = sorted(event.details["submission_sequence"] for event in accepted)
    execution_sequences = sorted(event.details["execution_sequence"] for event in started)
    assert submission_sequences == list(range(min(submission_sequences), max(submission_sequences) + 1))
    assert execution_sequences == list(range(min(execution_sequences), max(execution_sequences) + 1))
    for ticket in tickets:
        trace = command_events(runtime, ticket.ticket_id)
        assert [event.kind for event in trace] == [
            RuntimeEventKind.COMMAND_ACCEPTED,
            RuntimeEventKind.COMMAND_STARTED,
            RuntimeEventKind.COMMAND_TERMINATED,
        ]
        assert trace[0].sequence < trace[1].sequence < trace[2].sequence
        assert all(event.details["operation"] == ticket.operation for event in trace)
        assert all(event.details["generation"] == ticket.generation for event in trace)
        assert trace[-1].details["state"] == TicketState.SUCCEEDED.value

    replay = [
        int(event.details["operation"].rsplit(".", 1)[1])
        for event in sorted(started, key=lambda item: item.details["execution_sequence"])
    ]
    assert replay == backend.applied
    runtime.close(1)


def test_det_005_sequences_are_runtime_scoped() -> None:
    first = runtime_for(Backend())
    second = runtime_for(Backend())
    first.prepare(1)
    second.prepare(1)
    first_ticket = first.submit_authority(AtomicCommand(1))
    second_ticket = second.submit_authority(AtomicCommand(2))
    assert first_ticket.result(1) == 1
    assert second_ticket.result(1) == 2
    assert first_ticket.submission_sequence == second_ticket.submission_sequence == 2
    assert first_ticket.execution_sequence == second_ticket.execution_sequence == 2
    first_events = command_events(first, first_ticket.ticket_id)
    second_events = command_events(second, second_ticket.ticket_id)
    assert [event.details["submission_sequence"] for event in first_events] == [2, 2, 2]
    assert [event.details["submission_sequence"] for event in second_events] == [2, 2, 2]
    first.close(1)
    second.close(1)


def test_det_005_cancel_and_expire_do_not_forge_execution_sequences() -> None:
    backend = Backend()
    runtime = runtime_for(backend)
    runtime.prepare(1)
    entered = threading.Event()
    release = threading.Event()
    blocker = runtime.submit_authority(AtomicCommand(1, entered, release))
    assert entered.wait(1)
    cancelled = runtime.submit_authority(AtomicCommand(2))
    expiring = runtime.submit_authority(
        AtomicCommand(3),
        execute_deadline_seconds=0.01,
    )
    assert cancelled.cancel() is True
    time.sleep(0.02)
    release.set()
    assert blocker.result(1) == 1
    with pytest.raises(TicketCancelledError):
        cancelled.result(1)
    with pytest.raises(TicketExpiredError):
        expiring.result(1)
    for ticket, terminal_state in (
        (cancelled, TicketState.CANCELLED),
        (expiring, TicketState.EXPIRED),
    ):
        trace = command_events(runtime, ticket.ticket_id)
        assert [event.kind for event in trace] == [
            RuntimeEventKind.COMMAND_ACCEPTED,
            RuntimeEventKind.COMMAND_TERMINATED,
        ]
        assert ticket.execution_sequence is None
        assert trace[-1].details["execution_sequence"] is None
        assert trace[-1].details["state"] == terminal_state.value
    assert backend.applied == [1]
    runtime.close(1)


def test_det_005_live_trace_receives_terminal_stop_event_before_stream_close() -> None:
    runtime = runtime_for(Backend())
    runtime.prepare(1)
    subscription = runtime.subscribe_events(capacity=64)
    runtime.stop(1)
    retained = []
    while True:
        try:
            retained.append(subscription.get(1))
        except RuntimeError:
            break
    stop_events = [event for event in retained if event.details.get("operation") == "stop"]
    assert [event.kind for event in stop_events] == [
        RuntimeEventKind.COMMAND_ACCEPTED,
        RuntimeEventKind.COMMAND_STARTED,
        RuntimeEventKind.COMMAND_TERMINATED,
    ]
    assert stop_events[-1].details["state"] == TicketState.SUCCEEDED.value
    runtime.wait_until_terminated(1)
    runtime.close(1)
