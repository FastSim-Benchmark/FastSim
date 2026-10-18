from __future__ import annotations

import copy
import math
from pathlib import Path

import pytest
import yaml

from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import FrozenDict, content_digest, thaw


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
        "launch_profile": "headless",
        "physics_hz": 60.0,
        "physics_profile": "balanced",
        "rate_policy": "exact",
        "seed": 0,
        "sensor_hz": {},
    }

    assert thaw(compiled.effective)["runtime"] == expected
    assert thaw(compiled.execution_plan.runtime) == expected
    assert compiled.lock_dict()["plan"]["runtime"] == expected


@pytest.mark.parametrize("physics_profile", ["balanced", "accurate"])
def test_physics_profile_is_canonical_in_effective_plan_lock_and_materialization(
    component_world, minimal_run, physics_profile: str
) -> None:
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"physics_profile": physics_profile}

    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(minimal_run)
    materialized = compiler.materialize_mapping(minimal_run)

    assert thaw(compiled.effective)["runtime"]["physics_profile"] == physics_profile
    assert compiled.execution_plan.runtime["physics_profile"] == physics_profile
    assert compiled.lock_dict()["plan"]["runtime"]["physics_profile"] == physics_profile
    assert materialized["runtime"]["physics_profile"] == physics_profile
    assert compiled.explain("runtime.physics_profile").origin["kind"] == "authoring"


@pytest.mark.parametrize("physics_profile", [True, 1, None, "ACCURATE", "fast", "unknown"])
def test_invalid_physics_profiles_fail_during_compilation(
    component_world, minimal_run, physics_profile: object
) -> None:
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"physics_profile": physics_profile}

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(minimal_run)

    assert _codes(caught.value) == {"INVALID_PHYSICS_PROFILE"}
    assert caught.value.diagnostics[0].path == "runtime.physics_profile"


def test_physics_substeps_is_canonical_in_effective_plan_lock_and_materialization(
    component_world, minimal_run
) -> None:
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"physics_substeps": 4}

    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(minimal_run)
    materialized = compiler.materialize_mapping(minimal_run)

    assert thaw(compiled.effective)["runtime"]["physics_substeps"] == 4
    assert compiled.execution_plan.runtime["physics_substeps"] == 4
    assert compiled.lock_dict()["plan"]["runtime"]["physics_substeps"] == 4
    assert materialized["runtime"]["physics_substeps"] == 4
    assert compiled.explain("runtime.physics_substeps").origin["kind"] == "authoring"


@pytest.mark.parametrize("physics_substeps", [True, False, 0, -1, 1.0, "4", None, 65])
def test_invalid_physics_substeps_fail_during_compilation(
    component_world, minimal_run, physics_substeps: object
) -> None:
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"physics_substeps": physics_substeps}

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(minimal_run)

    assert _codes(caught.value) == {"INVALID_PHYSICS_SUBSTEPS"}
    assert caught.value.diagnostics[0].path == "runtime.physics_substeps"


@pytest.mark.parametrize("backend", ["genesis", "mujoco", "pybullet"])
def test_explicit_physics_substeps_rejects_unsupported_backends(component_world, minimal_run, backend: str) -> None:
    component_world.register("object://cube", "object")
    minimal_run["backend"] = backend
    minimal_run["runtime"] = {"physics_substeps": 4}

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(minimal_run)

    assert _codes(caught.value) == {"UNSUPPORTED_PHYSICS_SUBSTEPS_BACKEND"}
    assert caught.value.diagnostics[0].path == "runtime.physics_substeps"


@pytest.mark.parametrize("launch_profile", ["visible", "headless", "headless-physics"])
def test_launch_profile_is_canonical_in_effective_plan_lock_and_materialization(
    component_world, minimal_run, launch_profile: str
) -> None:
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"launch_profile": launch_profile}

    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(minimal_run)
    materialized = compiler.materialize_mapping(minimal_run)

    assert thaw(compiled.effective)["runtime"]["launch_profile"] == launch_profile
    assert compiled.execution_plan.runtime["launch_profile"] == launch_profile
    assert compiled.lock_dict()["plan"]["runtime"]["launch_profile"] == launch_profile
    assert materialized["runtime"]["launch_profile"] == launch_profile
    assert compiled.explain("runtime.launch_profile").origin["kind"] == "authoring"


