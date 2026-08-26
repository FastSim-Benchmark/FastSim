from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from fastsim.runtime import (
    BackendObservationProvider,
    BackendTick,
    CommittedTickEnvelope,
    EntityId,
    ObservationDescriptor,
    ObservationKey,
    RuntimeEventKind,
    RuntimeKernel,
    RuntimeService,
)


class _Backend:
    def __init__(self) -> None:
        self.tick = 0

    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        del plan, seed
        self.tick = 0
        return BackendTick(0, 0.0)

    def reset(self, *, seed: int) -> BackendTick:
        del seed
        self.tick = 0
        return BackendTick(0, 0.0)

    def step(self) -> BackendTick:
        self.tick += 1
        return BackendTick(self.tick, self.tick / 60.0)

    def read_observation(self, entity_id: str, provider_key: str) -> object:
        del entity_id, provider_key
        return np.asarray([self.tick], dtype=np.int64)

    def close(self) -> None:
        return None


_DESCRIPTOR = ObservationDescriptor(
    key=ObservationKey("robot.joint_position"),
    entity_id=EntityId("robot"),
    schema="fastsim.test@1",
    shape=(1,),
    dtype="int64",
    frame="world",
)


class _FailingProvider:
    descriptor = _DESCRIPTOR

    def sample(self, context: object) -> object:
        del context
        raise RuntimeError("injected observation failure")


def _kernel() -> RuntimeKernel:
    kernel = RuntimeKernel(
        SimpleNamespace(runtime={"seed": 7, "physics_hz": 60.0}),
        _Backend(),
        run_id="run-recording-test",
    )
    kernel.observations.register(BackendObservationProvider(_DESCRIPTOR))
    return kernel


def test_committed_tick_is_none_before_prepare_and_published_after_both_snapshots() -> None:
    kernel = _kernel()
    service = RuntimeService(kernel)
    subscription = kernel.subscribe_events(32)
    assert service.committed_tick is None

    kernel.prepare()
    committed = service.committed_tick
    assert committed == CommittedTickEnvelope(
        run_id="run-recording-test",
        generation=1,
        sim_tick=0,
        sim_time_s=0.0,
        observation_sequence=1,
        captured_monotonic_ns=committed.captured_monotonic_ns,  # type: ignore[union-attr]
    )
    assert committed is not None
    assert kernel.world_state.latest_snapshot().captured_monotonic_ns == committed.captured_monotonic_ns
    assert kernel.observations.latest_snapshot().captured_monotonic_ns == committed.captured_monotonic_ns

    events = []
    while True:
        try:
            events.append(subscription.get(0.001))
        except TimeoutError:
            break
    world_event = next(item for item in events if item.kind is RuntimeEventKind.WORLD_STATE_COMMITTED)
    observation_event = next(item for item in events if item.kind is RuntimeEventKind.OBSERVATION_COMMITTED)
    assert world_event.committed is None
    assert observation_event.committed == committed
    kernel.close()


def test_committed_tick_advances_on_step_and_starts_new_generation_at_tick_zero() -> None:
    kernel = _kernel()
    kernel.prepare()
    first = kernel.committed_tick
    kernel.start()
    kernel.pause()
    kernel.single_step()
    second = kernel.committed_tick
    assert first is not None and second is not None
    assert second.generation == 1
    assert second.sim_tick > first.sim_tick
    assert second.observation_sequence > first.observation_sequence

    kernel.reset()
    third = kernel.committed_tick
    assert third is not None
    assert (third.generation, third.sim_tick, third.sim_time_s) == (2, 0, 0.0)
    assert third.observation_sequence > second.observation_sequence
    kernel.close()


def test_failed_observation_does_not_publish_a_partially_committed_envelope() -> None:
    kernel = RuntimeKernel(
        SimpleNamespace(runtime={"seed": 7, "physics_hz": 60.0}),
        _Backend(),
        run_id="run-failed-commit",
    )
    kernel.observations.register(_FailingProvider())
    with pytest.raises(Exception, match="required observation provider failed"):
        kernel.prepare()
    assert kernel.committed_tick is None
    assert not any(
        event.kind is RuntimeEventKind.OBSERVATION_COMMITTED for event in kernel.event_history
    )
    world_commit = next(
        event for event in kernel.event_history if event.kind is RuntimeEventKind.WORLD_STATE_COMMITTED
    )
    assert world_commit.committed is None
