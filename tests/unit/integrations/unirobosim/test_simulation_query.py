from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest
from tests.unit.integrations.unirobosim.test_procedural_projection import (
    _with_camera_observation_demand,
    _with_procedural_entities,
)
from tests.unit.integrations.unirobosim.test_unirobosim_composition import (
    _bundle,
    _EntryPoint,
    _Provider,
)

from fastsim.integrations.unirobosim import compose_unirobosim_runtime
from fastsim.plan import content_digest, freeze, thaw
from fastsim.runtime import (
    CameraRgbFrame,
    ObservationChannelGenerationBarrier,
    ParticleFluidSnapshot,
    RecordingCaptureContext,
    RecordingSource,
    RuntimeOptions,
    SimulationQueryError,
    SimulationQueryErrorCode,
    SimulationQueryService,
)


def test_simulation_query_is_on_demand_and_returns_detached_camera_and_fluid(plan_factory) -> None:
    provider = _Provider()
    bundle = _bundle(_with_procedural_entities(plan_factory()), provider, run_id="simulation-query")
    assert type(bundle.simulation) is SimulationQueryService
    try:
        prepared = bundle.runtime.prepare(timeout=2)
        diagnostics = bundle.diagnostics["adapter"]
        assert diagnostics["native_camera_reads"] == 0
        assert diagnostics["native_fluid_reads"] == 0

        camera = bundle.simulation.camera_rgb("sensors.scene_camera", timeout=2)
        fluid = bundle.simulation.particle_fluid("fluids.water", timeout=2)

        assert type(camera) is CameraRgbFrame
        assert camera.run_id == prepared.run_id
        assert camera.generation == prepared.generation
        assert camera.sim_tick == prepared.tick
        assert (camera.width_px, camera.height_px) == (1280, 720)
        assert len(camera.data) == 1280 * 720 * 3
        assert type(fluid) is ParticleFluidSnapshot
        assert fluid.run_id == prepared.run_id
        assert fluid.generation == prepared.generation
        assert fluid.sim_tick == prepared.tick
        assert fluid.particle_count == 12
        assert fluid.positions_m.shape == (12, 3)
        assert fluid.velocities_m_s.shape == (12, 3)
        assert fluid.positions_m.dtype == np.dtype("float64")
        assert fluid.positions_m.flags.writeable is False
        assert fluid.velocities_m_s.flags.writeable is False
        current = bundle.runtime.snapshot
        assert (current.generation, current.tick, current.sim_time_seconds, current.state) == (
            prepared.generation,
            prepared.tick,
            prepared.sim_time_seconds,
            prepared.state,
        )

        diagnostics = bundle.diagnostics["adapter"]
        assert diagnostics["native_camera_reads"] == 1
        assert diagnostics["native_fluid_reads"] == 1
    finally:
        bundle.close(timeout=2)


def test_simulation_query_reset_rebinds_generation_without_mutating_prior_snapshot(plan_factory) -> None:
    provider = _Provider()
    bundle = _bundle(_with_procedural_entities(plan_factory()), provider, run_id="simulation-query-reset")
    try:
        bundle.runtime.prepare(timeout=2)
        before = bundle.simulation.particle_fluid("fluids.water", timeout=2)
        retained = before.positions_m.copy()

        reset = bundle.runtime.reset(timeout=2)
        after = bundle.simulation.particle_fluid("fluids.water", timeout=2)

        assert after.generation == reset.generation == before.generation + 1
        assert after.sim_tick == reset.tick == 0
        assert before.generation != after.generation
        np.testing.assert_array_equal(before.positions_m, retained)
    finally:
        bundle.close(timeout=2)


