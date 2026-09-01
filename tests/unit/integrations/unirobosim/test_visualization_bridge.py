from __future__ import annotations

import asyncio

import pytest
from tests.unit.integrations.unirobosim.test_scene_command_bridge import _bundle, _object_plan, _PlanningProvider
from tests.unit.integrations.unirobosim.test_unirobosim_composition import _EntryPoint, _Provider

from fastsim.api.application import _application_plan
from fastsim.api.visualization import (
    VISUALIZATION_SERVICE_ID,
    VisualizationError,
    VisualizationErrorCode,
    VisualizationLifetime,
    VisualizationSeverity,
    lines,
    mesh_instances,
    mesh_resource,
    points,
    poses,
    trajectory,
)
from fastsim.integrations.unirobosim import compose_unirobosim_runtime
from fastsim.runtime import RuntimeOptions


def test_runtime_authority_publishes_upserts_and_clears(plan_factory) -> None:
    provider = _PlanningProvider()
    bundle = _bundle(_object_plan(plan_factory), provider, run_id="visualization-contract")
    try:
        bundle.runtime.prepare(timeout=2)
        service = bundle.visualization
        assert service.service_id == VISUALIZATION_SERVICE_ID
        first = service.publish(
            (
                points("contacts", ((0.0, 0.0, 0.0),), layer="mission", group="contact"),
                trajectory("ee-plan", ((0.0, 0.0, 0.0), (0.2, 0.0, 0.1)), layer="mission"),
            ),
            event_id="mission.pick.plan",
            deadline_s=2,
        )
        assert (first.accepted_count, first.active_count, first.sim_tick) == (2, 2, 0)

        updated = service.publish(
            (points("contacts", ((1.0, 2.0, 3.0),), layer="mission", group="contact"),),
            deadline_s=2,
        )
        assert (updated.accepted_count, updated.active_count) == (1, 2)
        world = provider.sessions[0]._active_world
        assert world is not None
        assert world._debug_primitives[("mission", "contact", "contacts")].geometry_m.values == (1.0, 2.0, 3.0)

        cleared = service.clear(layer="mission", group="contact", deadline_s=2)
        assert cleared.cleared_count == 1
        assert tuple(world._debug_primitives) == (("mission", "trajectories", "ee-plan"),)
        metric = service.metric(
            "planner.solve",
            {"duration": 12.5, "candidates": 4.0},
            units={"duration": "ms", "candidates": "count"},
            metadata={"action_id": "pick-cup"},
        )
        event = service.event(
            "pick.plan.ready",
            "collision-free trajectory selected",
            category="mission.planner",
            severity=VisualizationSeverity.INFO,
        )
        snapshot = service.snapshot()
        assert snapshot.active_primitives[0].primitive_id == "ee-plan"
        assert snapshot.metric_samples == (metric,)
        assert snapshot.events == (event,)
    finally:
        bundle.close(timeout=2)


def test_physics_only_visualization_fails_locally_without_poisoning_runtime(plan_factory) -> None:
    provider = _PlanningProvider()
    plan = _object_plan(lambda: plan_factory(launch_profile="headless-physics"))
    bundle = _bundle(plan, provider, run_id="visualization-physics-only")
    try:
        bundle.runtime.prepare(timeout=2)
        with pytest.raises(VisualizationError, match="headless-physics has no renderer") as caught:
            bundle.visualization.publish(
                (points("goal", ((0.0, 0.0, 0.0),)),),
                deadline_s=2,
            )
        assert caught.value.code is VisualizationErrorCode.UNAVAILABLE
        assert bundle.runtime.snapshot.state.value == "ready"
    finally:
        bundle.close(timeout=2)


