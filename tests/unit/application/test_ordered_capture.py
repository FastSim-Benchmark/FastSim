from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from fastsim.application.recording_services import _lifecycle_envelope
from fastsim.application.services import _EventJournal
from fastsim.control import ControlAuditEnvelope, ControlAuditHub, ControlEvent, ControlEventKind
from fastsim.runtime import (
    BackendTick,
    ObservationHub,
    ObservationSnapshot,
    RecordingCaptureContext,
    RecordingHistoryUnavailableError,
    RecordingSource,
    RuntimeEventKind,
    RuntimeKernel,
)


class _Backend:
    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        del plan, seed
        return BackendTick(0, 0.0)

    def reset(self, *, seed: int) -> BackendTick:
        del seed
        return BackendTick(0, 0.0)

    def step(self) -> BackendTick:
        return BackendTick(1, 0.01)

    def read_observation(self, entity_id: str, provider_key: str) -> object:
        raise AssertionError(f"unexpected observation read: {entity_id}:{provider_key}")

    def close(self) -> None:
        return None


def _capture_trace(subscription_order: tuple[str, ...]) -> tuple[tuple[int, ...], tuple[int, ...]]:
    run_id = "ordered-capture-run"
    plan_digest = "a" * 64
    context = RecordingCaptureContext(run_id)
    kernel = RuntimeKernel(
        SimpleNamespace(runtime={"seed": 1, "physics_hz": 100.0}),
        _Backend(),
        run_id=run_id,
        record_sequence_allocator=context.next_sequence,
    )
    journal = _EventJournal(
        run_id=run_id,
        plan_digest=plan_digest,
        capacity=8,
        committed=lambda: None,
        record_sequence_allocator=context.next_sequence,
    )
    audit = ControlAuditHub(record_sequence_allocator=context.next_sequence)
    subscriptions: dict[str, object] = {}
    for source in subscription_order:
        if source == "lifecycle":
            subscriptions[source] = kernel.subscribe_events(8)
        elif source == "observations":
            subscriptions[source] = kernel.observations.subscribe(8)
        elif source == "events":
            subscriptions[source] = journal.subscribe(8, 4096, "fail_run", ())
        elif source == "control":
            subscriptions[source] = audit.subscribe(8, 4096)
        else:  # pragma: no cover - test input is fixed
            raise AssertionError(source)
    assert context.last_sequence == 0

    runtime_event = kernel._record_event(RuntimeEventKind.STATE_CHANGED, {"phase": "test"})
    assert kernel.observations.begin_generation(1) is None
    kernel.observations.collect(
        tick=0,
        sim_time_seconds=0.0,
        generation=1,
        read=lambda *_: None,
        captured_monotonic_ns=1,
    )
    journal.publish(instance="publisher", topic="test.ready", payload={"ready": True})
    audit.publish_event(
        ControlEvent(
            sequence=1,
            kind=ControlEventKind.SESSION_HEARTBEAT,
            generation=1,
            sim_tick=0,
            sim_time_s=0.0,
            received_monotonic_ns=1,
            session_id="session-audit",
        )
    )

    lifecycle_item = subscriptions["lifecycle"].get(0)  # type: ignore[attr-defined]
    observation_item = subscriptions["observations"].get(0)  # type: ignore[attr-defined]
    event_item = subscriptions["events"].get(0)  # type: ignore[attr-defined]
    control_item = subscriptions["control"].get(0)  # type: ignore[attr-defined]
    assert lifecycle_item is runtime_event
    assert isinstance(observation_item, ObservationSnapshot)
    assert isinstance(control_item, ControlAuditEnvelope)
    lifecycle_projection = _lifecycle_envelope(lifecycle_item, plan_digest)
    record_sequences = (
        lifecycle_projection.record_sequence,
        observation_item.record_sequence,
        event_item.record_sequence,
        control_item.record_sequence,
    )
    assert all(type(value) is int for value in record_sequences)
    source_sequences = (
        lifecycle_projection.lifecycle_sequence,
        observation_item.sequence,
        event_item.journal_sequence,
        control_item.sequence,
    )
    assert lifecycle_projection.record_sequence == runtime_event.record_sequence
    assert context.last_sequence == 4

    for subscription in subscriptions.values():
        subscription.close()  # type: ignore[attr-defined]
    audit.close()
    kernel.close(timeout=2.0)
    return record_sequences, source_sequences  # type: ignore[return-value]


def test_four_sources_share_one_monotonic_sequence_independent_of_subscription_order() -> None:
    forward = _capture_trace(("lifecycle", "observations", "events", "control"))
    reverse = _capture_trace(("control", "events", "observations", "lifecycle"))
    assert forward == reverse
    record_sequences, source_sequences = forward
    assert record_sequences == (1, 2, 3, 4)
    assert source_sequences == (1, 1, 1, 1)


