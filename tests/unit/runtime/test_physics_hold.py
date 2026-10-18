"""Physics hold boundaries: real Runtime worker, owned tokens, responsive mailbox."""

import time

import pytest

from fastsim.runtime import (
    BackendTick,
    InvalidRuntimeStateError,
    RuntimeGenerationChangedError,
    RuntimeKernel,
    RuntimeOptions,
    RuntimeState,
)


class Backend:
    def prepare(self, plan, seed):
        self.tick = 0
        return BackendTick(0, 0.0)

    def step(self):
        self.tick += 1
        return BackendTick(self.tick, self.tick / 100.0)

    def reset(self, seed):
        self.tick = 0
        return BackendTick(0, 0.0)

    def read_observation(self, entity_id, provider_key):
        return None

    def close(self):
        pass


def runtime():
    k = RuntimeKernel(
        {"runtime": {"seed": 1, "physics_hz": 100.0}}, Backend(), options=RuntimeOptions(step_pacing_seconds=0.001)
    )
    k.prepare(2)
    k.start(2)
    return k


def stable(k, token, generation):
    a = k.request_hold_snapshot(token, generation).result(2)
    time.sleep(0.03)
    b = k.request_hold_snapshot(token, generation).result(2)
    assert (a.tick, a.sim_time_seconds) == (b.tick, b.sim_time_seconds)
    return b


def test_hold_executes_bounded_ticks_then_refreezes_without_idle_gap():
    k = runtime()
    try:
        a = k.request_physics_hold("a").result(2)
        stable(k, "a", a.generation)
        k.request_hold_execution("a", a.generation, lambda: k.snapshot.tick >= a.tick + 3).result(2)
        time.sleep(0.04)
        b = stable(k, "a", a.generation)
        assert b.tick == a.tick + 3
        k.request_hold_execution("a", a.generation, lambda: k.snapshot.tick >= b.tick + 4).result(2)
        time.sleep(0.04)
        assert stable(k, "a", a.generation).tick == b.tick + 4
    finally:
        k.close(2)


def test_other_holder_and_manual_pause_cannot_be_overridden():
    k = runtime()
    try:
        a = k.request_physics_hold("a").result(2)
        k.request_physics_hold("b").result(2)
        k.request_hold_execution("a", a.generation, lambda: False).result(2)
        b = stable(k, "b", a.generation)
        assert b.tick == a.tick
        k.pause(2)
        k.request_hold_abort("b", a.generation).result(2)
        assert k.state is RuntimeState.PAUSED
        time.sleep(0.02)
        assert k.snapshot.tick == a.tick
        with pytest.raises(InvalidRuntimeStateError):
            k.single_step(2)
    finally:
        k.close(2)


def test_reset_discards_old_holds_and_old_abort_cannot_pause_new_generation():
    k = runtime()
    try:
        a = k.request_physics_hold("a").result(2)
        k.reset(2)
        with pytest.raises(RuntimeGenerationChangedError):
            k.request_hold_snapshot("a", a.generation).result(2)
        k.request_hold_abort("a", a.generation).result(2)
        assert k.state is RuntimeState.RUNNING
        time.sleep(0.02)
        assert k.snapshot.generation != a.generation and k.snapshot.tick > 0
    finally:
        k.close(2)


def test_abort_leaves_pause_and_stopping_is_responsive():
    k = runtime()
    a = k.request_physics_hold("a").result(2)
    k.request_hold_abort("a", a.generation).result(2)
    assert k.state is RuntimeState.PAUSED
    k.resume(2)
    time.sleep(0.01)
    assert k.snapshot.tick > a.tick
    k.request_physics_hold("b").result(2)
    k.stop(2)
    k.close(2)
    assert k.state is RuntimeState.CLOSED


def test_hold_arms_until_complete_sensor_boundary_and_services_mailbox():
    k = runtime()
    try:
        initial = k.snapshot.tick
        a = k.request_physics_hold("ready", lambda: k.snapshot.tick >= initial + 3).result(2)
        time.sleep(0.03)
        boundary = stable(k, "ready", a.generation)
        assert boundary.tick == initial + 3

        # Admission/mutations must not need a physics tick to finish while held.
        class Admission:
            operation = "test.admit"

            def execute(self, backend, snapshot):
                return "admitted"

        ticket = k.submit_authority(Admission())
        assert ticket.result(2) == "admitted"
        assert stable(k, "ready", a.generation).tick == boundary.tick
    finally:
        k.close(2)


def test_stale_acquisition_cannot_create_an_unowned_hold_in_new_generation():
    k = runtime()
    try:
        old = k.snapshot.generation
        k.reset(2)
        with pytest.raises(RuntimeGenerationChangedError, match="before physics hold acquisition"):
            k.request_physics_hold("stale", generation=old).result(2)
        assert not k._physics_holds and k.state is RuntimeState.RUNNING
    finally:
        k.close(2)


def test_initial_hold_preserves_tick_zero_across_start():
    k = RuntimeKernel({"runtime": {"seed": 1, "physics_hz": 100.0}}, Backend(),
                      options=RuntimeOptions(step_pacing_seconds=0.001))
    try:
        k.prepare(2)
        initial = k.request_physics_hold("initial").result(2)
        assert initial.tick == 0
        k.start(2)
        assert stable(k, "initial", initial.generation).tick == 0
        k.request_hold_execution("initial", initial.generation, lambda: k.snapshot.tick >= 2).result(2)
        time.sleep(0.03)
        assert stable(k, "initial", initial.generation).tick == 2
    finally:
        k.close(2)
