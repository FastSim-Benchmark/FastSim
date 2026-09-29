from __future__ import annotations

import pytest

from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import thaw


@pytest.mark.parametrize(
    "render",
    [
        {},
        {"enable_global_illumination": False},
        {"enable_ambient_occlusion": True},
        {"enable_global_illumination": False, "enable_ambient_occlusion": False},
    ],
)
def test_runtime_render_roundtrips_without_inventing_explicit_fields(component_world, minimal_run, render):
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"render": render}
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(minimal_run)
    assert thaw(compiled.effective)["runtime"]["render"] == render
    assert thaw(compiled.execution_plan.runtime)["render"] == render
    assert compiled.lock_dict()["plan"]["runtime"]["render"] == render
    assert compiler.materialize_mapping(minimal_run)["runtime"]["render"] == render
    assert compiler.verify_lock(compiled.write_lock(component_world.root / "run.lock.yaml")).valid


@pytest.mark.parametrize(
    "render",
    [None, False, [], {"gi": True}, {"enable_global_illumination": 1}, {"enable_ambient_occlusion": "false"}],
)
def test_runtime_render_rejects_unknown_fields_and_non_booleans(component_world, minimal_run, render):
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"render": render}
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(minimal_run)
    assert any(item.path.startswith("runtime.render") for item in caught.value.diagnostics)


def test_headless_physics_retains_render_preferences_for_later_launch_profile_switch(component_world, minimal_run):
    component_world.register("object://cube", "object")
    render = {"enable_global_illumination": True, "enable_ambient_occlusion": False}
    minimal_run["runtime"] = {"launch_profile": "visible", "render": render}
    compiled = component_world.compiler().compile_mapping(minimal_run, launch_profile_override="headless-physics")
    assert compiled.execution_plan.runtime["launch_profile"] == "headless-physics"
    assert thaw(compiled.execution_plan.runtime)["render"] == render
