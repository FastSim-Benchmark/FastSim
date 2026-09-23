from __future__ import annotations

import asyncio
import threading
from dataclasses import FrozenInstanceError, replace
from types import SimpleNamespace

import pytest
import unirobosim as api
from tests.unit.integrations.unirobosim._world_proxy import ForwardingWorld
from tests.unit.integrations.unirobosim.test_procedural_projection import _with_procedural_entities
from tests.unit.integrations.unirobosim.test_unirobosim_composition import _bundle, _EntryPoint, _Provider
from unirobosim.testing.fake_backend import FakeSession

from fastsim.api import SimulationPerformanceSnapshot, SimulationTimingCounter
from fastsim.api.application import _application_plan
from fastsim.application import camera_stream as camera_stream_module
from fastsim.application.camera_stream import _CameraRgbBroker
from fastsim.integrations.unirobosim import adapter as adapter_module
from fastsim.integrations.unirobosim import compose_unirobosim_runtime
from fastsim.integrations.unirobosim._performance import _provider_performance
from fastsim.integrations.unirobosim._simulation_query import _PerformanceRequest, _SimulationQueryRoot
from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter
from fastsim.integrations.unirobosim.projection import project_execution_plan
from fastsim.runtime import (
    RuntimeOptions,
    RuntimeSnapshot,
    RuntimeState,
    SimulationQueryError,
    SimulationQueryErrorCode,
    SimulationQueryService,
    TicketTimeoutError,
)
from fastsim.runtime._authority_reads import _AuthorityReadOutcome, _ExpectedAuthorityReadFailure
from fastsim.runtime._timing import _TimingCounters


def _snapshot(**changes):
    values = dict(
        run_id="timed",
        generation=1,
        sim_tick=0,
        sim_time_s=0.0,
        epoch="1:1:1:0",
        captured_monotonic_ns=10,
        counters=(SimulationTimingCounter("frame", 0, 0),),
        provider_supported=True,
        unavailable_reason=None,
        enabled=True,
    )
    return SimulationPerformanceSnapshot(**(values | changes))


def _by_name(snapshot):
    return {counter.name: (counter.count, counter.total_ns) for counter in snapshot.counters}


class _TimedWorld(ForwardingWorld):
    def __init__(self, inner):
        super().__init__(inner)
        self.performance_reads = []
        self.timing_start = self.tick.step_index
        self.epoch = 5
        self.enabled = False
        self.performance_controls = []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def performance_snapshot(self):
        self.performance_reads.append(threading.get_ident())
        if not self.enabled:
            return api.PerformanceSnapshot(self.world_id, self.generation, self.epoch, self.tick, 0, ())
        count = self.tick.step_index - self.timing_start
        return api.PerformanceSnapshot(
            self.world_id,
            self.generation,
            self.epoch,
            self.tick,
            100,
            (
                api.PerformanceCounter("frame", count, count * 100),
                api.PerformanceCounter("physics", count, count * 30),
                api.PerformanceCounter("render", 0, 0),
            ),
            enabled=True,
        )

    def set_performance_enabled(self, enabled):
        self.performance_controls.append(enabled)
        if enabled != self.enabled:
            self.enabled = enabled
            self.epoch += 1
            self.timing_start = self.tick.step_index

    def reset(self, environment_indices=None):
        result = self.inner.reset(environment_indices)
        self.timing_start = self.tick.step_index
        self.epoch += 1
        return result

    def create_checkpoint(self):
        return self.inner.create_checkpoint()

    def restore_checkpoint(self, checkpoint):
        result = self.inner.restore_checkpoint(checkpoint)
        self.epoch += 1
        self.timing_start = self.tick.step_index
        return result


class _TimedSession(FakeSession):
    def build(self, spec):
        self.timed_world = _TimedWorld(super().build(spec))
        return self.timed_world


class _TimedProvider(_Provider):
    def open(self):
        session = _TimedSession(self.descriptor)
        self.sessions.append(session)
        return session


@pytest.mark.parametrize(
    "changes",
    [
        {"run_id": ""},
        {"generation": True},
        {"sim_tick": -1},
        {"sim_time_s": float("nan")},
        {"epoch": ""},
        {"captured_monotonic_ns": -1},
        {"counters": []},
        {"counters": (SimulationTimingCounter("frame", 0, 0),) * 2},
        {"provider_supported": 1},
        {"unavailable_reason": "wrong"},
        {"provider_supported": False},
    ],
)
def test_portable_performance_values_are_strict_and_immutable(changes):
    with pytest.raises((TypeError, ValueError)):
        _snapshot(**changes)