def test_non_world_frame_is_resolved_before_native_publish(plan_factory, monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _PlanningProvider()
    bundle = _bundle(
        _object_plan(plan_factory),
        provider,
        run_id="visualization-frame-resolution",
        planning_reads=True,
    )
    try:
        bundle.runtime.prepare(timeout=2)
        world = provider.sessions[0]._active_world
        assert world is not None
        state = bundle.planning_raw.snapshot().state
        frame = next(item for item in state.frames if item.frame_id != state.world_frame_id)
        result = bundle.visualization.publish(
            (poses("local-pose", (((0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)),), frame_id=frame.frame_id),),
            deadline_s=2,
        )
        assert result.accepted_count == 1
        primitive = world._debug_primitives[("debug", "poses", "local-pose")]
        assert primitive.geometry_m.values[:3] == pytest.approx(frame.world_pose.position_m)
        assert primitive.metadata["fastsim.source_frame_id"] == frame.frame_id
        assert primitive.metadata["fastsim.frame_id"] == state.world_frame_id

        resource = mesh_resource(
            "mesh.frame_test",
            ((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)),
            ((0, 1, 2),),
        )
        mesh = mesh_instances(
            "local-mesh",
            resource.resource_id,
            (((0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), (1.0, 2.0, 3.0)),),
            frame_id=frame.frame_id,
        )
        batches = []
        original_publish_debug = world.publish_debug

        def capture_batch(batch):
            batches.append(batch)
            return original_publish_debug(batch)

        monkeypatch.setattr(world, "publish_debug", capture_batch)
        mesh_result = bundle.visualization.publish((mesh,), mesh_resources=(resource,), deadline_s=2)
        assert mesh_result.accepted_count == 1
        resolved_mesh = world._debug_primitives[("debug", "meshes", "local-mesh")]
        assert resolved_mesh.geometry_m.values[:3] == pytest.approx(frame.world_pose.position_m)
        assert resolved_mesh.geometry_m.values[7:10] == (1.0, 2.0, 3.0)
        bundle.visualization.publish((mesh,), mesh_resources=(resource,), deadline_s=2)
        assert batches[0].mesh_resources == (resource,)
        assert batches[1].mesh_resources == ()
    finally:
        bundle.close(timeout=2)


def test_application_facade_and_generation_fence(plan_factory) -> None:
    provider = _Provider()
    plan = _object_plan(plan_factory)

    def factory(compiled, *, run_id, application_planning_reads=False, recording_capture=None):
        assert recording_capture is None
        return compose_unirobosim_runtime(
            compiled,
            run_id=run_id,
            runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
            provider_entry_point_source=lambda: (_EntryPoint(provider),),
            application_planning_reads=application_planning_reads,
        )

    async def scenario() -> None:
        app = _application_plan(plan, runtime_bundle_factory=factory, timeout=2)
        try:
            prepared = await app.prepare()
            published = await app.visualization.publish(
                (lines("approach", (((0.0, 0.0, 0.0), (0.2, 0.0, 0.0)),), layer="mission"),)
            )
            assert published.generation == prepared.runtime.generation
            cleared = await app.visualization.clear(layer="mission")
            assert cleared.cleared_count == 1
            await app.reset()
            with pytest.raises(VisualizationError) as stale:
                await app.visualization.publish(
                    (points("stale", ((0.0, 0.0, 0.0),)),),
                    generation=prepared.runtime.generation,
                )
            assert stale.value.code is VisualizationErrorCode.STALE_GENERATION
        finally:
            await app.close()

    asyncio.run(scenario())


def test_reset_clears_even_manual_generation_owned_overlays(plan_factory) -> None:
    provider = _Provider()
    bundle = _bundle(_object_plan(plan_factory), provider, run_id="visualization-reset")
    try:
        bundle.runtime.prepare(timeout=2)
        bundle.visualization.publish(
            (points("manual", ((0.0, 0.0, 0.0),), lifetime=VisualizationLifetime.manual()),),
            deadline_s=2,
        )
        world = provider.sessions[0]._active_world
        assert world is not None and world._debug_primitives
        bundle.runtime.reset(timeout=2)
        assert not world._debug_primitives
        snapshot = bundle.visualization.snapshot()
        assert not snapshot.active_primitives
        assert not snapshot.metric_samples
        assert not snapshot.events
    finally:
        bundle.close(timeout=2)