@pytest.mark.parametrize("launch_profile", [True, 1, None, "HEADLESS", "headless_physics", "unknown"])
def test_invalid_launch_profiles_fail_during_compilation(component_world, minimal_run, launch_profile: object) -> None:
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"launch_profile": launch_profile}

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(minimal_run)

    assert _codes(caught.value) == {"INVALID_LAUNCH_PROFILE"}
    assert caught.value.diagnostics[0].path == "runtime.launch_profile"


def test_launch_profile_override_wins_and_has_explicit_provenance(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"launch_profile": "visible"}
    minimal_run["overrides"] = [{"path": "runtime.launch_profile", "value": "headless"}]

    compiler = component_world.compiler()
    authored = compiler.compile_mapping(minimal_run)
    overridden = compiler.compile_mapping(minimal_run, launch_profile_override="headless-physics")

    assert overridden.execution_plan.runtime["launch_profile"] == "headless-physics"
    assert authored.execution_plan.runtime["launch_profile"] == "headless"
    assert authored.execution_plan.digest != overridden.execution_plan.digest
    assert authored.execution_plan.authoring_sha256 == overridden.execution_plan.authoring_sha256
    assert overridden.explain("runtime.launch_profile").origin == FrozenDict(
        {
            "kind": "api_override",
            "source": "launch_profile_override",
            "value": "headless-physics",
        }
    )


def test_invalid_launch_profile_override_is_bounded_and_typed(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object")

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(minimal_run, launch_profile_override="not-a-profile")

    assert _codes(caught.value) == {"INVALID_LAUNCH_PROFILE"}
    assert caught.value.diagnostics[0].path == "runtime.launch_profile"


@pytest.mark.parametrize("physics_hz", [60, 120, 240])
def test_explicit_physics_rates_remain_supported(component_world, minimal_run, physics_hz: int) -> None:
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"physics_hz": physics_hz, "control_hz": 30}

    compiled = component_world.compiler().compile_mapping(minimal_run)

    assert compiled.execution_plan.runtime["physics_hz"] == float(physics_hz)
    assert compiled.execution_plan.runtime["control_hz"] == 30.0


def test_physics_activation_is_optional_and_canonical(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {
        "physics_hz": 60,
        "physics_activation": {"mode": "proximity", "radius_m": 2.5, "update_hz": 5},
    }

    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(minimal_run)
    expected = {
        "hysteresis_m": 0.75,
        "mode": "proximity",
        "radius_m": 2.5,
        "update_hz": 5.0,
    }

    assert thaw(compiled.execution_plan.runtime)["physics_activation"] == expected
    assert compiled.lock_dict()["plan"]["runtime"]["physics_activation"] == expected


@pytest.mark.parametrize(
    ("value", "code", "path"),
    [
        ("near", "MAPPING_REQUIRED", "runtime.physics_activation"),
        ({"mode": "automatic"}, "INVALID_PHYSICS_ACTIVATION_MODE", "runtime.physics_activation.mode"),
        ({"mode": "proximity", "radius_m": 0}, "POSITIVE_NUMBER_REQUIRED", "runtime.physics_activation.radius_m"),
        (
            {"mode": "proximity", "update_hz": 120},
            "PHYSICS_ACTIVATION_RATE_EXCEEDS_PHYSICS_RATE",
            "runtime.physics_activation.update_hz",
        ),
        (
            {"mode": "proximity", "update_hz": 7},
            "INEXACT_PHYSICS_ACTIVATION_RATE",
            "runtime.physics_activation.update_hz",
        ),
    ],
)
def test_invalid_physics_activation_fails_during_compilation(
    component_world,
    minimal_run,
    value: object,
    code: str,
    path: str,
) -> None:
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"physics_activation": value}

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(minimal_run)

    assert code in _codes(caught.value)
    assert any(item.code == code and item.path == path for item in caught.value.diagnostics)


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


