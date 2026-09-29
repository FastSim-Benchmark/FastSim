from __future__ import annotations

import pytest
from tests.unit.integrations.unirobosim._world_proxy import ForwardingWorld
from tests.unit.integrations.unirobosim.test_lifecycle import Distribution, EntryPoint, Provider, WrappedWorldSession
from tests.unit.integrations.unirobosim.test_procedural_projection import _with_camera_observation_demand
from tests.unit.integrations.unirobosim.test_unirobosim_projection import _with_runtime
from unirobosim.api import CapabilityDeclaration, CapabilityId, CapabilitySet, ProviderDescriptor
from unirobosim.testing import FAKE_CAPABILITIES

from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter
from fastsim.integrations.unirobosim.aliases import backend_alias
from fastsim.integrations.unirobosim.projection import observation_providers, project_execution_plan
from fastsim.runtime import (
    ArticulationRenderState,
    RecordedRenderStateEnvelope,
    RenderStateApplyStatus,
    RuntimeInvariantError,
    RuntimeKernel,
    RuntimeOptions,
    RuntimeSnapshot,
    RuntimeState,
)

GI = "enable_global_illumination"
AO = "enable_ambient_occlusion"


def _adapter(plan, *, supported=True, method=True, wrong_readback=False):
    calls = []

    class World(ForwardingWorld):
        def configure_render_quality(self, **kwargs):
            calls.append(("quality", kwargs))
            return (1, 1) if wrong_readback else (kwargs[GI], kwargs[AO])

        def read_sensor(self, handle):
            calls.append(("camera", self.tick.step_index))
            return self.inner.read_sensor(handle)

        def apply_render_state(self, frame):
            return self.inner.apply_render_state(frame)

    if not method:
        World.configure_render_quality = None
    alias = backend_alias(plan.backend)
    extra = (CapabilityDeclaration(CapabilityId("render.quality@1")),) if supported else ()
    descriptor = ProviderDescriptor(
        alias.provider_id,
        "render quality fixture",
        alias.provider_version,
        alias.contract_version,
        CapabilitySet((*FAKE_CAPABILITIES, *extra)),
        ("unirobosim.world/v0alpha4", "unirobosim.world/v0alpha5", "unirobosim.world/v0alpha6"),
    )
    provider = Provider(provider_descriptor=descriptor)

    def open_session():
        session = WrappedWorldSession(descriptor, World)
        provider.sessions.append(session)
        return session

    provider.open = open_session
    entry = EntryPoint(
        provider,
        name=alias.alias,
        value=alias.entry_point_value,
        dist=Distribution(name=alias.distribution, version=alias.provider_version),
    )
    projection = project_execution_plan(plan)
    return _UniRoboSimAdapter(projection, entry_points=lambda: (entry,)), calls, projection


@pytest.mark.parametrize("flags", [None, {GI: False}, {AO: False}, {GI: False, AO: False}, {GI: True, AO: True}])
def test_ordinary_camera_run_applies_quality_before_first_sample_without_replay(plan_factory, flags):
    plan = _with_camera_observation_demand(plan_factory(backend="isaaclab"), ("sensors.scene_camera.camera.rgb",))
    if flags is not None:
        plan = _with_runtime(plan, render=flags)
    assert "render.state.apply" not in str(plan.plugins)
    adapter, calls, projection = _adapter(plan)
    expected = {GI: True, AO: True} | (flags or {})
    try:
        adapter.prepare(plan, seed=projection.initial_generation_seed)
        assert calls == [("quality", expected)]
        assert adapter.diagnostics["render_quality"]["first_apply"] == {
            "native_camera_reads": 0,
            "step_index": 0,
            "sim_time_seconds": 0.0,
        }
        adapter.read_observation("sensors.scene_camera", "sensors.scene_camera.camera.rgb")
        assert calls[1] == ("camera", 0)
        assert adapter.diagnostics["render_quality"]["effective"] == (expected[GI], expected[AO])
    finally:
        adapter.close()


@pytest.mark.parametrize("backend", ["mujoco", "pybullet"])
def test_other_backend_omission_keeps_native_defaults(plan_factory, backend):
    projection = project_execution_plan(plan_factory(backend=backend, launch_profile="visible"))
    assert projection.render_quality is None
    assert "render.quality@1" not in {item.capability.value for item in projection.world_spec.requirements}


