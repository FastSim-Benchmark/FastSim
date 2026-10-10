from __future__ import annotations

import asyncio

import numpy as np
import pytest

from fastsim.runtime import (
    ArticulationRenderState,
    GeometryRenderState,
    ParticleFluidRenderState,
    RenderStateApplyResult,
    RenderStateApplyService,
    RenderStateApplyStatus,
    RenderStateHub,
    RigidRenderState,
    RuntimeInvariantError,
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


@pytest.mark.parametrize("geometry_hz", [5.0, 7.0, 30.0])
def test_geometry_capture_shares_commit_and_keeps_independent_cadence(geometry_hz) -> None:
    hub = RenderStateHub("capture", physics_hz=60.0)
    subscription = hub.subscribe(capacity=32, rate_hz=30.0,
                                 geometry_ids=("geometry.box",), geometry_rate_hz=geometry_hz)
    states = _states()
    samples = []
    for tick in range(1, 61):
        if not hub.capture_due(tick - 1, tick):
            continue
        ids = hub.geometry_capture_ids(1, tick - 1, tick)
        geometry = None if ids is None else (GeometryRenderState(ids[0], (tick, 0., 0.), (0., 0., 0., 1.)),)
        frame = hub.publish(previous_sim_tick=tick - 1, generation=1, sim_tick=tick, sim_time_s=tick / 60,
                            articulations=states[0], rigids=states[1], particle_fluids=states[2],
                            geometry_states=geometry)
        assert subscription.get(timeout=0) is frame
        if geometry is not None:
            samples.append(tick)
            assert frame.geometry_states[0].position_m[0] == frame.sim_tick
    expected = [2, *(next(tick for tick in range(2, 61, 2) if tick / 60 >= index / geometry_hz)
                     for index in range(1, int(geometry_hz) + 1))]
    assert samples == sorted(set(expected))


def test_geometry_capture_rejects_missing_sample_and_resets_generation() -> None:
    hub = RenderStateHub("capture")
    sub = hub.subscribe(rate_hz=30., geometry_ids=("geometry.box",), geometry_rate_hz=5.)
    states = _states()
    args = dict(previous_sim_tick=0, generation=1, sim_tick=2, sim_time_s=2 / 60,
                articulations=states[0], rigids=states[1], particle_fluids=states[2])
    with pytest.raises(RuntimeInvariantError, match="selection"):
        hub.publish(**args)
    assert hub.last_sequence == 0
    geometry = (GeometryRenderState("geometry.box", (0., 0., 0.), (0., 0., 0., 1.)),)
    hub.publish(**args, geometry_states=geometry)
    sub.get(timeout=0)
    assert hub.geometry_capture_ids(1, 3, 4) is None
    assert hub.geometry_capture_ids(2, 0, 2) == ("geometry.box",)
    sub.close()
    assert hub.geometry_capture_ids(2, 0, 2) is None


@pytest.mark.parametrize("kwargs", [
    {"geometry_ids": ("geometry.box",)},
    {"geometry_rate_hz": 5.},
    {"geometry_ids": ("geometry.box",), "geometry_rate_hz": 60.},
    {"geometry_ids": ("geometry.box", "geometry.box"), "geometry_rate_hz": 5.},
])
def test_geometry_capture_rejects_invalid_selection_before_subscription(kwargs) -> None:
    hub = RenderStateHub("capture")
    with pytest.raises(ValueError):
        hub.subscribe(**kwargs)
    assert hub.subscriber_count == 0

def test_fluid_colors_preserve_each_rgba_float32_channel():
    colors=np.asarray(((1.,0.,0.,.25),(0.,1.,0.,.75)),dtype='<f4').tobytes()
    value=ParticleFluidRenderState('fluids.water',2,np.zeros((2,3),dtype='<f4').tobytes(),colors)
    assert value.colors_rgba_f32le==colors
    for invalid in (b'',np.ones((2,4),dtype='<f4').tobytes()[:-1],np.full((2,4),np.nan,dtype='<f4').tobytes(),np.full((2,4),1.1,dtype='<f4').tobytes()):
        with pytest.raises(ValueError):
            ParticleFluidRenderState('fluids.water',2,value.positions_f32le,invalid)
