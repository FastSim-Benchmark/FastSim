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


@pytest.mark.parametrize("mutation", ["unknown", "robot", "missing", "quaternion", "nan", "bool", "admission"])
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
    with pytest.raises(ValueError):
        normalize_connections(raw, {"objects.phone", "objects.plug"})


def test_public_compile_projects_typed_world_declaration(component_world, tmp_path):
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
    projection = project_execution_plan(compiled.execution_plan)
    (c,) = projection.world_spec.compliant_connections
    assert c.properties.max_force_n == 3.0
    assert c.rest_pose.position == (0.0, -0.082, 0.0)
    bad = copy.deepcopy(raw)
    bad["scenario"]["scene"]["compliant_connections"]["usb"]["parent"] = "objects.missing"
    with pytest.raises(ConfigCompileError):
        compiler.compile_mapping(bad, source_base=tmp_path)