def test_runtime_worker_initial_camera_and_reset_observe_prepared_quality(plan_factory):
    plan = _with_camera_observation_demand(plan_factory(backend="isaaclab"), ("sensors.scene_camera.camera.rgb",))
    adapter, calls, projection = _adapter(plan)
    runtime = RuntimeKernel(plan, adapter, run_id="render-worker", options=RuntimeOptions(step_pacing_seconds=0.0))
    for provider in observation_providers(projection):
        runtime.observations.register(provider)
    try:
        runtime.prepare(timeout=2)
        assert calls[0] == ("quality", {GI: True, AO: True})
        assert any(call[0] == "camera" for call in calls[1:])
        runtime.reset(timeout=2)
        assert sum(call[0] == "quality" for call in calls) == 1
        assert adapter.diagnostics["render_quality"]["first_apply"]["native_camera_reads"] == 0
    finally:
        runtime.close(timeout=2)


def test_visible_isaac_defaults_and_headless_without_camera_does_no_render_work(plan_factory):
    visible = project_execution_plan(plan_factory(backend="isaaclab", launch_profile="visible"))
    assert visible.render_quality == (True, True)
    assert project_execution_plan(plan_factory(backend="isaaclab")).render_quality is None


def test_headless_physics_retains_preferences_but_never_calls_renderer(plan_factory):
    plan = _with_runtime(
        plan_factory(backend="isaaclab", launch_profile="headless-physics"), render={GI: True, AO: True}
    )
    adapter, calls, projection = _adapter(plan, supported=False, method=False)
    try:
        adapter.prepare(plan, seed=projection.initial_generation_seed)
        assert calls == []
        assert projection.world_spec.metadata["fastsim_render"]["active"] is False
        assert adapter.diagnostics["render_quality"]["active"] is False
        assert adapter.diagnostics["render_quality"]["effective"] is None
    finally:
        adapter.close()


@pytest.mark.parametrize("supported,method", [(False, True), (True, False)])
def test_explicit_quality_fails_for_missing_capability_or_spi(plan_factory, supported, method):
    plan = _with_runtime(plan_factory(backend="mujoco"), render={GI: False})
    adapter, calls, projection = _adapter(plan, supported=supported, method=method)
    try:
        with pytest.raises(RuntimeInvariantError, match=r"required World capabilities|render\.quality"):
            adapter.prepare(plan, seed=projection.initial_generation_seed)
        assert calls == []
    finally:
        adapter.close()


def test_render_quality_requires_exact_boolean_readback(plan_factory):
    plan = plan_factory(backend="isaaclab", launch_profile="visible")
    adapter, _calls, projection = _adapter(plan, wrong_readback=True)
    try:
        with pytest.raises(RuntimeInvariantError, match="readback differs"):
            adapter.prepare(plan, seed=projection.initial_generation_seed)
    finally:
        adapter.close()


@pytest.mark.parametrize(
    "global_flags,legacy,expected",
    [
        ({}, (False, False), (False, False)),
        ({GI: True}, (False, False), (True, False)),
        ({AO: False}, (True, True), (True, False)),
        ({GI: False, AO: True}, (True, False), (False, True)),
    ],
)
def test_replay_quality_uses_global_explicit_fields_before_legacy_flags(plan_factory, global_flags, legacy, expected):
    plan = _with_runtime(plan_factory(backend="isaaclab", launch_profile="visible"), render=global_flags)
    adapter, calls, projection = _adapter(plan)
    try:
        adapter.prepare(plan, seed=projection.initial_generation_seed)
        articulation = projection.articulations[0]
        axes = articulation.joint_names
        frame = RecordedRenderStateEnvelope(
            1,
            None,
            "source",
            1,
            1,
            1 / 60,
            (
                ArticulationRenderState(
                    "robots.franka",
                    axes,
                    (0.0,) * len(axes),
                    (0.0,) * len(axes),
                    ("rad",) * len(axes),
                    ("rad/s",) * len(axes),
                ),
            ),
            (),
            (),
            1024,
        )
        context = RuntimeSnapshot("target", RuntimeState.PAUSED, 0, 0.0, 0.0, 1)
        result = adapter._apply_recorded_render_state(
            frame, context, 1, enable_global_illumination=legacy[0], enable_ambient_occlusion=legacy[1]
        )
        assert result.status is RenderStateApplyStatus.APPLIED
        assert calls[-1] == ("quality", {GI: expected[0], AO: expected[1]})
        assert adapter.diagnostics["render_quality"]["effective"] == expected
    finally:
        adapter.close()


@pytest.mark.parametrize("invalid", [None, {GI: 1}, {"gi": True}])
def test_projection_revalidates_render_settings_on_locked_plans(plan_factory, invalid):
    plan = _with_runtime(plan_factory(), render=invalid)
    with pytest.raises(RuntimeInvariantError, match=r"runtime\.render"):
        project_execution_plan(plan)
