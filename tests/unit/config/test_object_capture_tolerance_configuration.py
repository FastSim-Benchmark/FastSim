from __future__ import annotations

import pytest
from tests.unit.config.test_planning_capture_tolerance_configuration import _PARAM, _register, _run

from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import thaw


@pytest.mark.parametrize("backend", ["isaaclab", "mujoco", "pybullet"])
def test_object_angle_policy_compiles_and_roundtrips_lock(component_world, tmp_path, backend):
    _register(component_world, kind="object", semantics={})
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(_run({"angular_rad": 0.005236}, backend=backend, kind="object"))
    assert thaw(compiled.execution_plan.entities)["objects.target"]["params"][_PARAM] == {"angular_rad": 0.005236}
    assert compiler.verify_lock(compiled.write_lock(tmp_path / "run.lock.yaml")).valid


@pytest.mark.parametrize("profile", [{"linear_m": 0.01}, {"joints": {}}, {"angular_rad": True},
                                      {"angular_rad": -0.1}, {"angular_rad": float("nan")},
                                      {"angular_rad": float("inf")}, {"unknown": 1}, None])
def test_object_policy_rejects_translation_joint_and_invalid_settings(component_world, profile):
    _register(component_world, kind="object", semantics={})
    with pytest.raises(ConfigCompileError):
        component_world.compiler().compile_mapping(_run(profile, kind="object"))


def test_object_policy_absence_defaults_and_instance_scope(component_world):
    _register(component_world, kind="object", semantics={})
    compiler = component_world.compiler()
    absent = compiler.compile_mapping(_run(kind="object", omit=True))
    assert _PARAM not in absent.execution_plan.entities["objects.target"]["params"]
    default = compiler.compile_mapping(_run({}, kind="object"))
    assert thaw(default.execution_plan.entities)["objects.target"]["params"][_PARAM] == {"angular_rad": 0.001}
    run = _run({"angular_rad": 0}, kind="object")
    run["scenario"]["scene"]["objects"]["other"] = {"use": "object://capture-test"}
    compiled = compiler.compile_mapping(run)
    assert thaw(compiled.execution_plan.entities)["objects.target"]["params"][_PARAM] == {"angular_rad": 0.0}
    assert _PARAM not in compiled.execution_plan.entities["objects.other"]["params"]