def test_simulation_query_reports_not_found_and_closed_without_native_reads(plan_factory) -> None:
    provider = _Provider()
    bundle = _bundle(_with_procedural_entities(plan_factory()), provider, run_id="simulation-query-close")
    bundle.runtime.prepare(timeout=2)

    with pytest.raises(SimulationQueryError) as missing:
        bundle.simulation.camera_rgb("sensors.unknown", timeout=2)
    assert missing.value.code is SimulationQueryErrorCode.NOT_FOUND
    assert bundle.diagnostics["adapter"]["native_camera_reads"] == 0

    bundle.close(timeout=2)
    with pytest.raises(SimulationQueryError) as closed:
        bundle.simulation.particle_fluid("fluids.water", timeout=2)
    assert closed.value.code is SimulationQueryErrorCode.CLOSED


def test_demanded_camera_observations_share_one_native_rgb_read_and_exact_calibration(plan_factory) -> None:
    keys = (
        "sensors.scene_camera.camera.extrinsics.quaternion_xyzw",
        "sensors.scene_camera.camera.extrinsics.translation",
        "sensors.scene_camera.camera.intrinsics",
        "sensors.scene_camera.camera.rgb",
    )
    plan = _with_camera_observation_demand(
        plan_factory(),
        keys,
        sensor_hz={"sensors.scene_camera.camera.rgb": 120.0},
    )
    bundle = _bundle(plan, _Provider(), run_id="camera-observations")
    try:
        bundle.runtime.prepare(timeout=2)
        snapshot = bundle.runtime.observations.latest_snapshot()

        assert snapshot.values["sensors.scene_camera.camera.rgb"].value.shape == (720, 1280, 3)
        np.testing.assert_allclose(
            snapshot.values["sensors.scene_camera.camera.intrinsics"].value,
            np.asarray(
                (
                    (1108.5125168440816, 0.0, 640.0),
                    (0.0, 1108.5125168440816, 360.0),
                    (0.0, 0.0, 1.0),
                )
            ),
            rtol=0.0,
            atol=1.0e-12,
        )
        np.testing.assert_allclose(
            snapshot.values["sensors.scene_camera.camera.extrinsics.translation"].value,
            np.asarray((2.4, -3.6, 1.8)),
        )
        np.testing.assert_allclose(
            snapshot.values["sensors.scene_camera.camera.extrinsics.quaternion_xyzw"].value,
            np.asarray((1.0, 0.0, 0.0, 0.0)),
        )
        digests = {snapshot.values[key].provenance["calibration_digest"] for key in keys}
        assert len(digests) == 1
        assert bundle.diagnostics["adapter"]["native_camera_reads"] == 1

        frame = bundle.simulation.camera_rgb("sensors.scene_camera", timeout=2)
        assert len(frame.data) == 720 * 1280 * 3
        assert bundle.diagnostics["adapter"]["native_camera_reads"] == 1
    finally:
        bundle.close(timeout=2)


@pytest.mark.parametrize(
    "keys",
    [
        ("sensors.scene_camera.camera.rgb",),
        ("robot.joint_position", "sensors.scene_camera.camera.rgb"),
    ],
)
def test_camera_only_and_numeric_camera_channel_capture_have_no_global_sequence_holes(
    plan_factory,
    keys: tuple[str, ...],
) -> None:
    run_id = "capture-" + str(len(keys))
    plan = _with_camera_observation_demand(plan_factory(), keys, role="data_consumer")
    capture = RecordingCaptureContext(run_id, (RecordingSource.OBSERVATION,))
    provider = _Provider()
    bundle = compose_unirobosim_runtime(
        plan,
        run_id=run_id,
        runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
        provider_entry_point_source=lambda: (_EntryPoint(provider),),
        recording_capture=capture,
    )
    try:
        bundle.runtime.prepare(timeout=2)
        subscription = bundle.runtime.observations.subscribe_channels(
            capacity=8,
            replay_history=True,
        )
        items = [subscription.get(1) for _ in keys]

        assert [item.sample.key.value for item in items] == list(keys)
        assert [item.channel_sequence for item in items] == list(range(1, len(keys) + 1))
        assert [item.record_sequence for item in items] == list(range(1, len(keys) + 1))
        assert bundle.runtime.observations.latest_snapshot().record_sequence is None
        assert capture.last_sequence == len(keys)
        subscription.close()
    finally:
        bundle.close(timeout=2)


