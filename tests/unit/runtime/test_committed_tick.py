from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import numpy as np
import pytest

from fastsim.runtime import (
    BackendObservationProvider,
    BackendTick,
    CommittedTickEnvelope,
    EntityId,
    ObservationContext,
    ObservationDescriptor,
    ObservationKey,
    RuntimeEventKind,
    RuntimeKernel,
    RuntimeOptions,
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

    def sample(self, context: ObservationContext) -> object:
        del context
        raise RuntimeError("injected observation failure")


class _SwitchableProvider:
    descriptor = _DESCRIPTOR

    def __init__(self) -> None:
        self.fail = False

    def sample(self, context: ObservationContext) -> object:
        if self.fail:
            raise RuntimeError("injected observation failure after a complete commit")
        return np.asarray([context.sim_tick], dtype=np.int64)


class _ResetBlockingProvider:
    descriptor = _DESCRIPTOR

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def sample(self, context: ObservationContext) -> object:
        if context.generation == 2 and context.sim_tick == 0:
            self.entered.set()
            if not self.release.wait(2.0):
                raise TimeoutError("test did not release reset observation collection")
        return np.asarray([context.sim_tick], dtype=np.int64)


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
    committed_state = service.committed_state
    assert committed_state is not None
    world_state, observation = committed_state
    assert world_state is kernel.world_state.latest_snapshot()
    assert observation is kernel.observations.latest_snapshot()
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
    assert RuntimeService(kernel).committed_state is None
    assert not any(
        event.kind is RuntimeEventKind.OBSERVATION_COMMITTED for event in kernel.event_history
    )
    world_commit = next(
        event for event in kernel.event_history if event.kind is RuntimeEventKind.WORLD_STATE_COMMITTED
    )
    assert world_commit.committed is None


def test_failed_later_observation_preserves_the_previous_atomic_snapshot_pair() -> None:
    provider = _SwitchableProvider()
    kernel = RuntimeKernel(
        SimpleNamespace(runtime={"seed": 7, "physics_hz": 60.0}),
        _Backend(),
        run_id="run-partial-later-commit",
    )
    kernel.observations.register(provider)
    kernel.prepare()
    before = kernel.committed_state
    assert before is not None

    kernel.start()
    kernel.pause()
    before = kernel.committed_state
    assert before is not None
    provider.fail = True
    with pytest.raises(Exception, match="required observation provider failed"):
        kernel.single_step()

    assert kernel.committed_state is before
    assert kernel.committed_tick is not None
    assert kernel.world_state.latest_snapshot().sim_tick == before[0].sim_tick + 1
    assert kernel.observations.latest_snapshot().sim_tick == before[1].sim_tick + 1
    kernel.close()


def test_reset_keeps_the_previous_pair_until_generation_two_is_fully_committed() -> None:
    provider = _ResetBlockingProvider()
    kernel = RuntimeKernel(
        SimpleNamespace(runtime={"seed": 7, "physics_hz": 60.0}),
        _Backend(),
        run_id="run-reset-atomic-state",
    )
    kernel.observations.register(provider)
    kernel.prepare()
    before = kernel.committed_state
    assert before is not None

    try:
        with ThreadPoolExecutor(max_workers=1) as worker:
            reset = worker.submit(kernel.reset)
            assert provider.entered.wait(1.0)
            assert kernel.snapshot.generation == 2
            assert kernel.committed_state is before
            provider.release.set()
            reset.result(1.0)
        after = kernel.committed_state
        assert after is not None and after is not before
        assert (after[0].generation, after[0].sim_tick, after[0].sim_time_s) == (2, 0, 0.0)
        assert (after[1].generation, after[1].sim_tick, after[1].sim_time_s) == (2, 0, 0.0)
    finally:
        provider.release.set()
        kernel.close()


def test_atomic_snapshot_pair_survives_history_one_under_concurrent_free_run_reads() -> None:
    kernel = RuntimeKernel(
        SimpleNamespace(
            runtime={
                "seed": 7,
                "physics_hz": 60.0,
                "sensor_hz": {"robot.joint_position": 30.0},
                "rate_policy": "exact",
            }
        ),
        _Backend(),
        run_id="run-atomic-state-stress",
        options=RuntimeOptions(observation_history_capacity=1, step_pacing_seconds=0.0),
    )
    kernel.observations.register(BackendObservationProvider(_DESCRIPTOR))
    service = RuntimeService(kernel)
    kernel.prepare()
    kernel.start()

    def read_many() -> tuple[int, int]:
        previous = (0, -1)
        for _ in range(1_000):
            snapshots = service.committed_state
            assert snapshots is not None
            world, observation = snapshots
            current = (world.generation, world.sim_tick)
            assert current >= previous
            assert (
                world.run_id,
                world.generation,
                world.sim_tick,
                world.sim_time_s,
                world.captured_monotonic_ns,
            ) == (
                observation.run_id,
                observation.generation,
                observation.sim_tick,
                observation.sim_time_s,
                observation.captured_monotonic_ns,
            )
            previous = current
        return previous

    try:
        with ThreadPoolExecutor(max_workers=4) as readers:
            results = tuple(readers.submit(read_many) for _ in range(4))
            kernel.wait_for_tick(200, 2.0)
            kernel.pause()
            assert all(result.result(5.0)[1] >= 0 for result in results)
    finally:
        kernel.close()
