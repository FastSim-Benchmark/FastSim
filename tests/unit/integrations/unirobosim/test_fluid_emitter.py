from __future__ import annotations

import math
from dataclasses import replace

import pytest
from tests.unit.integrations.unirobosim.test_procedural_projection import _seal, _with_procedural_entities
from tests.unit.integrations.unirobosim.test_unirobosim_composition import _bundle, _EntryPoint, _Provider
from tests.unit.integrations.unirobosim.test_unirobosim_projection import _multi_entity_plan

from fastsim.config.fluid_declarations import compile_fluid_declarations
from fastsim.integrations.unirobosim import compose_unirobosim_runtime
from fastsim.integrations.unirobosim._fluid_emitter import (
    _batch_values,
    _Emitter,
    _outlet_state,
    _OutletState,
)
from fastsim.plan import content_digest, freeze, thaw
from fastsim.runtime import (
    FluidAttachment,
    FluidAuditEnvelope,
    FluidEmissionBatch,
    FluidEmitterRequest,
    FluidEmitterState,
    FluidReservoirSpec,
    FluidTrigger,
    FluidTriggerMode,
    RecordingCaptureContext,
    RecordingSource,
    RuntimeOptions,
)


def _with_fluid_services(
    plan,
    *services: str,
    recording_sources: tuple[str, ...] = (),
):
    requirements: dict[str, object] = {"services": list(services)}
    if recording_sources:
        requirements["recording_sources"] = list(recording_sources)
    plugin = {
        "access": {"control": {}, "observe": [], "services": list(services)},
        "requirements": requirements,
        "role": "data_consumer",
    }
    return _seal(replace(plan, plugins=freeze({"fluid_data": plugin})))


