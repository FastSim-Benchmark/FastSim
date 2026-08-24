from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import FrozenDict, thaw


def _codes(error: ConfigCompileError) -> set[str]:
    return {item.code for item in error.diagnostics}


def test_minimal_run_is_deeply_immutable(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object", with_resource=True)
    original = copy.deepcopy(minimal_run)
    compiled = component_world.compiler().compile_mapping(minimal_run)
    minimal_run["scenario"]["scene"]["objects"]["cube"]["use"] = "object://changed"
    assert isinstance(compiled.effective, FrozenDict)
    assert compiled.authoring["scenario"]["scene"]["objects"]["cube"]["use"] == "object://cube"
    assert thaw(compiled.authoring) == original
    with pytest.raises(TypeError):
        compiled.effective["backend"] = "mujoco"  # type: ignore[index]


def test_omitted_runtime_uses_60_hz_physics_default_in_effective_plan_and_lock(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object")

    compiled = component_world.compiler().compile_mapping(minimal_run)
    expected = {
        "control_hz": 30.0,
        "physics_hz": 60.0,
        "rate_policy": "exact",
        "seed": 0,
        "sensor_hz": {},
    }

    assert thaw(compiled.effective)["runtime"] == expected
    assert thaw(compiled.execution_plan.runtime) == expected
    assert compiled.lock_dict()["plan"]["runtime"] == expected


@pytest.mark.parametrize("physics_hz", [60, 120, 240])
def test_explicit_physics_rates_remain_supported(component_world, minimal_run, physics_hz: int) -> None:
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"physics_hz": physics_hz, "control_hz": 30}

    compiled = component_world.compiler().compile_mapping(minimal_run)

    assert compiled.execution_plan.runtime["physics_hz"] == float(physics_hz)
    assert compiled.execution_plan.runtime["control_hz"] == 30.0


def test_exact_rate_policy_rejects_non_integer_60_to_40_control_ratio(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"physics_hz": 60, "control_hz": 40, "rate_policy": "exact"}

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(minimal_run)

    assert "INEXACT_CONTROL_RATE" in _codes(caught.value)


def test_full_scene_preserves_pose_scale_semantics_control_and_plugins(component_world) -> None:
    component_world.register_full_catalog()
    run = {
        "schema": "fastsim/2",
        "name": "full-scene",
        "backend": "isaaclab",
        "runtime": {
            "physics_hz": 120,
            "control_hz": 30,
            "sensor_hz": {"camera": 30},
            "seed": 42,
        },
        "scenario": {
            "scene": {
                "environment": {"use": "scene://room"},
                "objects": {
                    "cube": {
                        "use": "object://cube",
                        "pose": {"xyz_m": [1, 2, 3], "quat_xyzw": [0, 0, 0, 1]},
                        "scale": [0.1, 0.2, 0.3],
                    }
                },
                "articulations": {"microwave": {"use": "articulation://microwave"}},
                "robots": {
                    "arm": {"use": "robot://franka"},
                    "carrier": {"use": "robot://mobile", "scale": 0.5},
                },
                "deformables": {"cloth": {"use": "deformable://cloth"}},
                "fluids": {"water": {"use": "fluid://water"}},
                "sensors": {"camera": {"use": "sensor://rgbd", "mount": "arm.frames.camera_mount"}},
                "lights": {"key": {"use": "light://dome"}},
            }
        },
        "control": {
            "default_robot": "arm",
        },
        "plugins": {
            "rules": {
                "use": "plugin://example/rulebased",
                "access": {
                    "control": {"robot": ["arm", "gripper"]},
                    "services": ["control", "control.targets"],
                },
                "bindings": {"robot": "arm"},
                "config": {"program": "pick.yaml"},
            },
            "record": {"use": "plugin://fastsim/record", "config": {"profile": "training"}},
        },
    }
    compiled = component_world.compiler().compile_mapping(run)
    effective = thaw(compiled.effective)
    assert set(effective["scenario"]["scene"]) == {
        "articulations",
        "deformables",
        "environment",
        "fluids",
        "lights",
        "objects",
        "robots",
        "sensors",
    }
    assert effective["scenario"]["scene"]["objects"]["cube"]["scale"] == [0.1, 0.2, 0.3]
    assert effective["scenario"]["scene"]["robots"]["carrier"]["scale"] == [0.5, 0.5, 0.5]
    assert effective["scenario"]["scene"]["articulations"]["microwave"]["kind"] == "articulation"
    assert effective["control"]["precedence"] == ["rules"]
    assert effective["plugins"]["rules"]["bindings"] == {"robot": "robots.arm"}
    assert effective["plugins"]["rules"]["access"]["control"] == {"robot": ["arm", "gripper"]}
    assert effective["plugins"]["record"]["config"]["profile"] == "training"
    assert compiled.execution_plan.entities["sensors.camera"]["semantics"]["channels"]["depth"]["unit"] == "m"
    assert len(compiled.execution_plan.components) == 11


def test_multiple_robots_without_a_control_plugin_do_not_require_a_default(component_world) -> None:
    component_world.register("robot://one", "robot")
    component_world.register("robot://two", "robot")
    run = {
        "schema": "fastsim/2",
        "name": "multi",
        "backend": "mujoco",
        "scenario": {"scene": {"robots": {"one": {"use": "robot://one"}, "two": {"use": "robot://two"}}}},
    }
    compiled = component_world.compiler().compile_mapping(run)
    assert compiled.execution_plan.control["default_robot"] is None


def test_wrong_kind_mount_and_capability_are_aggregated(component_world) -> None:
    component_world.register("object://cube", "object")
    component_world.register("sensor://camera", "sensor", requires=["raytracing"])
    run = {
        "schema": "fastsim/2",
        "name": "bad",
        "backend": "pybullet",
        "scenario": {
            "scene": {
                "robots": {"arm": {"use": "object://cube"}},
                "sensors": {"camera": {"use": "sensor://camera", "mount": "missing.frames.camera"}},
            }
        },
    }
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)
    assert {"ENTITY_KIND_MISMATCH", "MOUNT_ENTITY_NOT_FOUND", "MISSING_CAPABILITY"} <= _codes(caught.value)


