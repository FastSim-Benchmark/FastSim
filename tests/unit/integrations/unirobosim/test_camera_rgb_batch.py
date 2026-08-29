from __future__ import annotations

import copy
from dataclasses import replace

import numpy as np
import pytest
from tests.unit.integrations.unirobosim._world_proxy import ForwardingWorld
from tests.unit.integrations.unirobosim.test_procedural_projection import (
    _record_camera_semantics,
    _replace_entity_data,
    _seal,
    _with_procedural_entities,
)
from tests.unit.integrations.unirobosim.test_unirobosim_composition import _EntryPoint, _Provider
from unirobosim.testing.fake_backend import FakeSession

from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter
from fastsim.integrations.unirobosim.projection import project_execution_plan
from fastsim.plan import content_digest, freeze, thaw
from fastsim.runtime import RuntimeInvariantError


class _BatchWorld(ForwardingWorld):
    def __init__(self, inner, *, result_mode: str = "valid") -> None:
        super().__init__(inner)
        self.result_mode = result_mode
        self.batch_calls: list[tuple[str, ...]] = []
        self.single_calls: list[str] = []

    def read_sensor(self, handle):
        self.single_calls.append(handle.path.value)
        return self.inner.read_sensor(handle)

    def read_sensors(self, handles):
        materialized = tuple(handles)
        self.batch_calls.append(tuple(handle.path.value for handle in materialized))
        if self.result_mode == "raise":
            raise RuntimeError("injected batch read failure")
        samples = tuple(self.inner.read_sensor(handle) for handle in materialized)
        if self.result_mode == "reverse":
            return tuple(reversed(samples))
        if self.result_mode == "duplicate" and len(samples) > 1:
            return (samples[0],) * len(samples)
        return samples


class _FallbackWorld(ForwardingWorld):
    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.single_calls: list[str] = []

    def read_sensor(self, handle):
        self.single_calls.append(handle.path.value)
        return self.inner.read_sensor(handle)


class _CombinedStepSensorWorld(_BatchWorld):
    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.combined_calls: list[tuple[tuple[str, ...], tuple[str, ...]]] = []

    def step_and_read_articulations_and_sensors(self, articulation_handles, sensor_handles, count=1):
        articulations = tuple(articulation_handles)
        sensors = tuple(sensor_handles)
        self.combined_calls.append(
            (
                tuple(handle.path.value for handle in articulations),
                tuple(handle.path.value for handle in sensors),
            )
        )
        tick = self.inner.step(count)
        states = tuple(self.inner.read_articulation(handle) for handle in articulations)
        samples = tuple(self.inner.read_sensor(handle) for handle in sensors)
        return tick, states, samples


class _WrappedSession(FakeSession):
    def __init__(self, descriptor, world_factory) -> None:
        super().__init__(descriptor)
        self._world_factory = world_factory
        self.returned_world = None

    def build(self, spec, *, build_input=None):
        self.returned_world = self._world_factory(super().build(spec, build_input=build_input))
        return self.returned_world


class _WrappedProvider(_Provider):
    def __init__(self, world_factory) -> None:
        super().__init__()
        self._world_factory = world_factory

    def open(self):
        session = _WrappedSession(self.descriptor, self._world_factory)
        self.sessions.append(session)
        return session


def _three_camera_plan(
    plan,
    *,
    rate_policy: str = "exact",
    sensor_hz: dict[str, float] | None = None,
):
    candidate = _replace_entity_data(
        _with_procedural_entities(plan),
        "sensors.scene_camera",
        semantics=_record_camera_semantics(),
    )
    entities = thaw(candidate.entities)
    template = entities["sensors.scene_camera"]
    for name in ("rear_camera", "wrist_camera"):
        entity_id = f"sensors.{name}"
        entity = copy.deepcopy(template)
        entity["id"] = entity_id
        entities[entity_id] = entity
    scene = thaw(candidate.scenario.scene)
    scene["sensors"] = {
        entity_id.removeprefix("sensors."): entity
        for entity_id, entity in entities.items()
        if entity_id.startswith("sensors.")
    }
    scenario = replace(
        candidate.scenario,
        scene=freeze(scene),
        digest=content_digest(
            {
                "behavior": None,
                "evaluation": None,
                "scene": scene,
                "schema": candidate.scenario.schema,
            }
        ),
    )
    channels = tuple(f"{entity_id}.camera.rgb" for entity_id in sorted(entities) if entity_id.startswith("sensors."))
    plugin = {
        "access": {"observe": list(channels), "services": ["observations"]},
        "requirements": {"observation_demand": list(channels), "services": ["observations"]},
        "role": "extension",
    }
    runtime = thaw(candidate.runtime)
    runtime.update(
        {
            "control_hz": 60.0,
            "physics_hz": 60.0,
            "rate_policy": rate_policy,
            "sensor_hz": {} if sensor_hz is None else sensor_hz,
        }
    )
    return _seal(
        replace(
            candidate,
            scenario=scenario,
            entities=freeze(entities),
            plugins=freeze({"observer": plugin}),
            runtime=freeze(runtime),
        )
    )


def _prepared_adapter(plan, provider):
    projection = project_execution_plan(plan)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (_EntryPoint(provider),))
    adapter.prepare(plan, seed=projection.initial_generation_seed)
    session = provider.sessions[-1]
    assert isinstance(session, _WrappedSession)
    assert session.returned_world is not None
    return adapter, session.returned_world


def _read_rgb(adapter, entity_id: str) -> np.ndarray:
    return adapter.read_observation(entity_id, f"{entity_id}.camera.rgb")


