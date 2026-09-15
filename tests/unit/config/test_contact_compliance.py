from __future__ import annotations

import pytest
import yaml

from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import content_digest, thaw


def _register(world, *, defaults=None, kind="object", schema=None):
    world.register(
        f"{kind}://compliant",
        kind,
        defaults=defaults or {},
        config_schema=schema
        or {
            "type": "object",
            "properties": {"contact_compliance": {}},
            "additionalProperties": False,
        },
        variants={"*": {}},
    )


def _run(profile=None, *, backend="isaaclab", kind="object", omit=False):
    entity = {"use": f"{kind}://compliant"}
    if not omit:
        entity["params"] = {"contact_compliance": profile}
    return {
        "schema": "fastsim/2",
        "name": "contact-test",
        "backend": backend,
        "scenario": {"scene": {f"{kind}s": {"target": entity}}},
    }


def test_compile_canonical_effective_lock_roundtrip_and_inherited_override(component_world, tmp_path):
    _register(component_world, defaults={"params": {"contact_compliance": {"stiffness_n_m": 1000, "damping_n_s_m": 2}}})
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(_run({"stiffness_n_m": 2000}))
    expected = {
        "stiffness_n_m": 2000.0,
        "damping_n_s_m": 2.0,
        "stiffness_combine_mode": "max",
        "damping_combine_mode": "max",
    }
    assert thaw(compiled.execution_plan.entities)["objects.target"]["params"]["contact_compliance"] == expected
    assert compiled.lock_dict()["plan"]["entities"]["objects.target"]["params"]["contact_compliance"] == expected
    assert (
        thaw(compiled.effective)["scenario"]["scene"]["objects"]["target"]["params"]["contact_compliance"] == expected
    )
    lock_path = compiled.write_lock(tmp_path / "contact.lock.yaml")
    assert compiler.verify_lock(lock_path).valid
    run_path = tmp_path / "run.yaml"
    run_path.write_text(yaml.safe_dump(_run({"stiffness_n_m": 2000})))
    from_file = compiler.compile_file(run_path)
    assert from_file.execution_plan.entities == compiled.execution_plan.entities
    file_lock = from_file.write_lock(tmp_path / "file-contact.lock.yaml")
    assert compiler.compile_locked(run_path, file_lock).execution_plan.entities == from_file.execution_plan.entities


def test_default_off(component_world):
    _register(component_world)
    compiled = component_world.compiler().compile_mapping(_run(omit=True))
    assert "contact_compliance" not in compiled.execution_plan.entities["objects.target"]["params"]


@pytest.mark.parametrize(
    "profile",
    [
        None,
        {},
        True,
        {"stiffness_n_m": 1000},
        {"stiffness_n_m": 0, "damping_n_s_m": 2},
        {"stiffness_n_m": True, "damping_n_s_m": 2},
        {"stiffness_n_m": 1000, "damping_n_s_m": -1},
        {"stiffness_n_m": 1000, "damping_n_s_m": False},
        {"stiffness_n_m": 1000, "damping_n_s_m": 2, "unknown": 1},
        {"stiffness_n_m": 1000, "damping_n_s_m": 2, "damping_combine_mode": "bad"},
    ],
)
def test_strict_invalid_profiles(component_world, profile):
    _register(component_world)
    with pytest.raises(ConfigCompileError):
        component_world.compiler().compile_mapping(_run(profile))


@pytest.mark.parametrize("backend", ["mujoco", "pybullet"])
def test_unsupported_backend_fails_at_compile(component_world, backend):
    _register(component_world)
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run({"stiffness_n_m": 1000, "damping_n_s_m": 2}, backend=backend))
    assert any(item.code == "CONTACT_COMPLIANCE_BACKEND_UNSUPPORTED" for item in caught.value.diagnostics)


def test_component_must_declare_field(component_world):
    _register(component_world, schema={"type": "object", "additionalProperties": True})
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run({"stiffness_n_m": 1000, "damping_n_s_m": 2}))
    assert any(item.code == "CONTACT_COMPLIANCE_SCHEMA_DECLARATION_REQUIRED" for item in caught.value.diagnostics)


def test_robot_rejected(component_world):
    _register(component_world, kind="robot")
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run({"stiffness_n_m": 1000, "damping_n_s_m": 2}, kind="robot"))
    assert any(item.code == "CONTACT_COMPLIANCE_ENTITY_KIND_REQUIRED" for item in caught.value.diagnostics)


@pytest.mark.parametrize("profile", [None, {}])
def test_explicit_empty_cannot_silently_inherit_enabled_contact(component_world, profile):
    _register(component_world, defaults={"params": {"contact_compliance": {"stiffness_n_m": 1000, "damping_n_s_m": 2}}})
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run(profile))
    assert any(item.code == "CONTACT_COMPLIANCE_MAPPING_REQUIRED" for item in caught.value.diagnostics)


@pytest.mark.parametrize("change", ["integral", "missing_default", "unknown", "negative"])
def test_rehashed_lock_cannot_bypass_validation(component_world, tmp_path, change):
    _register(component_world)
    compiler = component_world.compiler()
    lock = compiler.compile_mapping(_run({"stiffness_n_m": 1000, "damping_n_s_m": 2})).lock_dict()
    for entity in (lock["plan"]["entities"]["objects.target"], lock["plan"]["scenario"]["scene"]["objects"]["target"]):
        profile = entity["params"]["contact_compliance"]
        if change == "integral":
            profile["stiffness_n_m"] = 1000
        elif change == "missing_default":
            profile.pop("stiffness_combine_mode")
        elif change == "unknown":
            profile["unsupported"] = 1
        else:
            profile["damping_n_s_m"] = -1.0
    scenario = lock["plan"]["scenario"]
    scenario["digest"] = content_digest({key: scenario[key] for key in ("behavior", "evaluation", "scene", "schema")})
    lock["plan"]["digest"] = content_digest({key: value for key, value in lock["plan"].items() if key != "digest"})
    lock["lock_digest"] = content_digest({"plan": lock["plan"], "resource_locations": lock["resource_locations"]})
    lock_path = tmp_path / "tampered.lock.yaml"
    lock_path.write_text(yaml.safe_dump(lock))
    verification = compiler.verify_lock(lock_path)
    assert not verification.valid
    assert any("contact_compliance" in problem for problem in verification.problems)