@pytest.mark.parametrize("mount", ["robot", "robot.links.panda_link8"])
def test_compiler_preserves_shorthand_robot_camera_mounts(component_world, mount: str) -> None:
    component_world.register(
        "robot://mount-target",
        "robot",
        semantics={"groups": {}, "joints": [], "links": ["panda_link8"]},
    )
    component_world.register("sensor://camera", "sensor")

    compiled = component_world.compiler().compile_mapping(
        {
            "schema": "fastsim/2",
            "name": "camera-mount-shorthand",
            "backend": "pybullet",
            "scenario": {
                "scene": {
                    "robots": {"robot": {"use": "robot://mount-target"}},
                    "sensors": {"camera": {"use": "sensor://camera", "mount": mount}},
                }
            },
        }
    )

    assert compiled.execution_plan.entities["sensors.camera"]["mount"] == mount


def test_unknown_fields_legacy_and_forbidden_composition_fail_with_locations(component_world, tmp_path: Path) -> None:
    text = """schema: fastsim/v2
name: old
backend: isaaclab
FROM: base.yaml
scene:
  objects:
    cube:
      use: object://cube
      scael: 2
"""
    path = tmp_path / "bad.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_file(path)
    assert {"CONFIG_COMPOSITION_FORBIDDEN", "UNKNOWN_FIELD", "UNSUPPORTED_SCHEMA"} <= _codes(caught.value)
    assert all(item.location is not None for item in caught.value.diagnostics)


