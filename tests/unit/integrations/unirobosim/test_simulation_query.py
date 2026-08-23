from __future__ import annotations

import numpy as np
import pytest
from tests.unit.integrations.unirobosim.test_procedural_projection import _with_procedural_entities
from tests.unit.integrations.unirobosim.test_unirobosim_composition import _bundle, _Provider

from fastsim.runtime import (
    CameraRgbFrame,
    ParticleFluidSnapshot,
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
