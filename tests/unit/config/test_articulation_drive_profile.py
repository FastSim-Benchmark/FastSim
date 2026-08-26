from __future__ import annotations

import copy
import math
from pathlib import Path
from typing import Any

import pytest
import yaml

from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import FrozenDict, content_digest, thaw

_SCHEMA = "fastsim-articulation-drive-profile/1"


def _config_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"articulation_drive": {}},
        "additionalProperties": False,
    }


def _profile(backend: str, settings: dict[str, Any], *, joint: str = "joint1") -> dict[str, Any]:
    return {
        "schema": _SCHEMA,
        "backend": backend,
        "joints": {joint: settings},
    }


def _register(
    component_world,
    *,
    identity: str = "robot://drive-test",
    kind: str = "robot",
    backend: str = "mujoco",
    defaults: dict[str, Any] | None = None,
    config_schema: dict[str, Any] | None = None,
    semantics: dict[str, Any] | None = None,
    variants: dict[str, Any] | None = None,
) -> None:
    component_world.register(
        identity,
        kind,
        semantics=semantics or {"groups": {"arm": ["joint1", "joint2"]}, "joints": ["joint1", "joint2"]},
        config_schema=_config_schema() if config_schema is None else config_schema,
        variants=variants or {backend: {"defaults": defaults or {}}},
    )


def _run(
    *,
    backend: str,
    identity: str = "robot://drive-test",
    kind: str = "robot",
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    group = {"articulation": "articulations", "object": "objects", "robot": "robots"}[kind]
    entity: dict[str, Any] = {"use": identity}
    if params is not None:
        entity["params"] = params
    return {
        "schema": "fastsim/2",
        "name": "articulation-drive-test",
        "backend": backend,
        "scenario": {"scene": {group: {"target": entity}}},
    }


def _codes(error: ConfigCompileError) -> set[str]:
    return {item.code for item in error.diagnostics}


def _rehash_lock(lock: dict[str, Any]) -> None:
    scenario = lock["plan"]["scenario"]
    scenario["digest"] = content_digest(
        {
            "behavior": scenario["behavior"],
            "evaluation": scenario["evaluation"],
            "scene": scenario["scene"],
            "schema": scenario["schema"],
        }
    )
    plan_without_digest = copy.deepcopy(lock["plan"])
    plan_without_digest.pop("digest")
    lock["plan"]["digest"] = content_digest(plan_without_digest)
    lock["lock_digest"] = content_digest(
        {"plan": lock["plan"], "resource_locations": lock["resource_locations"]}
    )


@pytest.mark.parametrize(
    ("kind", "backend", "settings", "expected"),
    [
        (
            "robot",
            "mujoco",
            {"position_stiffness": 800, "position_damping": 24},
            {"position_damping": 24.0, "position_stiffness": 800.0},
        ),
        (
            "articulation",
            "pybullet",
            {"position_gain": 0.25},
            {"position_gain": 0.25},
        ),
        (
            "robot",
            "pybullet",
            {"position_gain": 0.4, "velocity_gain": 0.7},
            {"position_gain": 0.4, "velocity_gain": 0.7},
        ),
    ],
)
def test_valid_profile_is_canonical_in_effective_plan_and_lock(
    component_world,
    kind: str,
    backend: str,
    settings: dict[str, Any],
    expected: dict[str, float],
) -> None:
    identity = f"{'articulation' if kind == 'articulation' else 'robot'}://drive-test"
    _register(component_world, identity=identity, kind=kind, backend=backend)
    run = _run(
        backend=backend,
        identity=identity,
        kind=kind,
        params={"articulation_drive": _profile(backend, settings)},
    )

    compiled = component_world.compiler().compile_mapping(run)
    effective_entity = thaw(compiled.effective)["scenario"]["scene"][f"{kind}s"]["target"]
    plan_profile = compiled.execution_plan.entities[f"{kind}s.target"]["params"]["articulation_drive"]
    locked_profile = compiled.lock_dict()["plan"]["entities"][f"{kind}s.target"]["params"]["articulation_drive"]

    assert isinstance(plan_profile, FrozenDict)
    assert thaw(plan_profile) == {"backend": backend, "joints": {"joint1": expected}, "schema": _SCHEMA}
    assert effective_entity["params"]["articulation_drive"] == thaw(plan_profile)
    assert locked_profile == thaw(plan_profile)
    assert all(type(value) is float for value in expected.values())


def test_backend_variant_default_is_selected_without_run_level_tuning(component_world) -> None:
    mujoco = _profile("mujoco", {"position_stiffness": 800, "position_damping": 24})
    pybullet = _profile("pybullet", {"position_gain": 0.05, "velocity_gain": 0.4})
    _register(
        component_world,
        variants={
            "mujoco": {"defaults": {"params": {"articulation_drive": mujoco}}},
            "pybullet": {"defaults": {"params": {"articulation_drive": pybullet}}},
        },
    )

    mujoco_plan = component_world.compiler().compile_mapping(_run(backend="mujoco")).execution_plan
    pybullet_plan = component_world.compiler().compile_mapping(_run(backend="pybullet")).execution_plan

    assert mujoco_plan.components[0].variant == "mujoco"
    assert pybullet_plan.components[0].variant == "pybullet"
    assert mujoco_plan.entities["robots.target"]["params"]["articulation_drive"]["backend"] == "mujoco"
    assert pybullet_plan.entities["robots.target"]["params"]["articulation_drive"]["backend"] == "pybullet"
    assert mujoco_plan.digest != pybullet_plan.digest


def test_run_values_and_explicit_override_merge_over_variant_profile_with_explain(component_world) -> None:
    defaults = {
        "params": {
            "articulation_drive": _profile(
                "mujoco",
                {"position_stiffness": 800, "position_damping": 24},
            )
        }
    }
    _register(component_world, defaults=defaults)
    run = _run(
        backend="mujoco",
        params={"articulation_drive": {"joints": {"joint1": {"position_stiffness": 900}}}},
    )
    override_path = (
        "scenario.scene.robots.target.params.articulation_drive.joints.joint1.position_stiffness"
    )
    run["overrides"] = [{"path": override_path, "value": 950}]

    compiled = component_world.compiler().compile_mapping(run)
    profile = compiled.execution_plan.entities["robots.target"]["params"]["articulation_drive"]

    assert profile["joints"]["joint1"] == FrozenDict(
        {"position_damping": 24.0, "position_stiffness": 950.0}
    )
    assert compiled.explain(override_path).origin["kind"] == "explicit_override"
    damping = "scenario.scene.robots.target.params.articulation_drive.joints.joint1.position_damping"
    assert compiled.explain(damping).origin["kind"] == "component_default"


def test_additional_properties_does_not_replace_explicit_schema_declaration(component_world) -> None:
    _register(
        component_world,
        config_schema={"type": "object", "additionalProperties": True},
    )
    run = _run(
        backend="mujoco",
        params={
            "articulation_drive": _profile(
                "mujoco",
                {"position_stiffness": 800, "position_damping": 24},
            )
        },
    )

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)

    diagnostic = next(
        item for item in caught.value.diagnostics if item.code == "ARTICULATION_DRIVE_SCHEMA_DECLARATION_REQUIRED"
    )
    assert diagnostic.path == "scenario.scene.robots.target.params.articulation_drive"


