from __future__ import annotations

import asyncio
import os
import threading
from dataclasses import FrozenInstanceError

import pytest
from tests.unit.integrations.unirobosim.test_procedural_projection import _with_procedural_entities
from tests.unit.integrations.unirobosim.test_unirobosim_composition import _EntryPoint, _Provider

from fastsim.api import CameraRgbFrame, SimulationQueryError, SimulationQueryErrorCode
from fastsim.api.application import _application_plan
from fastsim.application.camera_stream import _CameraRgbBroker, _CameraRgbStreamEnd
from fastsim.integrations.unirobosim import compose_unirobosim_runtime
from fastsim.runtime import RuntimeOptions


class _Clock:
    def __init__(self, value: float = 100.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


def _runtime_bundle(plan, provider: _Provider, *, run_id: str, pacing: float = 1.0):
    return compose_unirobosim_runtime(
        plan,
        run_id=run_id,
        runtime_options=RuntimeOptions(step_pacing_seconds=pacing),
        provider_entry_point_source=lambda: (_EntryPoint(provider),),
    )


def test_broker_uses_one_shared_payload_and_wall_clock_rate_ceiling_at_fast_rtf(plan_factory) -> None:
    provider = _Provider()
    bundle = _runtime_bundle(
        _with_procedural_entities(plan_factory()),
        provider,
        run_id="camera-wall-rate",
    )
    clock = _Clock()
    broker = _CameraRgbBroker(
        run_id="camera-wall-rate",
        runtime=bundle.runtime,
        service_port=lambda: bundle.simulation,
        clock=clock,
    )
    fast: list[CameraRgbFrame | _CameraRgbStreamEnd] = []
    slow: list[CameraRgbFrame | _CameraRgbStreamEnd] = []
    try:
        bundle.runtime.prepare(timeout=2)
        bundle.runtime.start(timeout=2)
        bundle.runtime.pause(timeout=2)
        first = broker.subscribe(
            token="fast",
            entity_id="sensors.scene_camera",
            max_rate_hz=30.0,
            timeout=2,
            publish=fast.append,
        )
        second = broker.subscribe(
            token="slow",
            entity_id="sensors.scene_camera",
            max_rate_hz=10.0,
            timeout=2,
            publish=slow.append,
        )
        assert first.generation == second.generation == bundle.runtime.snapshot.generation
        assert fast[0] is slow[0]
        assert isinstance(fast[0], CameraRgbFrame)
        assert fast[0].data is slow[0].data
        with pytest.raises(FrozenInstanceError):
            fast[0].sim_tick = 9  # type: ignore[misc]
        assert bundle.diagnostics["adapter"]["native_camera_reads"] == 1

        # Advance half a simulated second without advancing wall time.  A
        # fast-RTF Run must not turn negotiated 30 Hz into 120 native reads.
        for _ in range(120):
            bundle.runtime.single_step(timeout=2)
            broker.publish_latest_committed()
        assert len(fast) == len(slow) == 1
        assert bundle.diagnostics["adapter"]["native_camera_reads"] == 1

        clock.value += 1.0 / 30.0
        bundle.runtime.single_step(timeout=2)
        broker.publish_latest_committed()
        assert (len(fast), len(slow)) == (2, 1)

        clock.value += 1.0 / 30.0
        bundle.runtime.single_step(timeout=2)
        broker.publish_latest_committed()
        assert (len(fast), len(slow)) == (3, 1)

        clock.value += 1.0 / 30.0
        bundle.runtime.single_step(timeout=2)
        broker.publish_latest_committed()
        assert (len(fast), len(slow)) == (4, 2)
        assert fast[-1] is slow[-1]
        assert fast[-1].data is slow[-1].data
        assert [item.sim_tick for item in fast if isinstance(item, CameraRgbFrame)] == sorted(
            {item.sim_tick for item in fast if isinstance(item, CameraRgbFrame)}
        )
        assert bundle.diagnostics["adapter"]["native_camera_reads"] == 4

        reset = bundle.runtime.reset(timeout=2)
        broker.fence_generation(reset.generation)
        assert isinstance(fast[-1], _CameraRgbStreamEnd)
        assert isinstance(slow[-1], _CameraRgbStreamEnd)
        assert fast[-1].code is slow[-1].code is SimulationQueryErrorCode.STALE_GENERATION
        metrics = broker.metrics
        assert metrics.active_subscriptions == metrics.active_entities == 0
        assert metrics.query_calls == metrics.frames_captured == 4
        assert metrics.source_tasks == 0
    finally:
        broker.close()
        bundle.close(timeout=2)


def test_public_subscription_latest_slot_generation_and_close_fences(plan_factory) -> None:
    provider = _Provider()
    bundles = []

    def factory(
        plan,
        *,
        run_id,
        application_planning_reads=False,
        recording_capture=None,
    ):
        assert application_planning_reads is False
        assert recording_capture is None
        bundle = _runtime_bundle(plan, provider, run_id=run_id)
        bundles.append(bundle)
        return bundle

    async def scenario() -> None:
        app = _application_plan(
            _with_procedural_entities(plan_factory()),
            runtime_bundle_factory=factory,
        )
        await app.open(timeout=2)
        assert (await app.snapshot()).runtime.generation == 0
        assert bundles[0].diagnostics["adapter"]["native_camera_reads"] == 0
        with pytest.raises(ValueError, match="exactly one"):
            await app.subscribe_camera_rgb("sensors.scene_camera", capacity=2)
        with pytest.raises(ValueError, match="finite and positive"):
            await app.subscribe_camera_rgb("sensors.scene_camera", max_rate_hz=0)
        with pytest.raises(SimulationQueryError) as missing:
            await app.subscribe_camera_rgb("sensors.absent", timeout=2)
        assert missing.value.code is SimulationQueryErrorCode.NOT_FOUND
        assert (await app.snapshot()).runtime.generation == 1
        assert bundles[0].diagnostics["adapter"]["native_camera_reads"] == 0

        first = await app.subscribe_camera_rgb("sensors.scene_camera", max_rate_hz=1000, timeout=2)
        second = await app.subscribe_camera_rgb("sensors.scene_camera", max_rate_hz=1000, timeout=2)
        initial_first, initial_second = await asyncio.gather(first.receive(2), second.receive(2))
        assert initial_first is initial_second
        assert initial_first.data is initial_second.data
        assert (
            initial_first.run_id,
            initial_first.generation,
            initial_first.entity_id,
            initial_first.width_px,
            initial_first.height_px,
        ) == (app.run_id, 1, "sensors.scene_camera", 1280, 720)
        assert bundles[0].diagnostics["adapter"]["native_camera_reads"] == 1

        async def pump_committed_camera() -> None:
            app._root_required()._camera_rgb_broker.publish_latest_committed()

        await app.start(timeout=2)
        await app.pause(timeout=2)
        await asyncio.sleep(0.01)
        await app._invoke(pump_committed_camera())
        await asyncio.sleep(0.01)
        await app.single_step(timeout=2)
        await app._invoke(pump_committed_camera())
        await asyncio.sleep(0.01)
        await app.single_step(timeout=2)
        await app._invoke(pump_committed_camera())
        await asyncio.sleep(0.01)
        latest = await first.receive(2)
        snapshot = await app.snapshot()
        assert latest.sim_tick == snapshot.runtime.tick
        assert latest.sim_tick > initial_first.sim_tick
        assert first.dropped_frames >= 1

        reset = await app.reset(timeout=2)
        assert reset.runtime.generation == 2
        for subscription in (first, second):
            with pytest.raises(SimulationQueryError) as stale:
                await subscription.receive(2)
            assert stale.value.code is SimulationQueryErrorCode.STALE_GENERATION
            assert stale.value.generation == 1
            await subscription.close()

        current = await app.subscribe_camera_rgb("sensors.scene_camera", timeout=2)
        assert (await current.receive(2)).generation == 2
        await app.close(timeout=2)
        with pytest.raises(SimulationQueryError) as closed:
            await current.receive(2)
        assert closed.value.code is SimulationQueryErrorCode.CLOSED
        await current.close()
        with pytest.raises(SimulationQueryError) as application_closed:
            await app.subscribe_camera_rgb("sensors.scene_camera")
        assert application_closed.value.code is SimulationQueryErrorCode.CLOSED

    asyncio.run(scenario())


def test_one_hundred_subscription_cycles_leave_no_demand_task_thread_or_fd(plan_factory) -> None:
    provider = _Provider()
    bundles = []

    def factory(
        plan,
        *,
        run_id,
        application_planning_reads=False,
        recording_capture=None,
    ):
        assert application_planning_reads is False
        assert recording_capture is None
        bundle = _runtime_bundle(plan, provider, run_id=run_id)
        bundles.append(bundle)
        return bundle

    async def scenario() -> None:
        app = _application_plan(
            _with_procedural_entities(plan_factory()),
            runtime_bundle_factory=factory,
        )
        try:
            await app.prepare(timeout=2)
            disabled = await app._invoke(app._root_required().camera_rgb_broker_metrics_async())
            assert disabled.active_subscriptions == disabled.active_entities == 0
            assert disabled.query_calls == disabled.frames_captured == disabled.source_tasks == 0
            assert bundles[0].diagnostics["adapter"]["native_camera_reads"] == 0
            warmup = await app.subscribe_camera_rgb("sensors.scene_camera", timeout=2)
            await warmup.close()
            await asyncio.sleep(0.05)
            owned_prefixes = ("fastsim-application-", "fastsim-authority-", "fastsim-open-cleanup-", "fastsim-camera")
            baseline_threads = {
                (thread.ident, thread.name)
                for thread in threading.enumerate()
                if thread.is_alive() and thread.name.startswith(owned_prefixes)
            }
            baseline_fds = len(os.listdir("/proc/self/fd"))
            for _ in range(100):
                subscription = await app.subscribe_camera_rgb("sensors.scene_camera", timeout=2)
                await subscription.close()
            await asyncio.sleep(0)
            metrics = await app._invoke(app._root_required().camera_rgb_broker_metrics_async())
            assert metrics.active_subscriptions == metrics.active_entities == metrics.source_tasks == 0
            live_threads = {
                (thread.ident, thread.name)
                for thread in threading.enumerate()
                if thread.is_alive() and thread.name.startswith(owned_prefixes)
            }
            assert live_threads == baseline_threads, live_threads - baseline_threads
            assert len(os.listdir("/proc/self/fd")) <= baseline_fds
            # The native adapter's per-tick cache proves repeated same-tick
            # admission never repeats the native sensor read.
            assert bundles[0].diagnostics["adapter"]["native_camera_reads"] == 1
        finally:
            await app.close(timeout=2)

    asyncio.run(scenario())