def test_camera_channel_capture_reset_barrier_and_tick_zero_replay_are_gap_free(plan_factory) -> None:
    keys = (
        "sensors.scene_camera.camera.extrinsics.quaternion_xyzw",
        "sensors.scene_camera.camera.extrinsics.translation",
        "sensors.scene_camera.camera.intrinsics",
        "sensors.scene_camera.camera.rgb",
    )
    run_id = "capture-reset"
    plan = _with_camera_observation_demand(plan_factory(), keys, role="data_consumer")
    capture = RecordingCaptureContext(run_id, (RecordingSource.OBSERVATION,))
    provider = _Provider()
    bundle = compose_unirobosim_runtime(
        plan,
        run_id=run_id,
        runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
        provider_entry_point_source=lambda: (_EntryPoint(provider),),
        recording_capture=capture,
    )
    try:
        bundle.runtime.prepare(timeout=2)
        subscription = bundle.runtime.observations.subscribe_channels(
            capacity=16,
            replay_history=True,
        )
        initial = [subscription.get(1) for _ in keys]
        bundle.runtime.reset(timeout=2)
        barrier = subscription.get(1)
        reset = [subscription.get(1) for _ in keys]

        assert isinstance(barrier, ObservationChannelGenerationBarrier)
        assert (barrier.previous_generation, barrier.generation) == (1, 2)
        all_items = [*initial, barrier, *reset]
        assert [item.channel_sequence for item in all_items] == list(range(1, 10))
        assert [item.record_sequence for item in all_items] == list(range(1, 10))
        assert capture.last_sequence == 9
        assert bundle.runtime._last_observation_recording_sequence == 9
        subscription.close()
    finally:
        bundle.close(timeout=2)


def test_channel_capture_rejects_multiple_observation_data_consumers_before_native_start(plan_factory) -> None:
    key = "sensors.scene_camera.camera.rgb"
    plan = _with_camera_observation_demand(plan_factory(), (key,), role="data_consumer")
    plugins = thaw(plan.plugins)
    plugins["second"] = plugins["observer"]
    candidate = replace(plan, plugins=freeze(plugins), digest="")
    candidate = replace(candidate, digest=content_digest(candidate.to_dict(include_digest=False, portable=True)))
    capture = RecordingCaptureContext("ambiguous", (RecordingSource.OBSERVATION,))

    with pytest.raises(ValueError, match="requires exactly one observations data_consumer"):
        compose_unirobosim_runtime(
            candidate,
            run_id="ambiguous",
            provider_entry_point_source=lambda: (_EntryPoint(_Provider()),),
            recording_capture=capture,
        )
    assert capture.last_sequence == 0


def test_no_demand_recording_keeps_legacy_snapshot_capture_lane(plan_factory) -> None:
    plan = plan_factory(
        plugins={
            "legacy": {
                "access": {"observe": ("robot.joint_position",), "services": ("observations",)},
                "requirements": {"services": ("observations",)},
                "role": "data_consumer",
            }
        }
    )
    capture = RecordingCaptureContext("legacy-snapshot", (RecordingSource.OBSERVATION,))
    bundle = compose_unirobosim_runtime(
        plan,
        run_id="legacy-snapshot",
        runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
        provider_entry_point_source=lambda: (_EntryPoint(_Provider()),),
        recording_capture=capture,
    )
    try:
        bundle.runtime.prepare(timeout=2)
        snapshot = bundle.runtime.observations.latest_snapshot()

        assert snapshot.record_sequence == 1
        assert capture.last_sequence == 1
        assert bundle.runtime._last_observation_recording_sequence == snapshot.sequence == 1
    finally:
        bundle.close(timeout=2)
