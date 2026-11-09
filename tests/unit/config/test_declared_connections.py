import copy

import pytest

from fastsim.config.compliant_connections import normalize_connections
from fastsim.diagnostics import ConfigCompileError
from fastsim.integrations.unirobosim.projection import project_execution_plan


def declaration():
    return {
        "usb": {
            "parent": "objects.phone",
            "child": "objects.plug",
            "rest_pose": {"xyz_m": [0.0, -0.082, 0.0], "quat_xyzw": [0.0, 0.0, 0.0, 1.0]},
            "properties": {
                "stiffness_n_m": 300.0,
                "damping_ns_m": 1.0,
                "angular_stiffness_nm_rad": 1.0,
                "angular_damping_nms_rad": 0.002,
                "max_force_n": 3.0,
                "max_torque_nm": 0.01,
                "break_distance_m": 0.008,
                "break_angle_rad": 0.35,
                "admission_position_m": 0.0015,
                "admission_angle_rad": 0.02,
            },
        }
    }


@pytest.mark.parametrize(
    "mutation",
    [
        "unknown",
        "robot",
        "missing",
        "quaternion",
        "nan",
        "bool",
        "admission",
        "huge_property",
        "huge_position",
        "huge_quaternion",
    ],
)
def test_strict_scene_declaration_rejects_bad_contract(mutation):
    raw = declaration()
    value = raw["usb"]
    if mutation == "unknown":
        value["extra"] = 1
    if mutation == "robot":
        value["parent"] = "robots.robot"
    if mutation == "missing":
        value["child"] = "objects.missing"
    if mutation == "quaternion":
        value["rest_pose"]["quat_xyzw"] = [0.0, 0.0, 0.0, 2.0]
    if mutation == "nan":
        value["properties"]["max_force_n"] = float("nan")
    if mutation == "bool":
        value["properties"]["max_force_n"] = True
    if mutation == "admission":
        value["properties"]["admission_position_m"] = 1.0
    if mutation == "huge_property":
        value["properties"]["max_force_n"] = 10**400
    if mutation == "huge_position":
        value["rest_pose"]["xyz_m"][0] = 10**400
    if mutation == "huge_quaternion":
        value["rest_pose"]["quat_xyzw"][0] = 10**400
    with pytest.raises(ValueError):
        normalize_connections(raw, {"objects.phone", "objects.plug"})


def test_public_compile_projects_typed_world_declaration(component_world, tmp_path, monkeypatch):
    model = tmp_path / "body.usda"
    model.write_text('#usda 1.0\n(defaultPrim = "Body")\ndef Xform "Body" {}\n')
    component_world.register(
        "object://connector-body",
        "object",
        variants={
            "isaaclab": {"resources": {"model": {"uri": str(model), "role": "simulation", "format": "model/vnd.usd"}}}
        },
    )
    raw = {
        "schema": "fastsim/2",
        "name": "connector",
        "backend": "isaaclab",
        "scenario": {
            "scene": {
                "objects": {"phone": {"use": "object://connector-body"}, "plug": {"use": "object://connector-body"}},
                "compliant_connections": declaration(),
            }
        },
    }
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(raw, source_base=tmp_path)
    assert compiler.verify_lock(compiled.write_lock(tmp_path / "valid.lock.yaml")).valid
    from tests.unit.config.test_scenario_security_and_determinism import _rehash_lock, _write_lock

    lock = compiled.lock_dict()
    lock["plan"]["scenario"]["scene"]["compliant_connections"]["usb"]["properties"]["stiffness_n_m"] = 300
    _rehash_lock(lock, scenario_changed=True)
    verification = compiler.verify_lock(_write_lock(tmp_path / "integer.lock.yaml", lock))
    assert not verification.valid
    assert any("compliant_connections is not canonical" in p for p in verification.problems)
    projection = project_execution_plan(compiled.execution_plan)
    (c,) = projection.world_spec.compliant_connections
    assert c.properties.max_force_n == 3.0
    assert c.rest_pose.position == (0.0, -0.082, 0.0)
    assert any(
        r.capability.value == "physics.compliant_connections@1" and r.required
        for r in projection.world_spec.requirements
    )
    overflowing = copy.deepcopy(raw)
    overflowing["scenario"]["scene"]["compliant_connections"]["usb"]["properties"]["max_force_n"] = 10**400
    with pytest.raises(ConfigCompileError, match="INVALID_COMPLIANT_CONNECTION"):
        compiler.compile_mapping(overflowing, source_base=tmp_path)
    without = copy.deepcopy(raw)
    del without["scenario"]["scene"]["compliant_connections"]
    omitted = compiler.compile_mapping(without, source_base=tmp_path)
    without["scenario"]["scene"]["compliant_connections"] = {}
    empty = compiler.compile_mapping(without, source_base=tmp_path)
    assert empty.execution_plan.scenario.scene == omitted.execution_plan.scenario.scene
    from dataclasses import replace

    plain = project_execution_plan(omitted.execution_plan).world_spec
    assert replace(plain, compliant_connections=()).digest == plain.digest
    assert "compliant_connections" not in plain.to_dict()
    import unirobosim.api

    from fastsim.runtime import RuntimeInvariantError

    with monkeypatch.context() as old_sdk:
        old_sdk.delattr(unirobosim.api, "CompliantConnectionSpec")
        with pytest.raises(RuntimeInvariantError, match="does not support declared compliant connections"):
            project_execution_plan(compiled.execution_plan)
        project_execution_plan(omitted.execution_plan)
    bad = copy.deepcopy(raw)
    bad["scenario"]["scene"]["compliant_connections"]["usb"]["parent"] = "objects.missing"
    with pytest.raises(ConfigCompileError):
        compiler.compile_mapping(bad, source_base=tmp_path)


def test_equal_numeric_declarations_normalize_identically():
    integer = declaration()
    integer["usb"]["properties"]["stiffness_n_m"] = 300
    assert normalize_connections(integer, {"objects.phone", "objects.plug"}) == normalize_connections(
        declaration(), {"objects.phone", "objects.plug"}
    )


def test_lock_connections_require_exact_canonical_numeric_types(component_world, tmp_path):
    from fastsim.config.compiler import _validate_scene_component_joins

    raw = declaration()
    raw["usb"]["properties"]["stiffness_n_m"] = 300
    scene = {"objects": {"phone": {}, "plug": {}}, "compliant_connections": raw}
    problems = []
    _validate_scene_component_joins(scene, {}, backend="isaaclab", problems=problems)
    assert any("compliant_connections is not canonical" in p for p in problems)
    scene["compliant_connections"] = normalize_connections(raw, {"objects.phone", "objects.plug"})
    problems = []
    _validate_scene_component_joins(scene, {}, backend="isaaclab", problems=problems)
    assert not any("compliant_connections" in p for p in problems)