def test_rigid_entity_profile_is_rejected_even_when_its_schema_declares_the_field(component_world) -> None:
    _register(
        component_world,
        identity="object://drive-test",
        kind="object",
        backend="pybullet",
        semantics={},
    )
    run = _run(
        backend="pybullet",
        identity="object://drive-test",
        kind="object",
        params={"articulation_drive": _profile("pybullet", {"position_gain": 0.5})},
    )

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)

    assert "ARTICULATION_DRIVE_ENTITY_KIND_REQUIRED" in _codes(caught.value)


@pytest.mark.parametrize(
    ("profile", "backend", "code", "path_suffix"),
    [
        (
            {**_profile("mujoco", {"position_stiffness": 800, "position_damping": 24}), "extra": True},
            "mujoco",
            "UNKNOWN_ARTICULATION_DRIVE_FIELD",
            ".extra",
        ),
        (
            {**_profile("mujoco", {"position_stiffness": 800, "position_damping": 24}), "schema": "unknown"},
            "mujoco",
            "UNSUPPORTED_ARTICULATION_DRIVE_SCHEMA",
            ".schema",
        ),
        (
            _profile("pybullet", {"position_gain": 0.5}),
            "mujoco",
            "ARTICULATION_DRIVE_BACKEND_MISMATCH",
            ".backend",
        ),
        (
            _profile("isaaclab", {"position_gain": 0.5}),
            "isaaclab",
            "UNSUPPORTED_ARTICULATION_DRIVE_BACKEND",
            ".backend",
        ),
        (
            {"schema": _SCHEMA, "backend": "mujoco", "joints": {}},
            "mujoco",
            "ARTICULATION_DRIVE_JOINTS_REQUIRED",
            ".joints",
        ),
    ],
)
def test_root_profile_failures_have_specific_diagnostics(
    component_world,
    profile: dict[str, Any],
    backend: str,
    code: str,
    path_suffix: str,
) -> None:
    _register(component_world, backend=backend)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(
            _run(backend=backend, params={"articulation_drive": profile})
        )

    diagnostic = next(item for item in caught.value.diagnostics if item.code == code)
    assert diagnostic.path.endswith(path_suffix)