@pytest.mark.parametrize("authored, expected", [(None, True), (True, True), (False, False)])
def test_environment_static_is_defaulted_and_preserved_across_plan_lock_and_materialization(
    component_world, minimal_run, authored: bool | None, expected: bool
) -> None:
    component_world.register("scene://room", "environment", with_resource=True)
    environment = {"use": "scene://room"}
    if authored is not None:
        environment["static"] = authored
    minimal_run["scenario"]["scene"] = {"environment": environment}

    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(minimal_run)

    assert compiled.execution_plan.entities["environment"]["static"] is expected
    assert thaw(compiled.effective)["scenario"]["scene"]["environment"]["static"] is expected
    assert compiled.lock_dict()["plan"]["entities"]["environment"]["static"] is expected
    assert compiler.materialize_mapping(minimal_run)["scenario"]["scene"]["environment"]["static"] is expected


@pytest.mark.parametrize("value", [None, 0, 1, "true", [], {}])
def test_environment_static_requires_a_boolean(component_world, minimal_run, value: object) -> None:
    component_world.register("scene://room", "environment")
    minimal_run["scenario"]["scene"] = {
        "environment": {"use": "scene://room", "static": value}
    }

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(minimal_run)

    assert "BOOLEAN_REQUIRED" in _codes(caught.value)
    assert any(item.path == "scenario.scene.environment.static" for item in caught.value.diagnostics)


def test_static_is_rejected_on_non_environment_entities(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object")
    minimal_run["scenario"]["scene"]["objects"]["cube"]["static"] = True

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(minimal_run)

    assert "ENVIRONMENT_STATIC_ONLY" in _codes(caught.value)


def test_quaternion_normalization_has_cross_python_exact_golden(component_world) -> None:
    component_world.register("sensor://camera", "sensor")
    authored_quaternion = [0.4541073171, -0.4477943150, -0.5408150676, 0.5484394758]
    compiled = component_world.compiler().compile_mapping(
        {
            "schema": "fastsim/2",
            "name": "stable-quaternion",
            "backend": "isaaclab",
            "scenario": {
                "scene": {
                    "sensors": {
                        "camera": {
                            "use": "sensor://camera",
                            "pose": {
                                "xyz_m": [6.8, 3.5, 1.55],
                                "quat_xyzw": authored_quaternion,
                            },
                        }
                    }
                }
            },
        }
    )

    # Sequential accumulation reproduces the Python 3.11 ``sum(float)`` path
    # that produced a different last bit from Python 3.12's improved sum.
    sequential_squared_norm = 0.0
    for item in authored_quaternion:
        sequential_squared_norm += item * item
    sequential_norm = math.sqrt(sequential_squared_norm)
    sequential_result = [item / sequential_norm for item in authored_quaternion]
    assert sequential_result == [
        0.45410731711156826,
        -0.44779431501140743,
        -0.5408150676137771,
        0.5484394758139713,
    ]

    stable_golden = [
        0.4541073171115683,
        -0.4477943150114075,
        -0.5408150676137772,
        0.5484394758139713,
    ]
    effective_pose = thaw(compiled.effective)["scenario"]["scene"]["sensors"]["camera"]["pose"]
    locked_pose = compiled.lock_dict()["plan"]["scenario"]["scene"]["sensors"]["camera"]["pose"]
    assert effective_pose["quat_xyzw"] == stable_golden
    assert locked_pose["quat_xyzw"] == stable_golden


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


def test_lock_rejects_rehashed_invalid_physics_substeps(component_world, minimal_run, tmp_path: Path) -> None:
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"physics_substeps": 4}
    compiler = component_world.compiler()
    lock = compiler.compile_mapping(minimal_run).lock_dict()
    lock["plan"]["runtime"]["physics_substeps"] = 0
    plan_without_digest = copy.deepcopy(lock["plan"])
    plan_without_digest.pop("digest")
    lock["plan"]["digest"] = content_digest(plan_without_digest)
    lock["lock_digest"] = content_digest(
        {"plan": lock["plan"], "resource_locations": lock["resource_locations"]}
    )
    lock_path = tmp_path / "invalid-substeps.lock.yaml"
    lock_path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")

    verification = compiler.verify_lock(lock_path)

    assert not verification.valid
    assert any("physics_substeps" in problem for problem in verification.problems)