def test_schema_errors_are_aggregated(component_world, minimal_run) -> None:
    component_world.register(
        "object://cube",
        "object",
        config_schema={
            "type": "object",
            "properties": {
                "mode": {"enum": ["dynamic", "fixed"], "type": "string"},
                "mass": {"minimum": 0.01, "type": "number"},
            },
            "required": ["mode", "mass"],
            "additionalProperties": False,
        },
    )
    minimal_run["scenario"]["scene"]["objects"]["cube"]["params"] = {"mode": "bad", "mass": "heavy", "typo": 1}
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(minimal_run)
    assert {"CONFIG_ENUM_MISMATCH", "CONFIG_TYPE_MISMATCH", "UNKNOWN_COMPONENT_CONFIG_FIELD"} <= _codes(caught.value)


def test_robot_and_articulation_initial_joint_state_uses_manifest_semantics(component_world) -> None:
    component_world.register(
        "robot://arm",
        "robot",
        semantics={"joints": ["joint1", "joint2"], "groups": {"arm": ["joint1", "joint2"]}},
    )
    run = {
        "schema": "fastsim/2",
        "name": "initial-joints",
        "backend": "isaaclab",
        "scenario": {
            "scene": {
                "robots": {
                    "robot": {
                        "use": "robot://arm",
                        "initial_state": {
                            "joints": {
                                "joint1": {"position": 0.5, "velocity": 0.0},
                                "missing": 1.0,
                                "joint2": {"velocity": "fast", "effort": 1.0},
                            }
                        },
                    }
                }
            }
        },
    }
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)
    assert {
        "FINITE_NUMBER_REQUIRED",
        "INITIAL_JOINT_NOT_FOUND",
        "INVALID_INITIAL_JOINT_STATE",
    } <= _codes(caught.value)


def test_backend_override_changes_variant_digest_and_provenance(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object", variants={"isaaclab": {}, "mujoco": {}})
    normal = component_world.compiler().compile_mapping(minimal_run)
    overridden = component_world.compiler().compile_mapping(minimal_run, backend_override="mujoco")
    assert normal.execution_plan.backend == "isaaclab"
    assert overridden.execution_plan.backend == "mujoco"
    assert normal.execution_plan.digest != overridden.execution_plan.digest
    assert overridden.explain("backend").origin["kind"] == "api_override"


def test_explicit_override_is_validated_and_explainable(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object")
    minimal_run["overrides"] = [{"path": "scenario.scene.objects.cube.scale", "value": [2, 2, 2]}]
    compiled = component_world.compiler().compile_mapping(minimal_run)
    assert thaw(compiled.effective)["scenario"]["scene"]["objects"]["cube"]["scale"] == [2.0, 2.0, 2.0]
    assert compiled.explain("scenario.scene.objects.cube.scale").origin["kind"] == "explicit_override"


def test_diff_only_reports_semantic_changes(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object")
    before = component_world.compiler().compile_mapping(minimal_run)
    changed = copy.deepcopy(minimal_run)
    changed["scenario"]["scene"]["objects"]["cube"]["scale"] = 2
    after = component_world.compiler().compile_mapping(changed)
    paths = {entry.path for entry in before.diff(after)}
    assert paths == {
        "scenario.scene.objects.cube.scale.0",
        "scenario.scene.objects.cube.scale.1",
        "scenario.scene.objects.cube.scale.2",
    }


def test_lock_round_trip_and_resource_tamper(component_world, minimal_run, tmp_path: Path) -> None:
    component_world.register("object://cube", "object", with_resource=True)
    run_path = tmp_path / "run.yaml"
    run_path.write_text(yaml.safe_dump(minimal_run, sort_keys=True), encoding="utf-8")
    compiler = component_world.compiler()
    compiled = compiler.compile_file(run_path)
    lock_path = compiled.write_lock(tmp_path / "run.lock")
    verification = compiler.verify_lock(lock_path)
    assert verification.valid
    assert verification.checked_resources == 1
    assert compiler.compile_locked(run_path, lock_path).execution_plan.digest == compiled.execution_plan.digest
    component_world.assets["object://cube"].write_bytes(b"tampered")
    verification = compiler.verify_lock(lock_path)
    assert not verification.valid
    assert any("resource digest mismatch" in problem for problem in verification.problems)