def test_independent_publishers_keep_nullable_record_sequence_without_capture_context() -> None:
    run_id = "independent-interface-run"
    plan_digest = "b" * 64
    kernel = RuntimeKernel(
        SimpleNamespace(runtime={"seed": 1, "physics_hz": 100.0}),
        _Backend(),
        run_id=run_id,
    )
    runtime_subscription = kernel.subscribe_events(2)
    observation_subscription = kernel.observations.subscribe(2)
    journal = _EventJournal(
        run_id=run_id,
        plan_digest=plan_digest,
        capacity=2,
        committed=lambda: None,
    )
    event_subscription = journal.subscribe(2, 4096, "fail_run", ())
    audit = ControlAuditHub()
    control_subscription = audit.subscribe(2, 4096)

    kernel._record_event(RuntimeEventKind.STATE_CHANGED, {})
    kernel.observations.begin_generation(1)
    kernel.observations.collect(
        tick=0,
        sim_time_seconds=0.0,
        generation=1,
        read=lambda *_: None,
        captured_monotonic_ns=1,
    )
    journal.publish(instance="publisher", topic="test.ready", payload={})
    audit.publish_event(
        ControlEvent(
            sequence=1,
            kind=ControlEventKind.SESSION_HEARTBEAT,
            generation=1,
            sim_tick=0,
            sim_time_s=0.0,
            received_monotonic_ns=1,
            session_id="session-audit",
        )
    )
    assert runtime_subscription.get(0).record_sequence is None
    assert observation_subscription.get(0).record_sequence is None
    assert event_subscription.get(0).record_sequence is None
    assert control_subscription.get(0).record_sequence is None

    runtime_subscription.close()
    observation_subscription.close()
    event_subscription.close()
    control_subscription.close()
    audit.close()
    kernel.close(timeout=2.0)


def test_plugin_event_bootstrap_is_topic_filtered_exact_and_loss_explicit() -> None:
    context = RecordingCaptureContext("event-replay", {RecordingSource.PLUGIN_EVENT})
    journal = _EventJournal(
        run_id=context.run_id,
        plan_digest="c" * 64,
        capacity=3,
        committed=lambda: None,
        record_sequence_allocator=context.allocator_for(RecordingSource.PLUGIN_EVENT),
    )
    journal.publish(instance="other", topic="ignored", payload={"value": 0})
    first = journal.publish(instance="publisher", topic="action.first", payload={"value": 1})
    second = journal.publish(instance="publisher", topic="action.second", payload={"value": 2})
    subscription = journal.subscribe(
        2,
        4096,
        "fail_run",
        ("plugin/publisher/action.",),
        replay_history=True,
        from_record_sequence=1,
    )
    first_envelope = subscription.get(0)
    second_envelope = subscription.get(0)
    assert (first_envelope.journal_sequence, second_envelope.journal_sequence) == (
        first.sequence,
        second.sequence,
    )
    assert (first_envelope.record_sequence, second_envelope.record_sequence) == (2, 3)
    subscription.close()

    with pytest.raises(RecordingHistoryUnavailableError, match="capacity"):
        journal.subscribe(1, 4096, "fail_run", (), replay_history=True, from_record_sequence=1)

    journal.publish(instance="publisher", topic="action.third", payload={"value": 3})
    with pytest.raises(RecordingHistoryUnavailableError, match="evicted"):
        journal.subscribe(4, 4096, "fail_run", (), replay_history=True, from_record_sequence=1)


def test_observation_subscribe_publish_race_has_no_gap_or_duplicate() -> None:
    for iteration in range(32):
        context = RecordingCaptureContext(
            f"observation-race-{iteration}",
            {RecordingSource.OBSERVATION},
        )
        hub = ObservationHub(
            run_id=context.run_id,
            record_sequence_allocator=context.allocator_for(RecordingSource.OBSERVATION),
        )
        hub.begin_generation(1)
        barrier = threading.Barrier(2)

        def publish(
            selected_barrier: threading.Barrier,
            selected_hub: ObservationHub,
        ) -> ObservationSnapshot:
            selected_barrier.wait()
            return selected_hub.collect(
                tick=0,
                sim_time_seconds=0.0,
                generation=1,
                read=lambda *_: None,
                captured_monotonic_ns=1,
            ).snapshot

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(publish, barrier, hub)
            barrier.wait()
            subscription = hub.subscribe(
                capacity=2,
                replay_history=True,
                from_record_sequence=1,
            )
            published = future.result(timeout=1.0)
        assert subscription.get(0.1) is published
        with pytest.raises(TimeoutError):
            subscription.get(0)
        subscription.close()
        hub.close()


def test_plugin_event_subscribe_publish_race_has_no_gap_or_duplicate() -> None:
    for iteration in range(32):
        context = RecordingCaptureContext(
            f"event-race-{iteration}",
            {RecordingSource.PLUGIN_EVENT},
        )
        journal = _EventJournal(
            run_id=context.run_id,
            plan_digest="d" * 64,
            capacity=4,
            committed=lambda: None,
            record_sequence_allocator=context.allocator_for(RecordingSource.PLUGIN_EVENT),
        )
        barrier = threading.Barrier(2)

        def publish(
            selected_barrier: threading.Barrier,
            selected_journal: _EventJournal,
        ) -> None:
            selected_barrier.wait()
            selected_journal.publish(instance="publisher", topic="race", payload={})

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(publish, barrier, journal)
            barrier.wait()
            subscription = journal.subscribe(
                2,
                4096,
                "fail_run",
                (),
                replay_history=True,
                from_record_sequence=1,
            )
            future.result(timeout=1.0)
        assert subscription.get(0.1).record_sequence == 1
        with pytest.raises(TimeoutError):
            subscription.get(0)
        subscription.close()