def test_wildcard_variant_cannot_carry_backend_specific_profile(component_world) -> None:
    profile = _profile("mujoco", {"position_stiffness": 800, "position_damping": 24})
    _register(
        component_world,
        variants={"*": {"defaults": {"params": {"articulation_drive": profile}}}},
    )

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run(backend="mujoco"))

    assert "ARTICULATION_DRIVE_VARIANT_BACKEND_MISMATCH" in _codes(caught.value)


def test_profile_joints_use_selected_variant_stable_joint_declaration(component_world) -> None:
    profile = _profile(
        "mujoco",
        {"position_stiffness": 800, "position_damping": 24},
        joint="native_joint",
    )
    _register(
        component_world,
        semantics={"groups": {"arm": ["joint1"]}, "joints": ["joint1"]},
        variants={
            "mujoco": {
                "defaults": {"params": {"articulation_drive": profile}},
                "semantics": {"groups": {"arm": ["native_joint"]}, "joints": ["native_joint"]},
            }
        },
    )

    compiled = component_world.compiler().compile_mapping(_run(backend="mujoco"))

    joints = compiled.execution_plan.entities["robots.target"]["params"]["articulation_drive"]["joints"]
    assert tuple(joints) == ("native_joint",)


def test_undeclared_profile_joint_is_rejected(component_world) -> None:
    _register(component_world)
    profile = _profile(
        "mujoco",
        {"position_stiffness": 800, "position_damping": 24},
        joint="missing",
    )

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(
            _run(backend="mujoco", params={"articulation_drive": profile})
        )

    diagnostic = next(item for item in caught.value.diagnostics if item.code == "ARTICULATION_DRIVE_JOINT_NOT_FOUND")
    assert diagnostic.path.endswith(".joints.missing")
    assert diagnostic.suggestions == ("joint1", "joint2")


@pytest.mark.parametrize(
    ("backend", "settings", "code", "path_suffix"),
    [
        ("mujoco", {"position_stiffness": 800}, "ARTICULATION_DRIVE_SETTING_REQUIRED", ".position_damping"),
        (
            "mujoco",
            {"position_stiffness": 800, "position_damping": 24, "position_gain": 0.5},
            "UNKNOWN_ARTICULATION_DRIVE_SETTING",
            ".position_gain",
        ),
        (
            "mujoco",
            {"position_stiffness": -1, "position_damping": 24},
            "ARTICULATION_DRIVE_NONNEGATIVE_REQUIRED",
            ".position_stiffness",
        ),
        (
            "mujoco",
            {"position_stiffness": True, "position_damping": 24},
            "ARTICULATION_DRIVE_FINITE_NUMBER_REQUIRED",
            ".position_stiffness",
        ),
        (
            "pybullet",
            {"position_gain": 1.01},
            "ARTICULATION_DRIVE_GAIN_OUT_OF_RANGE",
            ".position_gain",
        ),
        (
            "pybullet",
            {"position_gain": 0.5, "velocity_gain": False},
            "ARTICULATION_DRIVE_FINITE_NUMBER_REQUIRED",
            ".velocity_gain",
        ),
        (
            "pybullet",
            {"position_gain": 0.5, "position_stiffness": 800},
            "UNKNOWN_ARTICULATION_DRIVE_SETTING",
            ".position_stiffness",
        ),
    ],
)
def test_backend_setting_contract_is_exact(
    component_world,
    backend: str,
    settings: dict[str, Any],
    code: str,
    path_suffix: str,
) -> None:
    _register(component_world, backend=backend)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(
            _run(backend=backend, params={"articulation_drive": _profile(backend, settings)})
        )

    diagnostic = next(item for item in caught.value.diagnostics if item.code == code)
    assert diagnostic.path.endswith(path_suffix)


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_non_finite_profile_values_fail_at_portable_compile_ingress(component_world, value: float) -> None:
    _register(component_world)
    profile = _profile("mujoco", {"position_stiffness": value, "position_damping": 24})

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(
            _run(backend="mujoco", params={"articulation_drive": profile})
        )

    assert "FINITE_NUMBER_REQUIRED" in _codes(caught.value)