def test_launch_profile_override_is_forbidden_for_locked_run(component_world, minimal_run, tmp_path: Path) -> None:
    component_world.register("object://cube", "object", with_resource=True)
    run_path = tmp_path / "run.yaml"
    run_path.write_text(yaml.safe_dump(minimal_run, sort_keys=True), encoding="utf-8")
    compiler = component_world.compiler()
    lock_path = compiler.compile_file(run_path).write_lock(tmp_path / "run.lock")

    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_locked(run_path, lock_path, launch_profile_override="visible")

    assert _codes(caught.value) == {"LOCK_LAUNCH_PROFILE_OVERRIDE_FORBIDDEN"}
    assert caught.value.diagnostics[0].path == "runtime.launch_profile"


def test_lock_without_launch_profile_requires_regeneration(component_world, minimal_run, tmp_path: Path) -> None:
    component_world.register("object://cube", "object", with_resource=True)
    compiler = component_world.compiler()
    lock = compiler.compile_mapping(minimal_run).lock_dict()
    del lock["plan"]["runtime"]["launch_profile"]
    lock_path = tmp_path / "legacy.lock"
    lock_path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")

    verification = compiler.verify_lock(lock_path)

    assert not verification.valid
    assert any("lock.plan.runtime" in problem for problem in verification.problems)


def test_lock_without_physics_profile_remains_a_valid_historical_artifact(
    component_world, minimal_run, tmp_path: Path
) -> None:
    component_world.register("object://cube", "object", with_resource=True)
    compiler = component_world.compiler()
    lock = compiler.compile_mapping(minimal_run).lock_dict()
    del lock["plan"]["runtime"]["physics_profile"]
    plan_without_digest = copy.deepcopy(lock["plan"])
    plan_without_digest.pop("digest")
    lock["plan"]["digest"] = content_digest(plan_without_digest)
    lock["lock_digest"] = content_digest(
        {"plan": lock["plan"], "resource_locations": lock["resource_locations"]}
    )
    lock_path = tmp_path / "pre-physics-profile.lock.yaml"
    lock_path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")

    verification = compiler.verify_lock(lock_path)

    assert verification.valid
    assert verification.problems == ()


def test_launch_profile_api_override_lock_round_trip_is_verifiable(
    component_world, minimal_run, tmp_path: Path
) -> None:
    component_world.register("object://cube", "object")
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(minimal_run, launch_profile_override="headless-physics")

    lock_path = compiled.write_lock(tmp_path / "launch-profile.lock.yaml")
    verification = compiler.verify_lock(lock_path)

    assert verification.valid
    assert verification.problems == ()
    assert compiled.lock_dict()["plan"]["provenance"]["runtime.launch_profile"] == {
        "kind": "api_override",
        "source": "launch_profile_override",
        "value": "headless-physics",
    }


@pytest.mark.parametrize(
    ("field", "forged"),
    [("source", "backend_override"), ("value", "visible")],
)
def test_launch_profile_api_override_lock_rejects_forged_provenance(
    component_world, minimal_run, tmp_path: Path, field: str, forged: str
) -> None:
    component_world.register("object://cube", "object")
    compiler = component_world.compiler()
    lock = compiler.compile_mapping(
        minimal_run,
        launch_profile_override="headless-physics",
    ).lock_dict()
    lock["plan"]["provenance"]["runtime.launch_profile"][field] = forged
    plan_without_digest = copy.deepcopy(lock["plan"])
    plan_without_digest.pop("digest")
    lock["plan"]["digest"] = content_digest(plan_without_digest)
    lock["lock_digest"] = content_digest({"plan": lock["plan"], "resource_locations": lock["resource_locations"]})
    lock_path = tmp_path / f"forged-launch-profile-{field}.lock.yaml"
    lock_path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")

    verification = compiler.verify_lock(lock_path)

    assert not verification.valid
    assert any("must describe its locked API override" in problem for problem in verification.problems)
