from __future__ import annotations

import math

import pytest
from tests.unit.integrations.unirobosim.test_procedural_projection import _with_procedural_entities
from tests.unit.integrations.unirobosim.test_unirobosim_composition import _bundle, _Provider
from tests.unit.integrations.unirobosim.test_unirobosim_projection import _multi_entity_plan

from fastsim.integrations.unirobosim._fluid_emitter import (
    _Emitter,
    _OutletState,
    _batch_values,
    _outlet_state,
)
from fastsim.runtime import (
    FluidAttachment,
    FluidEmitterRequest,
    FluidEmitterState,
    FluidReservoirSpec,
    FluidTrigger,
    FluidTriggerMode,
)


def test_fluid_contract_supports_world_frame_and_bound_gravity_pour() -> None:
    world = FluidEmitterRequest(
        fluid_id="fluids.water",
        position_m=(1.0, 2.0, 3.0),
        direction=(0.0, 0.0, -2.0),
        rate_particles_s=60.0,
        duration_s=1.0,
        emitter_id="world-source",
    )
    assert world.direction == (0.0, 0.0, -1.0)
    assert world.attachment is None

    trigger = FluidTrigger.gravity_pour(start_angle_deg=25.0, stop_angle_deg=35.0)
    bound = FluidEmitterRequest(
        fluid_id="fluids.water",
        attachment=FluidAttachment(
            parent="objects.kettle",
            position_m=(0.2, 0.0, 0.1),
            direction_local=(1.0, 0.0, 0.0),
        ),
        reservoir_id="kettle-water",
        flow_rate_ml_s=50.0,
        trigger=trigger,
    )
    assert bound.trigger.mode is FluidTriggerMode.GRAVITY_POUR
    assert bound.trigger.start_angle_rad == pytest.approx(math.radians(25.0))
    assert bound.trigger.stop_angle_rad == pytest.approx(math.radians(35.0))


def test_spray_uses_deterministic_cone_velocities_while_stream_stays_coherent() -> None:
    def batch(half_angle: float):
        request = FluidEmitterRequest(
            fluid_id="fluids.water",
            direction=(0.0, 0.0, -1.0),
            speed_m_s=2.0,
            rate_particles_s=60.0,
            particle_count=8,
            spread_radius_m=0.0,
            spray_half_angle_rad=half_angle,
            seed=20260828,
        )
        emitter = _Emitter(request, 1, 0, 0, 8, 60.0, 1.0, "particle_count")
        outlet = _OutletState((0.0, 0.0, 0.0), request.direction, (0.0, 0.0, 0.0))
        return _batch_values(emitter, 8, outlet, (0.0, 0.0, 0.0), 0.0)

    _, stream_velocities = batch(0.0)
    spray_positions, spray_velocities = batch(math.radians(24.0))
    repeated_positions, repeated_velocities = batch(math.radians(24.0))

    assert stream_velocities == ((0.0, 0.0, -2.0),) * 8
    assert spray_positions == repeated_positions
    assert spray_velocities == repeated_velocities
    assert len(set(spray_velocities)) == 8
    for velocity in spray_velocities:
        speed = math.sqrt(sum(value * value for value in velocity))
        angle = math.acos(max(-1.0, min(1.0, -velocity[2] / speed)))
        assert speed == pytest.approx(2.0)
        assert 0.0 < angle <= math.radians(24.0)


def test_bound_outlet_composes_pose_direction_and_parent_point_velocity() -> None:
    half = math.sqrt(0.5)
    request = FluidEmitterRequest(
        fluid_id="fluids.water",
        attachment=FluidAttachment(
            parent="objects.kettle",
            position_m=(1.0, 0.0, 0.0),
            direction_local=(1.0, 0.0, 0.0),
        ),
        rate_particles_s=1.0,
        particle_count=1,
    )
    outlet = _outlet_state(
        request,
        {
            ("objects.kettle", None): (
                (10.0, 20.0, 30.0),
                (0.0, 0.0, half, half),
                (1.0, 2.0, 3.0),
                (0.0, 0.0, 2.0),
            )
        },
    )
    assert outlet.position_m == pytest.approx((10.0, 21.0, 30.0))
    assert outlet.direction == pytest.approx((0.0, 1.0, 0.0), abs=1.0e-12)
    # omega x r = (-2, 0, 0) for r=(0, 1, 0)
    assert outlet.inherited_velocity_m_s == pytest.approx((-1.0, 2.0, 3.0))


