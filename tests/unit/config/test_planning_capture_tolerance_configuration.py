from __future__ import annotations

import pytest
import yaml

from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import content_digest, thaw

_PARAM = "planning_capture_tolerances"


def _register(world, *, defaults=None, kind="robot", semantics=None, schema=None):
    world.register(
        f"{kind}://capture-test",
        kind,
        defaults=defaults or {},
        config_schema=schema or {"type": "object", "properties": {_PARAM: {}}, "additionalProperties": False},
        semantics=semantics
        if semantics is not None
        else {
            "joints": ["hinge", "slide"],
            "joint_units": {"hinge": "rad", "slide": "m"},
        },
        variants={"*": {}},
    )


def _run(profile=None, *, backend="isaaclab", kind="robot", omit=False):
    entity = {"use": f"{kind}://capture-test"}
    if not omit:
        entity["params"] = {_PARAM: profile}
    return {
        "schema": "fastsim/2",
        "name": "capture-test",
        "backend": backend,
        "scenario": {"scene": {f"{kind}s": {"target": entity}}},
    }


def _profile(compiled):
    return thaw(compiled.execution_plan.entities)["robots.target"]["params"][_PARAM]


@pytest.mark.parametrize("backend", ["isaaclab", "mujoco", "pybullet"])
def test_component_defaults_instance_overrides_and_file_lock_roundtrip(component_world, tmp_path, backend):
    _register(
        component_world,
        defaults={
            "params": {
                _PARAM: {
                    "angular_rad": 0.005236,
                    "joints": {"hinge": {"angular_rad": 0.004}},
                }
            }
        },
    )
    run = _run({"linear_m": 0, "joints": {"slide": {"linear_m": 0.0005}}}, backend=backend)
    path = tmp_path / "run.yaml"
    path.write_text(yaml.safe_dump(run))
    compiler = component_world.compiler()
    compiled = compiler.compile_file(path)
    expected = {
        "angular_rad": 0.005236,
        "linear_m": 0.0,
        "joints": {"hinge": {"angular_rad": 0.004}, "slide": {"linear_m": 0.0005}},
    }
    assert _profile(compiled) == expected
    assert type(_profile(compiled)["linear_m"]) is float
    assert thaw(compiled.effective)["scenario"]["scene"]["robots"]["target"]["params"][_PARAM] == expected
    lock_path = compiled.write_lock(tmp_path / "run.lock.yaml")
    assert compiler.verify_lock(lock_path).valid
    assert _profile(compiler.compile_locked(path, lock_path)) == expected


def test_profile_empty_uses_explicit_defaults_but_absence_leaves_plan_unchanged(component_world):
    _register(component_world)
    compiler = component_world.compiler()
    absent = compiler.compile_mapping(_run(omit=True))
    assert _PARAM not in absent.execution_plan.entities["robots.target"]["params"]
    assert _profile(compiler.compile_mapping(_run({}))) == {"angular_rad": 0.001, "linear_m": 0.001, "joints": {}}


def test_named_joint_override_beats_inherited_joint_setting(component_world):
    _register(
        component_world,
        defaults={"params": {_PARAM: {"angular_rad": 0.005236, "joints": {"hinge": {"angular_rad": 0.004}}}}},
    )
    profile = _profile(component_world.compiler().compile_mapping(_run({"joints": {"hinge": {"angular_rad": 0}}})))
    assert profile["angular_rad"] == 0.005236
    assert profile["joints"]["hinge"]["angular_rad"] == 0.0


@pytest.mark.parametrize(
    "profile",
    [
        None,
        False,
        [],
        {"unknown": 1},
        {"angular_rad": -1},
        {"angular_rad": True},
        {"linear_m": ".001"},
        {"linear_m": float("nan")},
        {"angular_rad": float("inf")},
        {"joints": None},
        {"joints": []},
        {"joints": {"hinge": None}},
        {"joints": {"hinge": {}}},
        {"joints": {"hinge": {"angular_rad": 0.01, "linear_m": 0.001}}},
        {"joints": {"unknown": {"angular_rad": 0.01}}},
        {"joints": {"hinge": {"linear_m": 0.001}}},
        {"joints": {"slide": {"angular_rad": 0.001}}},
        {"joints": {"hinge": {"angular_rad": False}}},
        {"joints": {"hinge": {"angular_rad": -0.001}}},
    ],
)
def test_invalid_profiles_fail_compile(component_world, profile):
    _register(component_world)
    with pytest.raises(ConfigCompileError):
        component_world.compiler().compile_mapping(_run(profile))