@pytest.mark.parametrize("values", [("frame", True, 2), ("frame", -1, 1), ("frame", 0, 1), ("Bad", 1, 0)])
def test_timing_counters_reject_invalid_values(values):
    with pytest.raises(ValueError):
        SimulationTimingCounter(*values)


def test_optional_service_validates_timeout_output_and_unsupported():
    service = SimulationQueryService(camera_rgb=lambda *_: None, particle_fluid=lambda *_: None)
    with pytest.raises(SimulationQueryError) as error:
        service.performance(1)
    assert error.value.code is SimulationQueryErrorCode.UNSUPPORTED
    calls = []
    snapshot = _snapshot()
    service = SimulationQueryService(
        camera_rgb=lambda *_: None,
        particle_fluid=lambda *_: None,
        performance=lambda timeout: calls.append(timeout) or snapshot,
    )
    assert service.performance(0.25) is snapshot
    assert calls == [0.25]
    with pytest.raises((TypeError, ValueError)):
        service.performance(float("nan"))
    assert calls == [0.25]
    with pytest.raises(FrozenInstanceError):
        snapshot.epoch = "modified"
    invalid = SimulationQueryService(
        camera_rgb=lambda *_: None,
        particle_fluid=lambda *_: None,
        performance=lambda _: object(),
    )
    with pytest.raises(SimulationQueryError) as error:
        invalid.performance()
    assert error.value.code is SimulationQueryErrorCode.INTEGRITY


def test_provider_timings_use_authority_no_capture_and_exact_adapter_clock(plan_factory, monkeypatch):
    times = iter((1000, 1500, 2000, 2700))
    provider = _TimedProvider()
    bundle = _bundle(_with_procedural_entities(plan_factory()), provider, run_id="timed")
    try:
        bundle.runtime.prepare(2)
        bundle.runtime.start(2)
        bundle.runtime.pause(2)
        bundle.runtime.reset(2)
        bundle.simulation._set_performance_enabled(True, 2)
        monkeypatch.setattr(adapter_module, "perf_counter_ns", lambda: next(times))
        first = bundle.simulation.performance(2)
        bundle.runtime.single_step(2)
        second = bundle.simulation.performance(2)
        bundle.runtime.single_step(2)
        third = bundle.simulation.performance(2)
        assert _by_name(first)["frame"] == (0, 0)
        assert _by_name(second)["frame"] == (1, 500)
        assert _by_name(third)["frame"] == (2, 1200)
        assert _by_name(third)["native_frame"] == (2, 200)
        assert _by_name(third)["physics"] == (2, 60)
        assert _by_name(third)["render"] == (0, 0)
        assert third.provider_supported and third.unavailable_reason is None
        assert third.sim_tick == bundle.runtime.snapshot.tick == 2
        assert bundle.diagnostics["adapter"]["native_camera_reads"] == 0
        world = provider.sessions[0].timed_world
        assert set(world.performance_reads) == {bundle.runtime.authority_thread_id}
        assert bundle.runtime.authority_thread_id != threading.get_ident()
        with pytest.raises(FrozenInstanceError):
            third.counters[0].count = 100
        assert bundle.simulation.performance(2).counters == third.counters
        reset = bundle.runtime.reset(2)
        after = bundle.simulation.performance(2)
        assert after.generation == reset.generation == third.generation + 1
        assert after.epoch != third.epoch
        assert after.enabled is False and after.counters == ()
        assert _by_name(third)["frame"] == (2, 1200)
    finally:
        bundle.close(timeout=2)


def test_old_provider_retains_real_frame_but_explicitly_unavailable(plan_factory, monkeypatch):
    times = iter((100, 400))
    bundle = _bundle(plan_factory(), _Provider(), run_id="legacy-timing")
    try:
        bundle.runtime.prepare(2)
        bundle.runtime.start(2)
        bundle.runtime.pause(2)
        bundle.runtime.reset(2)
        bundle.simulation._set_performance_enabled(True, 2)
        monkeypatch.setattr(adapter_module, "perf_counter_ns", lambda: next(times))
        bundle.runtime.single_step(2)
        value = bundle.simulation.performance(2)
        assert _by_name(value) == {"frame": (1, 300)}
        assert value.provider_supported is False
        assert value.unavailable_reason == "provider World does not support explicit performance observation"
    finally:
        bundle.close(timeout=2)


