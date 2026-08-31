from __future__ import annotations

import asyncio

import numpy as np

from fastsim.runtime import (
    ArticulationRenderState,
    ParticleFluidRenderState,
    RenderStateApplyResult,
    RenderStateApplyService,
    RenderStateApplyStatus,
    RenderStateHub,
    RigidRenderState,
)


def _states():
    articulation = ArticulationRenderState(
        entity_id="robots.arm",
        joint_names=("joint",),
        joint_positions=(0.25,),
        joint_velocities=(0.5,),
        joint_position_units=("rad",),
        joint_velocity_units=("rad/s",),
    )
    rigid = RigidRenderState(
        entity_id="objects.box",
        position_m=(1.0, 2.0, 3.0),
        orientation_xyzw=(0.0, 0.0, 0.0, 1.0),
        linear_velocity_m_s=(0.1, 0.2, 0.3),
        angular_velocity_rad_s=(0.4, 0.5, 0.6),
    )
    positions = np.asarray(((1.0, 2.0, 3.0), (4.0, 5.0, 6.0)), dtype="<f4")
    fluid = ParticleFluidRenderState("fluids.water", 2, positions.tobytes())
    return (articulation,), (rigid,), (fluid,)


def test_render_state_capture_rate_skips_reads_and_sequence_allocation() -> None:
    allocations: list[int] = []
    hub = RenderStateHub(
        "run-1",
        physics_hz=60.0,
        record_sequence_allocator=lambda: allocations.append(len(allocations) + 1) or allocations[-1],
    )
    subscription = hub.subscribe(capacity=2, rate_hz=30.0)
    articulations, rigids, fluids = _states()

    assert hub.capture_due(0, 1) is False
    assert (
        hub.publish(
            previous_sim_tick=0,
            generation=1,
            sim_tick=1,
            sim_time_s=1.0 / 60.0,
            articulations=articulations,
            rigids=rigids,
            particle_fluids=fluids,
        )
        is None
    )
    assert allocations == []
    assert hub.last_sequence == 0

    assert hub.capture_due(1, 2) is True
    envelope = hub.publish(
        previous_sim_tick=1,
        generation=1,
        sim_tick=2,
        sim_time_s=2.0 / 60.0,
        articulations=articulations,
        rigids=rigids,
        particle_fluids=fluids,
    )
    assert envelope is subscription.get(timeout=0)
    assert envelope is not None
    assert envelope.record_sequence == 1
    assert envelope.particle_fluids[0].encoding == "f32le-xyz"
    assert envelope.particle_fluids[0].positions_m().flags.writeable is False


def test_render_state_apply_service_async_uses_cancellable_port() -> None:
    articulations, rigids, fluids = _states()
    hub = RenderStateHub("source", physics_hz=60.0)
    subscription = hub.subscribe(rate_hz=60.0)
    frame = hub.publish(
        previous_sim_tick=0,
        generation=1,
        sim_tick=1,
        sim_time_s=1.0 / 60.0,
        articulations=articulations,
        rigids=rigids,
        particle_fluids=fluids,
    )
    assert frame is subscription.get(timeout=0)
    assert frame is not None
    expected = RenderStateApplyResult(
        status=RenderStateApplyStatus.APPLIED,
        source_run_id=frame.run_id,
        source_generation=frame.generation,
        source_sim_tick=frame.sim_tick,
        target_run_id="target",
        target_generation=1,
        target_sim_tick=frame.sim_tick,
        applied_entity_count=3,
    )
    async_calls = 0

    def apply(_frame, _timeout):
        return expected

    async def apply_async(_frame, _timeout):
        nonlocal async_calls
        async_calls += 1
        await asyncio.sleep(0)
        return expected

    service = RenderStateApplyService(apply, apply_async)
    assert asyncio.run(service.load_async(frame, timeout=1.0)) is expected
    assert async_calls == 1