def test_projection_retains_canonical_sensor_schedule(plan_factory) -> None:
    rates = {
        "sensors.rear_camera.camera.rgb": 30,
        "sensors.scene_camera.camera.rgb": 60.0,
        "sensors.wrist_camera.camera.rgb": 20,
    }
    projection = project_execution_plan(_three_camera_plan(plan_factory(), sensor_hz=rates))

    assert projection.physics_hz == 60.0
    assert projection.rate_policy == "exact"
    assert dict(projection.sensor_hz) == {key: float(value) for key, value in rates.items()}


def test_exact_mixed_rates_batch_only_cameras_due_at_the_same_tick(plan_factory) -> None:
    rates = {
        "sensors.scene_camera.camera.rgb": 60.0,
        "sensors.rear_camera.camera.rgb": 30.0,
        "sensors.wrist_camera.camera.rgb": 20.0,
    }
    provider = _WrappedProvider(_BatchWorld)
    adapter, world = _prepared_adapter(_three_camera_plan(plan_factory(), sensor_hz=rates), provider)
    try:
        for expected_paths in (
            ("/sensors/rear_camera", "/sensors/scene_camera", "/sensors/wrist_camera"),
            ("/sensors/scene_camera",),
            ("/sensors/rear_camera", "/sensors/scene_camera"),
            ("/sensors/scene_camera", "/sensors/wrist_camera"),
        ):
            _read_rgb(adapter, "sensors.scene_camera")
            assert world.batch_calls[-1] == expected_paths
            adapter.step()
        assert world.single_calls == []
    finally:
        adapter.close()


def test_accumulate_schedule_matches_drift_free_observation_cadence(plan_factory) -> None:
    rates = {
        "sensors.scene_camera.camera.rgb": 60.0,
        "sensors.rear_camera.camera.rgb": 24.0,
        "sensors.wrist_camera.camera.rgb": 10.0,
    }
    provider = _WrappedProvider(_BatchWorld)
    adapter, world = _prepared_adapter(
        _three_camera_plan(plan_factory(), rate_policy="accumulate", sensor_hz=rates),
        provider,
    )
    try:
        observed = []
        for _ in range(7):
            _read_rgb(adapter, "sensors.scene_camera")
            observed.append(world.batch_calls[-1])
            adapter.step()
        assert observed == [
            ("/sensors/rear_camera", "/sensors/scene_camera", "/sensors/wrist_camera"),
            ("/sensors/scene_camera",),
            ("/sensors/scene_camera",),
            ("/sensors/rear_camera", "/sensors/scene_camera"),
            ("/sensors/scene_camera",),
            ("/sensors/rear_camera", "/sensors/scene_camera"),
            ("/sensors/scene_camera", "/sensors/wrist_camera"),
        ]
    finally:
        adapter.close()


@pytest.mark.parametrize("result_mode", ["reverse", "duplicate"])
def test_wrong_order_or_duplicate_batch_result_is_atomic(plan_factory, result_mode: str) -> None:
    provider = _WrappedProvider(lambda inner: _BatchWorld(inner, result_mode=result_mode))
    adapter, world = _prepared_adapter(_three_camera_plan(plan_factory()), provider)
    try:
        with pytest.raises(RuntimeInvariantError, match="envelope"):
            _read_rgb(adapter, "sensors.scene_camera")
        assert adapter._camera_rgb_cache == {}

        world.result_mode = "valid"
        rgb = _read_rgb(adapter, "sensors.scene_camera")
        assert rgb.shape == (720, 1280, 3)
        assert len(world.batch_calls) == 2
        assert len(adapter._camera_rgb_cache) == 3
    finally:
        adapter.close()


def test_advertised_batch_failure_propagates_without_single_read_fallback(plan_factory) -> None:
    provider = _WrappedProvider(lambda inner: _BatchWorld(inner, result_mode="raise"))
    adapter, world = _prepared_adapter(_three_camera_plan(plan_factory()), provider)
    try:
        with pytest.raises(RuntimeInvariantError, match="camera batch read failed"):
            _read_rgb(adapter, "sensors.scene_camera")
        assert world.single_calls == []
        assert adapter._camera_rgb_cache == {}
    finally:
        adapter.close()


def test_world_without_optional_batch_method_keeps_single_sensor_fallback(plan_factory) -> None:
    provider = _WrappedProvider(_FallbackWorld)
    adapter, world = _prepared_adapter(_three_camera_plan(plan_factory()), provider)
    try:
        first = _read_rgb(adapter, "sensors.scene_camera")
        second = _read_rgb(adapter, "sensors.rear_camera")
        assert first.shape == second.shape == (720, 1280, 3)
        assert world.single_calls == ["/sensors/scene_camera", "/sensors/rear_camera"]
        assert adapter.diagnostics["native_camera_reads"] == 2
    finally:
        adapter.close()


def test_due_camera_batch_is_prefetched_by_combined_step_transaction(plan_factory) -> None:
    rates = {
        "sensors.scene_camera.camera.rgb": 30.0,
        "sensors.rear_camera.camera.rgb": 30.0,
        "sensors.wrist_camera.camera.rgb": 30.0,
    }
    provider = _WrappedProvider(_CombinedStepSensorWorld)
    adapter, world = _prepared_adapter(_three_camera_plan(plan_factory(), sensor_hz=rates), provider)
    try:
        adapter.step()
        assert world.combined_calls == []
        adapter.step()
        assert world.combined_calls == [
            (
                ("/robots/franka",),
                ("/sensors/rear_camera", "/sensors/scene_camera", "/sensors/wrist_camera"),
            )
        ]

        for entity_id in ("sensors.scene_camera", "sensors.rear_camera", "sensors.wrist_camera"):
            assert _read_rgb(adapter, entity_id).shape == (720, 1280, 3)
        assert world.batch_calls == []
        assert adapter.diagnostics["native_camera_reads"] == 1
    finally:
        adapter.close()