def test_reservoir_debits_only_committed_particles_and_reset_restores_volume(plan_factory) -> None:
    provider = _Provider()
    bundle = _bundle(_with_procedural_entities(plan_factory()), provider, run_id="fluid-reservoir")
    try:
        bundle.runtime.prepare(timeout=2)
        created = bundle.fluid_emitters.create_reservoir(
            FluidReservoirSpec(
                reservoir_id="kettle-water",
                fluid_id="fluids.water",
                capacity_ml=5.0,
                initial_volume_ml=3.0,
            )
        )
        assert created.remaining_volume_ml == 3.0
        bundle.runtime.start(timeout=2)
        bundle.runtime.pause(timeout=2)
        emitter = bundle.fluid_emitters.start(
            FluidEmitterRequest(
                fluid_id="fluids.water",
                attachment=FluidAttachment(position_m=(0.0, 0.0, 1.0)),
                reservoir_id="kettle-water",
                rate_particles_s=100_000.0,
                emitter_id="kettle-spout",
            )
        )
        assert emitter.state is FluidEmitterState.ACTIVE
        assert emitter.reserved_particles == 3

        bundle.runtime.single_step(timeout=2)
        completed = bundle.fluid_emitters.status("kettle-spout")
        remaining = bundle.fluid_emitters.reservoir_status("kettle-water")
        assert completed.state is FluidEmitterState.COMPLETED
        assert completed.emitted_particles == 3
        assert completed.emitted_volume_ml == pytest.approx(3.0)
        assert completed.stop_reason == "reservoir_empty"
        assert remaining.remaining_volume_ml == pytest.approx(0.0, abs=1.0e-12)

        reset = bundle.runtime.reset(timeout=2)
        restored = bundle.fluid_emitters.reservoir_status("kettle-water")
        assert restored.generation == reset.generation
        assert restored.remaining_volume_ml == 3.0
        with pytest.raises(KeyError, match="unknown fluid emitter"):
            bundle.fluid_emitters.status("kettle-spout")
    finally:
        bundle.close(timeout=2)


def test_paused_emitter_performs_no_native_particle_mutation(plan_factory) -> None:
    provider = _Provider()
    bundle = _bundle(_with_procedural_entities(plan_factory()), provider, run_id="fluid-paused")
    try:
        bundle.runtime.prepare(timeout=2)
        bundle.runtime.start(timeout=2)
        bundle.runtime.pause(timeout=2)
        bundle.fluid_emitters.start(
            FluidEmitterRequest(
                fluid_id="fluids.water",
                rate_particles_s=100_000.0,
                particle_count=2,
                enabled=False,
                emitter_id="paused-source",
            )
        )
        commands_before = bundle.diagnostics["adapter"]["native_commands"]
        bundle.runtime.single_step(timeout=2)
        commands_after = bundle.diagnostics["adapter"]["native_commands"]
        status = bundle.fluid_emitters.status("paused-source")
        assert status.state is FluidEmitterState.PAUSED
        assert status.emitted_particles == 0
        assert commands_after == commands_before
    finally:
        bundle.close(timeout=2)


def test_bound_emitter_resolves_public_entity_root_on_one_coherent_tick(plan_factory) -> None:
    provider = _Provider()
    bundle = _bundle(
        _with_procedural_entities(_multi_entity_plan(plan_factory())),
        provider,
        run_id="fluid-bound-root",
    )
    try:
        bundle.runtime.prepare(timeout=2)
        bundle.runtime.start(timeout=2)
        bundle.runtime.pause(timeout=2)
        bundle.fluid_emitters.start(
            FluidEmitterRequest(
                fluid_id="fluids.water",
                attachment=FluidAttachment(
                    parent="objects.cube",
                    position_m=(0.0, 0.0, 0.25),
                    direction_local=(0.0, 0.0, -1.0),
                ),
                rate_particles_s=100_000.0,
                particle_count=1,
                emitter_id="bound-root",
            )
        )
        bundle.runtime.single_step(timeout=2)
        status = bundle.fluid_emitters.status("bound-root")
        assert status.state is FluidEmitterState.COMPLETED
        assert status.emitted_particles == 1
    finally:
        bundle.close(timeout=2)