def _replay_envelope(
    *,
    sequence: int = 1,
    record_sequence: int = 10,
    generation: int = 7,
    sim_tick: int = 1,
    sequence_offset: int = 0,
) -> FluidAuditEnvelope:
    return FluidAuditEnvelope(
        sequence=sequence,
        record_sequence=record_sequence,
        run_id="recorded-run",
        generation=generation,
        sim_tick=sim_tick,
        sim_time_s=sim_tick / 240.0,
        payload=FluidEmissionBatch(
            emitter_id="recorded-spout",
            fluid_id="fluids.water",
            first_particle_index=sequence_offset,
            particle_count=1,
            sequence_offset=sequence_offset,
            outlet_position_m=(0.0, 0.0, 1.0),
            outlet_direction=(0.0, 0.0, -1.0),
            inherited_velocity_m_s=(0.0, 0.0, 0.0),
            rate_particles_s=240.0,
            speed_m_s=1.0,
            spread_radius_m=0.0,
            spray_half_angle_rad=0.0,
            seed=1,
            gravity_m_s2=(0.0, 0.0, -9.81),
            minimum_separation_m=0.0054,
        ),
        estimated_size_bytes=1024,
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


def test_compiled_declarations_register_on_prepare_restore_on_reset_and_release_on_close(plan_factory) -> None:
    plan = _with_procedural_entities(plan_factory())
    diagnostics = []
    reservoirs, emitters = compile_fluid_declarations(
        {"configured-tank": {"capacity_ml": 5.0, "initial_volume_ml": 3.0}},
        {
            "configured-spout": {
                "reservoir": "configured-tank",
                "flow": {"rate_particles_s": 100_000.0},
            }
        },
        fluid_id="fluids.water",
        path="scenario.scene.fluids.water",
        diagnostics=diagnostics,
    )
    assert diagnostics == []
    scene = thaw(plan.scenario.scene)
    scene["fluids"]["water"]["reservoirs"] = reservoirs
    scene["fluids"]["water"]["emitters"] = emitters
    scenario = replace(
        plan.scenario,
        scene=freeze(scene),
        digest=content_digest(
            {
                "behavior": None,
                "evaluation": None,
                "scene": scene,
                "schema": plan.scenario.schema,
            }
        ),
    )
    configured_plan = _seal(replace(plan, scenario=scenario))
    bundle = _bundle(configured_plan, _Provider(), run_id="configured-fluid")
    root = bundle._UniRoboSimRuntimeBundle__fluid_emitter_root
    try:
        prepared = bundle.runtime.prepare(timeout=2)
        assert bundle.fluid_emitters.status("configured-spout").generation == prepared.generation
        assert bundle.fluid_emitters.reservoir_status("configured-tank").remaining_volume_ml == 3.0
        bundle.runtime.start(timeout=2)
        bundle.runtime.pause(timeout=2)
        bundle.runtime.single_step(timeout=2)
        assert bundle.fluid_emitters.status("configured-spout").state is FluidEmitterState.COMPLETED

        reset = bundle.runtime.reset(timeout=2)
        restored = bundle.fluid_emitters.status("configured-spout")
        assert restored.generation == reset.generation
        assert restored.emitted_particles == 0
        assert bundle.fluid_emitters.reservoir_status("configured-tank").remaining_volume_ml == 3.0
    finally:
        bundle.close(timeout=2)
    assert root._emitters == {}
    assert root._reservoirs == {}
    assert root._configured_emitters == ()
    assert root._configured_reservoirs == ()


def test_scene_without_fluid_has_no_emitter_service_or_authority_participant(plan_factory) -> None:
    bundle = _bundle(plan_factory(), _Provider(), run_id="no-fluid")
    try:
        assert bundle.fluid_emitters is None
        kernel = bundle._UniRoboSimRuntimeBundle__kernel
        assert "fastsim.fluid.emitters" not in kernel.authority_participant_ids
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


def test_fluid_audit_is_pay_for_play_and_publishes_one_exact_compact_batch(plan_factory) -> None:
    plain = _bundle(_with_procedural_entities(plan_factory()), _Provider(), run_id="fluid-no-audit")
    try:
        root = plain._UniRoboSimRuntimeBundle__fluid_emitter_root
        assert root._audit_hub is None
        assert plain.fluid_audit is None
    finally:
        plain.close(timeout=2)

    plan = _with_fluid_services(
        _with_procedural_entities(plan_factory()),
        "fluid.audit",
        recording_sources=("fluid.audit",),
    )
    capture = RecordingCaptureContext("fluid-audit", (RecordingSource.FLUID_AUDIT,))
    provider = _Provider()
    bundle = compose_unirobosim_runtime(
        plan,
        run_id="fluid-audit",
        runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
        provider_entry_point_source=lambda: (_EntryPoint(provider),),
        recording_capture=capture,
    )
    try:
        bundle.runtime.prepare(timeout=2)
        subscription = bundle.fluid_audit.subscribe(capacity=2)
        bundle.runtime.start(timeout=2)
        bundle.runtime.pause(timeout=2)
        bundle.fluid_emitters.start(
            FluidEmitterRequest(
                emitter_id="audited-spout",
                fluid_id="fluids.water",
                position_m=(1.0, 2.0, 3.0),
                direction=(0.0, 0.0, -1.0),
                rate_particles_s=100_000.0,
                particle_count=3,
                speed_m_s=1.25,
                spread_radius_m=0.01,
                spray_half_angle_rad=0.2,
                seed=91,
            )
        )
        bundle.runtime.single_step(timeout=2)
        envelope = subscription.get(timeout=1)
        assert type(envelope) is FluidAuditEnvelope
        assert envelope.sequence == envelope.record_sequence == 1
        assert envelope.run_id == "fluid-audit"
        assert envelope.generation == 1
        assert envelope.sim_tick == bundle.runtime.snapshot.tick
        assert envelope.sim_time_s == pytest.approx(envelope.sim_tick / 240.0)
        assert envelope.estimated_size_bytes < 4096
        assert envelope.schema_version == "fastsim-fluid-audit/1"
        assert envelope.payload == FluidEmissionBatch(
            emitter_id="audited-spout",
            fluid_id="fluids.water",
            first_particle_index=0,
            particle_count=3,
            sequence_offset=0,
            outlet_position_m=(1.0, 2.0, 3.0),
            outlet_direction=(0.0, 0.0, -1.0),
            inherited_velocity_m_s=(0.0, 0.0, 0.0),
            rate_particles_s=100_000.0,
            speed_m_s=1.25,
            spread_radius_m=0.01,
            spray_half_angle_rad=0.2,
            seed=91,
            gravity_m_s2=(0.0, 0.0, -9.81),
            minimum_separation_m=0.0054,
        )
        assert not hasattr(envelope.payload, "positions")
        assert not hasattr(envelope.payload, "velocities")
        assert subscription.queued_items == 0

        reset = bundle.runtime.reset(timeout=2)
        assert reset.generation == 2
        bundle.fluid_emitters.start(
            FluidEmitterRequest(
                emitter_id="audited-spout",
                fluid_id="fluids.water",
                rate_particles_s=100_000.0,
                particle_count=1,
            )
        )
        bundle.runtime.single_step(timeout=2)
        second = subscription.get(timeout=1)
        assert (second.sequence, second.record_sequence, second.generation) == (2, 2, 2)
        assert second.payload.first_particle_index == 0
        assert second.payload.sequence_offset == 0
    finally:
        bundle.close(timeout=2)


def test_fluid_replay_reconstructs_exact_native_batch_and_fences_live_mutations(
    plan_factory,
    monkeypatch,
) -> None:
    calls: list[tuple[object, ...]] = []
    from fastsim.integrations.unirobosim import adapter as adapter_module

    original = adapter_module._UniRoboSimAdapter._emit_particle_fluid

    def capture(adapter, entity_id, indices, positions, velocities):
        calls.append((entity_id, indices, positions, velocities))
        return original(adapter, entity_id, indices, positions, velocities)

    monkeypatch.setattr(adapter_module._UniRoboSimAdapter, "_emit_particle_fluid", capture)
    source_plan = _with_fluid_services(
        _with_procedural_entities(plan_factory()),
        "fluid.audit",
        recording_sources=("fluid.audit",),
    )
    source_capture = RecordingCaptureContext("fluid-source", (RecordingSource.FLUID_AUDIT,))
    source = compose_unirobosim_runtime(
        source_plan,
        run_id="fluid-source",
        runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
        provider_entry_point_source=lambda: (_EntryPoint(_Provider()),),
        recording_capture=source_capture,
    )
    try:
        source.runtime.prepare(timeout=2)
        subscription = source.fluid_audit.subscribe()
        source.runtime.start(timeout=2)
        source.runtime.pause(timeout=2)
        source.fluid_emitters.start(
            FluidEmitterRequest(
                emitter_id="replayed-spout",
                fluid_id="fluids.water",
                position_m=(0.25, -0.5, 1.5),
                direction=(0.0, 1.0, 0.0),
                rate_particles_s=100_000.0,
                particle_count=4,
                speed_m_s=2.0,
                spread_radius_m=0.02,
                spray_half_angle_rad=0.3,
                seed=20260831,
            )
        )
        source.runtime.single_step(timeout=2)
        recorded = subscription.get(timeout=1)
        source_call = calls[-1]
    finally:
        source.close(timeout=2)

    replay_plan = _with_fluid_services(_with_procedural_entities(plan_factory()), "fluid.replay")
    replay = _bundle(replay_plan, _Provider(), run_id="fluid-replay")
    try:
        replay.runtime.prepare(timeout=2)
        replay.fluid_replay.load((recorded,))
        replay.fluid_replay.load((recorded,))
        assert replay.fluid_replay.loaded
        with pytest.raises(RuntimeError, match="unavailable after replay"):
            replay.fluid_emitters.start(
                FluidEmitterRequest(
                    emitter_id="forbidden-live",
                    fluid_id="fluids.water",
                    rate_particles_s=1.0,
                    particle_count=1,
                )
            )
        replay.runtime.start(timeout=2)
        replay.runtime.pause(timeout=2)
        while replay.runtime.snapshot.tick < recorded.sim_tick:
            replay.runtime.single_step(timeout=2)
        assert calls[-1] == source_call
    finally:
        replay.close(timeout=2)


def test_empty_fluid_replay_is_idempotent_and_suppresses_existing_live_emitters(plan_factory) -> None:
    replay_plan = _with_fluid_services(_with_procedural_entities(plan_factory()), "fluid.replay")
    bundle = _bundle(replay_plan, _Provider(), run_id="empty-fluid-replay")
    root = bundle._UniRoboSimRuntimeBundle__fluid_emitter_root
    try:
        bundle.runtime.prepare(timeout=2)
        bundle.fluid_emitters.start(
            FluidEmitterRequest(
                emitter_id="suppressed-spout",
                fluid_id="fluids.water",
                rate_particles_s=100_000.0,
                particle_count=2,
            )
        )
        bundle.fluid_replay.load(())
        bundle.fluid_replay.load(())
        assert root._emitters == {}
        commands_before = bundle.diagnostics["adapter"]["native_commands"]
        bundle.runtime.start(timeout=2)
        bundle.runtime.pause(timeout=2)
        bundle.runtime.single_step(timeout=2)
        assert bundle.diagnostics["adapter"]["native_commands"] == commands_before
    finally:
        bundle.close(timeout=2)
    assert root._replay_schedule is None
    assert root._replay_by_tick is None


@pytest.mark.parametrize(
    ("schedule", "message"),
    (
        ((_replay_envelope(sequence=2),), "contiguous and start at one"),
        (
            (
                _replay_envelope(),
                _replay_envelope(sequence=2, record_sequence=10, sequence_offset=1),
            ),
            "strictly increasing",
        ),
        (
            (
                _replay_envelope(),
                _replay_envelope(sequence=2, record_sequence=11, generation=8, sequence_offset=1),
            ),
            "one source generation",
        ),
    ),
)
def test_fluid_replay_rejects_malformed_complete_schedules(plan_factory, schedule, message: str) -> None:
    plan = _with_fluid_services(_with_procedural_entities(plan_factory()), "fluid.replay")
    bundle = _bundle(plan, _Provider(), run_id="invalid-fluid-replay")
    try:
        bundle.runtime.prepare(timeout=2)
        with pytest.raises(ValueError, match=message):
            bundle.fluid_replay.load(schedule)
        assert not bundle.fluid_replay.loaded
    finally:
        bundle.close(timeout=2)