def test_step_excludes_failed_samples(plan_factory, monkeypatch):
    adapter = _UniRoboSimAdapter(project_execution_plan(plan_factory()))
    adapter._performance_counters = _TimingCounters(("frame",))
    times = iter((10,))
    monkeypatch.setattr(adapter_module, "perf_counter_ns", lambda: next(times))

    def fail(_operation):
        raise RuntimeError("step failed")

    monkeypatch.setattr(adapter, "_require_prepared", fail)
    with pytest.raises(RuntimeError, match="step failed"):
        adapter.step()
    assert adapter._performance_counters.snapshot() == (SimulationTimingCounter("frame", 0, 0),)


def test_checkpoint_restore_changes_epoch_without_bridging_frame_history(plan_factory):
    bundle = _bundle(plan_factory(), _Provider(), run_id="restore-timing")
    try:
        bundle.runtime.prepare(2)
        bundle.runtime.start(2)
        bundle.runtime.pause(2)
        bundle.simulation._set_performance_enabled(True, 2)
        bundle.runtime.single_step(2)
        before = bundle.simulation.performance(2)
        assert _by_name(before)["frame"][0] > 0
        checkpoint = asyncio.run(bundle.checkpoint.create())
        asyncio.run(bundle.checkpoint.restore(checkpoint))
        after = bundle.simulation.performance(2)
        assert after.generation == before.generation
        assert after.sim_tick == before.sim_tick
        assert after.epoch != before.epoch
        assert _by_name(after)["frame"] == (0, 0)
        assert _by_name(before)["frame"][0] > 0
    finally:
        bundle.close(timeout=2)


def test_slow_optional_read_obeys_deadline_and_later_queries_recover(plan_factory, monkeypatch):
    provider = _TimedProvider()
    bundle = _bundle(plan_factory(), provider, run_id="timing-deadline")
    release = threading.Event()
    entered = threading.Event()
    try:
        bundle.runtime.prepare(2)
        bundle.simulation._set_performance_enabled(True, 2)
        world = provider.sessions[0].timed_world
        read = world.performance_snapshot

        def slow_read():
            entered.set()
            assert release.wait(2)
            return read()

        monkeypatch.setattr(world, "performance_snapshot", slow_read)
        with pytest.raises(SimulationQueryError) as error:
            bundle.simulation.performance(0.01)
        assert entered.is_set()
        assert error.value.code is SimulationQueryErrorCode.TIMEOUT
        release.set()
        assert bundle.simulation.performance(2).sim_tick == 0
        assert bundle.runtime.snapshot.state is RuntimeState.READY
    finally:
        release.set()
        bundle.close(timeout=2)


def test_optional_old_native_driver_is_explicitly_unsupported():
    def unsupported():
        raise api.UnsupportedCapabilityError("private driver message", operation="world.performance_snapshot")

    world = SimpleNamespace(performance_snapshot=unsupported)
    counters, epoch, reason = _provider_performance(world, api, expected_tick=api.Tick(0, 0.0), world_id="world")
    assert counters == ()
    assert epoch == "unsupported"
    assert reason == "provider native driver does not support world.performance@1"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: object.__setattr__(value, "world_id", "another"),
        lambda value: object.__setattr__(value, "generation", 3),
        lambda value: object.__setattr__(value, "epoch", -1),
        lambda value: object.__setattr__(value, "tick", api.Tick(1, 0.1)),
        lambda value: object.__setattr__(value, "counters", list(value.counters)),
        lambda value: object.__setattr__(value.counters[0], "total_ns", -1),
        lambda value: object.__setattr__(value, "counters", (api.PerformanceCounter("camera_fanout", 1, 1),)),
        lambda value: object.__setattr__(
            value, "counters", (api.PerformanceCounter("frame", 1, 1), api.PerformanceCounter("native_frame", 1, 1))
        ),
    ],
)
def test_provider_boundary_rejects_forged_or_stale_values(mutate):
    tick = api.Tick(0, 0.0)
    value = api.PerformanceSnapshot("world", 1, 0, tick, 0, (api.PerformanceCounter("frame", 0, 0),), enabled=True)
    mutate(value)
    world = SimpleNamespace(generation=1, tick=tick, performance_snapshot=lambda: value)
    with pytest.raises((TypeError, ValueError)):
        _provider_performance(world, api, expected_tick=tick, world_id="world")