@pytest.mark.parametrize("kind", ["object", "articulation"])
def test_profile_limited_to_robots(component_world, kind):
    _register(component_world, kind=kind, semantics={} if kind == "object" else None)
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run({}, kind=kind))
    assert any(item.code == "PLANNING_CAPTURE_TOLERANCES_ROBOT_REQUIRED" for item in caught.value.diagnostics)


def test_schema_declaration_required(component_world):
    _register(component_world, schema={"type": "object", "additionalProperties": True})
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run({}))
    assert any(
        item.code == "PLANNING_CAPTURE_TOLERANCES_SCHEMA_DECLARATION_REQUIRED" for item in caught.value.diagnostics
    )


def test_joint_declarations_required_and_missing_units_deferred_to_catalog(component_world):
    _register(component_world, semantics={})
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run({}))
    assert any(
        item.code == "PLANNING_CAPTURE_TOLERANCES_JOINT_DECLARATION_REQUIRED" for item in caught.value.diagnostics
    )


def test_absent_semantic_units_deferred_to_typed_catalog(component_world):
    _register(component_world, semantics={"joints": ["hinge", "slide"]})
    compiled = component_world.compiler().compile_mapping(_run({"joints": {"slide": {"linear_m": 0.001}}}))
    assert _profile(compiled)["joints"]["slide"] == {"linear_m": 0.001}


@pytest.mark.parametrize("mutation", ["integral", "missing_default", "wrong_unit", "unknown_name", "negative"])
def test_rehashed_lock_revalidates_typed_policy(component_world, tmp_path, mutation):
    _register(component_world)
    compiler = component_world.compiler()
    lock = compiler.compile_mapping(_run({"angular_rad": 0.005236})).lock_dict()
    for entity in (lock["plan"]["entities"]["robots.target"], lock["plan"]["scenario"]["scene"]["robots"]["target"]):
        profile = entity["params"][_PARAM]
        if mutation == "integral":
            profile["linear_m"] = 0
        elif mutation == "missing_default":
            profile.pop("linear_m")
        elif mutation == "wrong_unit":
            profile["joints"]["slide"] = {"angular_rad": 0.001}
        elif mutation == "unknown_name":
            profile["joints"]["missing"] = {"angular_rad": 0.001}
        else:
            profile["angular_rad"] = -0.01
    scenario = lock["plan"]["scenario"]
    scenario["digest"] = content_digest({key: scenario[key] for key in ("behavior", "evaluation", "scene", "schema")})
    lock["plan"]["digest"] = content_digest({key: value for key, value in lock["plan"].items() if key != "digest"})
    lock["lock_digest"] = content_digest({"plan": lock["plan"], "resource_locations": lock["resource_locations"]})
    path = tmp_path / "tampered.lock.yaml"
    path.write_text(yaml.safe_dump(lock))
    verified = compiler.verify_lock(path)
    assert not verified.valid
    assert any(_PARAM in problem for problem in verified.problems)


def test_parameter_scoped_per_robot_instance(component_world):
    _register(component_world)
    run = _run({"angular_rad": 0.005236})
    run["scenario"]["scene"]["robots"]["other"] = {"use": "robot://capture-test"}
    compiled = component_world.compiler().compile_mapping(run)
    assert _profile(compiled)["angular_rad"] == 0.005236
    assert _PARAM not in compiled.execution_plan.entities["robots.other"]["params"]


@pytest.mark.parametrize(
    "units", [None, [], {"hinge": "rad"}, {"hinge": [], "slide": "m"}, {"hinge": "deg", "slide": "m"}]
)
def test_malformed_declared_units_rejected(component_world, units):
    _register(component_world, semantics={"joints": ["hinge", "slide"], "joint_units": units})
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run({"joints": {"hinge": {"angular_rad": 0.001}}}))
    assert any(item.code == "PLANNING_CAPTURE_TOLERANCES_JOINT_UNITS_INVALID" for item in caught.value.diagnostics)