def test_profile_lock_round_trip_and_rehashed_backend_tamper(component_world, tmp_path: Path) -> None:
    profile = _profile("mujoco", {"position_stiffness": 800, "position_damping": 24})
    _register(component_world, defaults={"params": {"articulation_drive": profile}})
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(_run(backend="mujoco"), source="drive-run.yaml")
    clean_path = compiled.write_lock(tmp_path / "drive.lock.yaml")

    assert compiler.verify_lock(clean_path).valid
    lock = compiled.lock_dict()
    for entity in (
        lock["plan"]["scenario"]["scene"]["robots"]["target"],
        lock["plan"]["entities"]["robots.target"],
    ):
        entity["params"]["articulation_drive"]["backend"] = "pybullet"
    _rehash_lock(lock)
    tampered_path = tmp_path / "drive-tampered.lock.yaml"
    tampered_path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")

    verification = compiler.verify_lock(tampered_path)

    assert not verification.valid
    assert any("ARTICULATION_DRIVE_BACKEND_MISMATCH" in problem for problem in verification.problems)


def test_rehashed_lock_rejects_integral_spelling_of_canonical_float(component_world, tmp_path: Path) -> None:
    profile = _profile("mujoco", {"position_stiffness": 800, "position_damping": 24})
    _register(component_world, defaults={"params": {"articulation_drive": profile}})
    compiler = component_world.compiler()
    lock = compiler.compile_mapping(_run(backend="mujoco"), source="drive-run.yaml").lock_dict()
    for entity in (
        lock["plan"]["scenario"]["scene"]["robots"]["target"],
        lock["plan"]["entities"]["robots.target"],
    ):
        settings = entity["params"]["articulation_drive"]["joints"]["joint1"]
        assert type(settings["position_stiffness"]) is float
        settings["position_stiffness"] = 800
    _rehash_lock(lock)
    tampered_path = tmp_path / "drive-integer-tampered.lock.yaml"
    tampered_path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")

    verification = compiler.verify_lock(tampered_path)

    assert not verification.valid
    assert any("floating-point setting values" in problem for problem in verification.problems)


def test_rehashed_lock_reapplies_component_config_schema_to_entity_params(component_world, tmp_path: Path) -> None:
    profile = _profile("mujoco", {"position_stiffness": 80, "position_damping": 24})
    config_schema = {
        "type": "object",
        "properties": {
            "articulation_drive": {
                "type": "object",
                "properties": {
                    "joints": {
                        "type": "object",
                        "additionalProperties": {
                            "type": "object",
                            "properties": {
                                "position_stiffness": {"type": "number", "maximum": 100},
                            },
                            "additionalProperties": True,
                        },
                    },
                },
                "additionalProperties": True,
            },
        },
        "additionalProperties": False,
    }
    _register(
        component_world,
        defaults={"params": {"articulation_drive": profile}},
        config_schema=config_schema,
    )
    compiler = component_world.compiler()
    lock = compiler.compile_mapping(_run(backend="mujoco"), source="drive-run.yaml").lock_dict()
    for entity in (
        lock["plan"]["scenario"]["scene"]["robots"]["target"],
        lock["plan"]["entities"]["robots.target"],
    ):
        settings = entity["params"]["articulation_drive"]["joints"]["joint1"]
        settings["position_stiffness"] = 800.0
    _rehash_lock(lock)
    tampered_path = tmp_path / "drive-schema-tampered.lock.yaml"
    tampered_path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")

    verification = compiler.verify_lock(tampered_path)

    assert not verification.valid
    assert any("CONFIG_ABOVE_MAXIMUM" in problem for problem in verification.problems)


def test_omitted_profile_does_not_materialize_or_change_ordinary_entity_shape(component_world) -> None:
    _register(component_world)
    compiler = component_world.compiler()
    first = compiler.compile_mapping(_run(backend="mujoco"))
    second = compiler.compile_mapping(_run(backend="mujoco"))

    assert first.execution_plan.entities["robots.target"]["params"] == FrozenDict()
    assert first.execution_plan.digest == second.execution_plan.digest
    assert "articulation_drive" not in first.lock_dict()["plan"]["entities"]["robots.target"]["params"]