def test_authority_request_and_delayed_result_fence_reset_timeout_and_closed(plan_factory):
    snapshot = RuntimeSnapshot("timed", RuntimeState.READY, 0, 0.0, 0.0, 1)
    current = [snapshot]
    root = _SimulationQueryRoot(run_id="timed", projection=project_execution_plan(plan_factory()))
    adapter = _UniRoboSimAdapter(project_execution_plan(plan_factory()))
    with pytest.raises(_ExpectedAuthorityReadFailure) as stale:
        _PerformanceRequest(generation=1).execute(adapter, replace(snapshot, generation=2))
    assert stale.value.failure.kind.value == "stale_generation"

    class Ticket:
        timeout = False

        def result(self, timeout):
            assert timeout == 0.25
            if self.timeout:
                raise TicketTimeoutError("deadline")
            current[0] = replace(snapshot, generation=2)
            return _AuthorityReadOutcome.success(snapshot, _snapshot())

    ticket = Ticket()
    root._bind_authority_reads(lambda request: ticket, lambda: current[0])
    with pytest.raises(SimulationQueryError) as error:
        root.service.performance(0.25)
    assert error.value.code is SimulationQueryErrorCode.STALE_GENERATION
    ticket.timeout = True
    with pytest.raises(SimulationQueryError) as error:
        root.service.performance(0.25)
    assert error.value.code is SimulationQueryErrorCode.TIMEOUT
    root._close()
    with pytest.raises(SimulationQueryError) as error:
        root.service.performance(0.25)
    assert error.value.code is SimulationQueryErrorCode.CLOSED


def test_direct_app_performance_never_prepares_or_captures_and_merges_shared_counters(plan_factory):
    bundles = []
    provider = _TimedProvider()

    def factory(plan, *, run_id, **kwargs):
        bundle = compose_unirobosim_runtime(
            plan,
            run_id=run_id,
            runtime_options=RuntimeOptions(step_pacing_seconds=1.0),
            provider_entry_point_source=lambda: (_EntryPoint(provider),),
            **kwargs,
        )
        bundles.append(bundle)
        return bundle

    async def scenario():
        app = _application_plan(_with_procedural_entities(plan_factory()), runtime_bundle_factory=factory)
        with pytest.raises(SimulationQueryError) as error:
            await app.performance(2)
        assert error.value.code is SimulationQueryErrorCode.UNAVAILABLE
        assert not bundles
        await app.open(2)
        try:
            with pytest.raises(SimulationQueryError) as error:
                await app.performance(2)
            assert error.value.code is SimulationQueryErrorCode.UNAVAILABLE
            assert (await app.snapshot()).runtime.generation == 0
            await app.prepare(2)
            assert (await app.performance(2)).enabled is False
            assert provider.sessions[0].timed_world.performance_reads == []
            await app.observe_performance("test", timeout=2)
            before = await app.performance(2)
            assert _by_name(before)["camera_capture_query"] == (0, 0)
            subscription = await app.subscribe_camera_rgb("sensors.scene_camera", timeout=2)
            await subscription.receive(2)
            after = await app.performance(2)
            assert _by_name(after)["camera_capture_query"][0] == 1
            assert _by_name(after)["camera_fanout"][0] == 1
            assert after.sim_tick == before.sim_tick == 0
            assert bundles[0].diagnostics["adapter"]["native_camera_reads"] == 1
            assert (await app.performance(2)).counters == after.counters
            await subscription.close()
        finally:
            await app.close(2)
        with pytest.raises(SimulationQueryError) as error:
            await app.performance(2)
        assert error.value.code is SimulationQueryErrorCode.CLOSED

    asyncio.run(scenario())


def test_shared_capture_timing_exact_clock_and_generation_epoch_reset(plan_factory):
    bundle = _bundle(_with_procedural_entities(plan_factory()), _Provider(), run_id="broker-timing")
    times = iter((10, 110, 200, 240, 300, 330))
    broker = _CameraRgbBroker(
        run_id="broker-timing",
        runtime=bundle.runtime,
        service_port=lambda: bundle.simulation,
        timing_clock=lambda: next(times),
    )
    try:
        bundle.runtime.prepare(2)
        broker.set_performance_enabled(True, 1)
        for token in ("one", "two"):
            broker.subscribe(
                token=token, entity_id="sensors.scene_camera", max_rate_hz=30.0, timeout=2, publish=lambda _: None
            )
        result = broker.performance_counters(1, "epoch-1")
        assert result == (
            SimulationTimingCounter("camera_capture_query", 1, 100),
            SimulationTimingCounter("camera_fanout", 2, 70),
        )
        assert broker.performance_counters(1, "epoch-1") == result
        assert broker.metrics.query_calls == 1
        assert all(item.count == 0 for item in broker.performance_counters(1, "restore-epoch"))
        reset = bundle.runtime.reset(2)
        broker.fence_generation(reset.generation)
        assert broker.performance_counters(reset.generation, "reset-epoch") == ()
        assert result[0].count == 1
    finally:
        broker.close()
        bundle.close(timeout=2)


