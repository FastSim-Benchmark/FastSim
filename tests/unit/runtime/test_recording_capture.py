from __future__ import annotations

import pickle
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from fastsim.runtime import (
    BackendTick,
    ObservationGenerationBarrier,
    ObservationHub,
    ObservationSnapshot,
    RecordingCaptureContext,
    RecordingSequencer,
    RuntimeEvent,
    RuntimeEventKind,
    RuntimeKernel,
    RuntimeState,
)
from fastsim.runtime.errors import RuntimeInvariantError
from fastsim.runtime.observations import ObservationSchemaError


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


def _plan() -> SimpleNamespace:
    return SimpleNamespace(runtime={"seed": 7, "physics_hz": 100.0})


def test_recording_sequencer_is_thread_safe_monotonic_and_process_local() -> None:
    sequencer = RecordingSequencer()
    with ThreadPoolExecutor(max_workers=8) as pool:
        values = list(pool.map(lambda _: sequencer.allocate(), range(800)))
    assert sorted(values) == list(range(1, 801))
    assert sequencer.last_sequence == 800
    with pytest.raises(TypeError, match="cannot be pickled"):
        pickle.dumps(sequencer)

    context = RecordingCaptureContext("run-recording")
    assert context.last_sequence == 0
    assert context.next_sequence() == 1
    with pytest.raises(TypeError, match="cannot be pickled"):
        pickle.dumps(context)


def test_record_sequence_fields_are_additive_and_reject_non_positive_or_bool() -> None:
    event = RuntimeEvent(
        sequence=1,
        run_id="run-recording",
        kind=RuntimeEventKind.PREPARED,
        state=RuntimeState.READY,
        tick=0,
        sim_time_seconds=0.0,
        wall_time_seconds=0.0,
        generation=1,
    )
    assert event.record_sequence is None
    assert ObservationSnapshot(
        run_id="run-recording",
        generation=1,
        sim_tick=0,
        sim_time_s=0.0,
        sequence=1,
        captured_monotonic_ns=1,
        schema_version="fastsim.observation/1",
        values={},
    ).record_sequence is None
    assert ObservationGenerationBarrier(
        run_id="run-recording",
        previous_generation=1,
        generation=2,
        sequence=2,
        captured_monotonic_ns=2,
    ).record_sequence is None

    for invalid in (True, 0, -1):
        with pytest.raises(RuntimeInvariantError):
            RuntimeEvent(
                sequence=1,
                run_id="run-recording",
                kind=RuntimeEventKind.PREPARED,
                state=RuntimeState.READY,
                tick=0,
                sim_time_seconds=0.0,
                wall_time_seconds=0.0,
                generation=1,
                record_sequence=invalid,
            )
        with pytest.raises(ObservationSchemaError):
            ObservationSnapshot(
                run_id="run-recording",
                generation=1,
                sim_tick=0,
                sim_time_s=0.0,
                sequence=1,
                captured_monotonic_ns=1,
                schema_version="fastsim.observation/1",
                values={},
                record_sequence=invalid,
            )
        with pytest.raises(ObservationSchemaError):
            ObservationGenerationBarrier(
                run_id="run-recording",
                previous_generation=1,
                generation=2,
                sequence=2,
                captured_monotonic_ns=2,
                record_sequence=invalid,
            )


def test_observation_snapshot_and_reset_barrier_allocate_once_at_initial_construction() -> None:
    context = RecordingCaptureContext("run-recording")
    hub = ObservationHub(run_id=context.run_id, record_sequence_allocator=context.next_sequence)
    assert hub.subscribe().closed is False
    assert context.last_sequence == 0
    assert hub.begin_generation(1) is None
    first = hub.collect(
        tick=0,
        sim_time_seconds=0.0,
        generation=1,
        read=lambda *_: None,
        captured_monotonic_ns=1,
    ).snapshot
    barrier = hub.begin_generation(2)
    assert barrier is not None
    second = hub.collect(
        tick=0,
        sim_time_seconds=0.0,
        generation=2,
        read=lambda *_: None,
        captured_monotonic_ns=2,
    ).snapshot
    assert (first.record_sequence, barrier.record_sequence, second.record_sequence) == (1, 2, 3)
    assert context.last_sequence == 3
    hub.close()


@pytest.mark.xfail(
    strict=True,
    reason="01E blocker: pre-subscription lifecycle/observation history is not atomically replayed",
)
def test_record_subscriber_must_not_begin_after_an_unexplained_startup_sequence_prefix() -> None:
    context = RecordingCaptureContext("run-recording")
    kernel = RuntimeKernel(
        _plan(),
        _Backend(),
        run_id=context.run_id,
        record_sequence_allocator=context.next_sequence,
    )
    subscription = None
    try:
        kernel.prepare(timeout=2.0)
        startup_last = context.last_sequence
        assert startup_last > 0
        subscription = kernel.subscribe_events()
        kernel._record_event(RuntimeEventKind.STATE_CHANGED, {"test": "post-subscribe"})
        first_visible = subscription.get(0.1)
    finally:
        if subscription is not None:
            subscription.close()
        kernel.close(timeout=2.0)

    assert first_visible.record_sequence == 1


@pytest.mark.xfail(
    strict=True,
    reason="01E blocker: ordered source selection mask is not yet injected per compiled demand",
)
def test_event_only_capture_must_not_allocate_runtime_or_observation_sequences() -> None:
    context = RecordingCaptureContext("run-recording")
    kernel = RuntimeKernel(
        _plan(),
        _Backend(),
        run_id=context.run_id,
        record_sequence_allocator=context.next_sequence,
    )
    try:
        kernel.prepare(timeout=2.0)
    finally:
        kernel.close(timeout=2.0)

    # This models a compiled data consumer selecting only event.subscribe.
    # Runtime lifecycle and observation publications must remain outside its
    # sequence space until composition supplies an identity-neutral source mask.
    assert context.last_sequence == 0