def test_no_observer_has_zero_clock_collector_or_provider_work_even_with_camera(plan_factory, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("unused performance instrumentation executed")

    monkeypatch.setattr(adapter_module, "perf_counter_ns", forbidden)
    monkeypatch.setattr(adapter_module, "monotonic_ns", forbidden)
    monkeypatch.setattr(adapter_module, "_TimingCounters", forbidden)
    monkeypatch.setattr(camera_stream_module, "_TimingCounters", forbidden)
    provider = _TimedProvider()
    bundle = _bundle(_with_procedural_entities(plan_factory()), provider, run_id="unused-performance")
    broker = _CameraRgbBroker(
        run_id="unused-performance",
        runtime=bundle.runtime,
        service_port=lambda: bundle.simulation,
        timing_clock=forbidden,
    )
    try:
        bundle.runtime.prepare(2)
        bundle.runtime.start(2)
        bundle.runtime.pause(2)
        bundle.runtime.single_step(2)
        frames = []
        broker.subscribe(
            token="camera", entity_id="sensors.scene_camera", max_rate_hz=30.0, timeout=2, publish=frames.append
        )
        snapshot = bundle.simulation.performance(2)
        assert snapshot.enabled is False and snapshot.counters == () and snapshot.captured_monotonic_ns == 0
        assert frames and broker._timing is None
        assert provider.sessions[0].timed_world.performance_reads == []
        assert provider.sessions[0].timed_world.performance_controls == []
    finally:
        broker.close()
        bundle.close(timeout=2)


def test_live_application_lease_expiry_and_reset_disable_without_performance_polling(plan_factory):
    provider = _TimedProvider()
    bundles = []

    def factory(plan, *, run_id, **kwargs):
        bundle = compose_unirobosim_runtime(
            plan,
            run_id=run_id,
            runtime_options=RuntimeOptions(step_pacing_seconds=0.01),
            provider_entry_point_source=lambda: (_EntryPoint(provider),),
            **kwargs,
        )
        bundles.append(bundle)
        return bundle

    async def scenario():
        app = _application_plan(_with_procedural_entities(plan_factory()), runtime_bundle_factory=factory)
        with pytest.raises(SimulationQueryError):
            await app.observe_performance("test", timeout=2)
        assert bundles == []
        await app.open(2)
        with pytest.raises(SimulationQueryError):
            await app.observe_performance("test", timeout=2)
        assert app._root_required()._performance_observation is None
        await app.prepare(2)
        await app.start(2)
        world = provider.sessions[0].timed_world
        root = app._root_required()
        try:
            await app.observe_performance("test", lease_seconds=0.05, timeout=2)
            await app.observe_performance("test", lease_seconds=0.05, timeout=2)
            assert world.performance_controls == [True]
            await asyncio.sleep(0.1)
            assert world.performance_controls == [True, False]
            assert (await app.snapshot()).runtime.state is RuntimeState.RUNNING
            reads = len(world.performance_reads)
            inactive = await app.performance(2)
            assert not inactive.enabled and inactive.counters == () and inactive.captured_monotonic_ns == 0
            assert len(world.performance_reads) == reads
            assert app._root_required()._performance_observation._timer is None
            await app.observe_performance("test", timeout=2)
            enabled = await app.performance(2)
            assert enabled.enabled and enabled.epoch != inactive.epoch
            await app.pause(2)
            checkpoint = await bundles[0].checkpoint.create()
            controls = tuple(world.performance_controls)
            await bundles[0].checkpoint.restore(checkpoint)
            restored = await app.performance(2)
            assert restored.enabled and restored.epoch != enabled.epoch
            assert _by_name(restored)["frame"] == (0, 0)
            assert _by_name(restored)["native_frame"] == (0, 0)
            assert tuple(world.performance_controls) == controls
            assert "test" in root._performance_observation._observers
            await app.resume(2)
            await app.reset(2)
            after_reset = await app.performance(2)
            assert not after_reset.enabled and after_reset.epoch != enabled.epoch
            assert app._root_required()._performance_observation._timer is None
            await app.observe_performance("test", timeout=2)
            assert (await app.performance(2)).enabled
            await app.stop_performance_observation("test", timeout=2)
            assert not (await app.performance(2)).enabled
        finally:
            await app.close(2)
        assert not world.enabled
        assert root._performance_observation._timer is None

    asyncio.run(scenario())
