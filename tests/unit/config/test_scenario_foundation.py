from __future__ import annotations

import copy
import hashlib
from pathlib import Path

import pytest

from fastsim.config import ConfigCompileError, write_config_file
from fastsim.plan import thaw


def _run(scenario: dict, *, backend: str = "pybullet") -> dict:
    return {
        "schema": "fastsim/2",
        "name": "scenario-foundation",
        "backend": backend,
        "scenario": scenario,
    }


def _codes(error: ConfigCompileError) -> set[str]:
    return {item.code for item in error.diagnostics}


def test_inline_scenario_builds_immutable_scenario_plan_and_entity_lowering(component_world) -> None:
    component_world.register("object://cube", "object")
    compiled = component_world.compiler().compile_mapping(
        _run(
            {
                "scene": {"objects": {"cube": {"use": "object://cube"}}},
                "behavior": {"program": "pick", "steps": []},
            }
        )
    )

    plan = compiled.execution_plan
    assert plan.schema == "fastsim-execution-plan/2"
    assert plan.scenario.schema == "fastsim-scenario-plan/1"
    assert thaw(plan.scenario.source) == {"authoring_path": "scenario", "kind": "inline"}
    assert thaw(plan.scenario.behavior) == {"program": "pick", "steps": []}
    assert plan.scenario.evaluation is None
    assert thaw(plan.entities) == {
        "objects.cube": thaw(plan.scenario.scene)["objects"]["cube"],
    }
    assert thaw(compiled.effective)["scenario"]["evaluation"] is None


def test_scene_only_preserves_absent_sections_as_none(component_world) -> None:
    compiled = component_world.compiler().compile_mapping(_run({"scene": {}}))
    assert compiled.execution_plan.scenario.behavior is None
    assert compiled.execution_plan.scenario.evaluation is None
    assert thaw(compiled.execution_plan.entities) == {}


def test_explicit_empty_sections_have_authoring_provenance_and_differ_from_absent(component_world) -> None:
    explicit = component_world.compiler().compile_mapping(_run({"scene": {}, "behavior": {}, "evaluation": {}}))
    absent = component_world.compiler().compile_mapping(_run({"scene": {}}))
    for path in ("scenario.scene", "scenario.behavior", "scenario.evaluation"):
        assert explicit.explain(path).origin["kind"] == "authoring"
    assert absent.explain("scenario.behavior").origin["kind"] == "scenario_section_absent"
    assert explicit.execution_plan.scenario.digest != absent.execution_plan.scenario.digest


def test_referenced_scenario_selects_and_locks_exact_release(component_world) -> None:
    component_world.register("object://cube", "object")
    scenario_manifest = component_world.register(
        "scenario://example/pick",
        "scenario",
        version="1.2.0",
        defaults={
            "scene": {"objects": {"cube": {"use": "object://cube", "scale": 2}}},
            "evaluation": {"success": {"type": "pose"}},
        },
    )
    compiled = component_world.compiler().compile_mapping(_run({"use": "scenario://example/pick"}))

    assert thaw(compiled.execution_plan.scenario.source) == {
        "identity": "scenario://example/pick",
        "kind": "component",
        "manifest_sha256": scenario_manifest.digest,
        "requested": "scenario://example/pick",
        "variant": "*",
        "version": "1.2.0",
    }
    assert compiled.execution_plan.scenario.evaluation is not None
    assert {item.identity for item in compiled.execution_plan.components} == {
        "object://cube",
        "scenario://example/pick",
    }
    assert compiled.explain("scenario.scene.objects.cube.scale").origin["kind"] == "scenario_component_default"


@pytest.mark.parametrize(
    ("scenario", "code"),
    [
        ({}, "SCENARIO_SCENE_REQUIRED"),
        ({"use": "scenario://x", "scene": {}}, "SCENARIO_REFERENCE_INLINE_CONFLICT"),
        ({"scene": {}, "unknown": True}, "UNKNOWN_SCENARIO_FIELD"),
    ],
)
def test_scenario_union_rejects_invalid_shapes(component_world, scenario: dict, code: str) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run(scenario))
    assert code in _codes(caught.value)


def test_fastsim_1_scene_gets_one_migration_diagnostic(component_world) -> None:
    old = {"schema": "fastsim/1", "name": "old", "backend": "pybullet", "scene": {}}
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(old)
    assert [item.code for item in caught.value.diagnostics] == ["FASTSIM_1_SCENE_MIGRATION_REQUIRED"]


def test_scenario_manifest_forbids_backend_variant_and_variant_defaults(component_world) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            "scenario://example/bad",
            "scenario",
            defaults={"scene": {}},
            variants={"pybullet": {}, "*": {"defaults": {}}},
        )
    assert {
        "SCENARIO_BACKEND_VARIANT_FORBIDDEN",
        "SCENARIO_VARIANT_DEFAULTS_FORBIDDEN",
    } <= _codes(caught.value)


def test_scenario_manifest_forbids_recursive_scenario_reference(component_world) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            "scenario://example/recursive",
            "scenario",
            defaults={"scene": {"objects": {"nested": {"use": "scenario://example/recursive"}}}},
        )
    assert "RECURSIVE_SCENARIO_REFERENCE_FORBIDDEN" in _codes(caught.value)


def test_inline_asset_requires_explicit_base_for_relative_uri(component_world) -> None:
    run = _run(
        {
            "scene": {
                "objects": {
                    "cube": {"asset": {"uri": "cube.obj", "format": "obj"}},
                }
            }
        }
    )
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)
    assert _codes(caught.value) == {"RELATIVE_ASSET_BASE_REQUIRED"}


def test_inline_asset_uses_public_source_base_and_is_content_addressed(component_world, tmp_path: Path) -> None:
    payload = b"inline-object"
    asset = tmp_path / "cube.obj"
    asset.write_bytes(payload)
    run = _run(
        {
            "scene": {
                "objects": {
                    "cube": {
                        "asset": {
                            "uri": "cube.obj",
                            "format": "obj",
                            "sha256": hashlib.sha256(payload).hexdigest(),
                        }
                    }
                }
            }
        }
    )
    compiled = component_world.compiler().compile_mapping(run, source_base=tmp_path)
    component = compiled.execution_plan.components[0]
    assert component.identity.startswith("inline://object/")
    assert component.manifest_sha256 == component.identity.rsplit("/", 1)[-1]
    assert component.resources[0].sha256 == hashlib.sha256(payload).hexdigest()


@pytest.mark.parametrize(
    "entity",
    [
        {},
        {
            "use": "object://cube",
            "asset": {"uri": "/tmp/cube.obj", "format": "obj"},
        },
    ],
)
def test_entity_requires_exactly_one_source(component_world, entity: dict) -> None:
    component_world.register("object://cube", "object")
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run({"scene": {"objects": {"cube": entity}}}))
    expected = "ENTITY_SOURCE_REQUIRED" if not entity else "ENTITY_SOURCE_CONFLICT"
    assert expected in _codes(caught.value)


def test_inline_asset_short_and_bundle_sources_conflict(component_world, tmp_path: Path) -> None:
    asset = tmp_path / "cube.obj"
    asset.write_bytes(b"cube")
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(
            _run(
                {
                    "scene": {
                        "objects": {
                            "cube": {
                                "asset": {
                                    "uri": str(asset),
                                    "format": "obj",
                                    "resources": {
                                        "model": {
                                            "uri": str(asset),
                                            "format": "obj",
                                            "role": "simulation",
                                        }
                                    },
                                }
                            }
                        }
                    }
                }
            )
        )
    assert "INLINE_ASSET_SOURCE_CONFLICT" in _codes(caught.value)


def test_multi_resource_inline_asset_has_exact_lock_locations(component_world, tmp_path: Path) -> None:
    model = tmp_path / "robot.urdf"
    control = tmp_path / "controller.yaml"
    model.write_bytes(b"<robot/>")
    control.write_bytes(b"gain: 1")
    compiled = component_world.compiler().compile_mapping(
        _run(
            {
                "scene": {
                    "robots": {
                        "robot": {
                            "asset": {
                                "resources": {
                                    "model": {
                                        "uri": str(model),
                                        "format": "urdf",
                                        "role": "source",
                                    },
                                    "controller": {
                                        "uri": str(control),
                                        "format": "yaml",
                                        "role": "control",
                                    },
                                },
                                "semantics": {"joints": [], "groups": {}},
                            }
                        }
                    }
                }
            }
        )
    )
    locations = compiled.lock_dict()["resource_locations"]
    assert [item["name"] for item in locations] == ["controller", "model"]
    assert len({(item["component"], item["name"]) for item in locations}) == 2


def test_behavior_changes_scenario_plan_and_outer_digests(component_world) -> None:
    first = component_world.compiler().compile_mapping(_run({"scene": {}, "behavior": {"step": 1}}))
    changed_run = _run({"scene": {}, "behavior": {"step": 2}})
    second = component_world.compiler().compile_mapping(changed_run)
    assert first.execution_plan.scenario.digest != second.execution_plan.scenario.digest
    assert first.execution_plan.effective_sha256 != second.execution_plan.effective_sha256
    assert first.execution_plan.digest != second.execution_plan.digest


def test_referenced_scenario_content_override_is_forbidden_but_use_replacement_is_allowed(component_world) -> None:
    component_world.register("scenario://example/one", "scenario", defaults={"scene": {}})
    component_world.register(
        "scenario://example/two",
        "scenario",
        defaults={"scene": {}, "behavior": {"selected": "two"}},
    )
    forbidden = _run({"use": "scenario://example/one"})
    forbidden["overrides"] = [{"path": "scenario.scene.objects", "value": {}}]
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(forbidden)
    assert "SCENARIO_REFERENCE_OVERRIDE_FORBIDDEN" in _codes(caught.value)

    replaced = _run({"use": "scenario://example/one"})
    replaced["overrides"] = [{"path": "scenario.use", "value": "scenario://example/two"}]
    compiled = component_world.compiler().compile_mapping(replaced)
    assert thaw(compiled.execution_plan.scenario.behavior) == {"selected": "two"}
    assert compiled.execution_plan.scenario.source["identity"] == "scenario://example/two"


def test_materialize_reference_and_inline_asset_recompile_world_equivalent(component_world, tmp_path: Path) -> None:
    scenario_manifest = component_world.register(
        "scenario://example/inline-asset",
        "scenario",
        defaults={
            "scene": {"objects": {"cube": {"asset": {"uri": "cube.obj", "format": "obj"}}}},
            "behavior": {"program": "inspect"},
        },
    )
    asset = Path(scenario_manifest.source).parent / "cube.obj"
    asset.write_bytes(b"cube")
    compiler = component_world.compiler()
    original = compiler.compile_mapping(_run({"use": "scenario://example/inline-asset"}))
    materialized = compiler.materialize_mapping(_run({"use": "scenario://example/inline-asset"}))
    rebuilt = compiler.compile_mapping(materialized)

    assert materialized["scenario"]["scene"]["objects"]["cube"]["asset"]["resources"]
    assert thaw(rebuilt.execution_plan.scenario.behavior) == thaw(original.execution_plan.scenario.behavior)
    assert original.diff(rebuilt) == ()
    assert rebuilt.execution_plan.scenario.digest == original.execution_plan.scenario.digest
    original_entity = thaw(original.execution_plan.entities)["objects.cube"]
    rebuilt_entity = thaw(rebuilt.execution_plan.entities)["objects.cube"]
    assert rebuilt_entity == original_entity
    inline_component = next(
        item for item in original.execution_plan.components if item.identity.startswith("inline://object/")
    )
    assert "requested_uri" in inline_component.resources[0].to_dict(portable=True)


def test_rehashed_lock_rejects_scenario_tamper_and_entity_mismatch(component_world, tmp_path: Path) -> None:
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(_run({"scene": {}, "evaluation": {"success": True}}))
    lock = compiled.lock_dict()
    tampered = copy.deepcopy(lock)
    tampered["plan"]["scenario"]["evaluation"]["success"] = False
    from fastsim.plan import content_digest

    plan_without_digest = copy.deepcopy(tampered["plan"])
    plan_without_digest.pop("digest")
    tampered["plan"]["digest"] = content_digest(plan_without_digest)
    tampered["lock_digest"] = content_digest(
        {"plan": tampered["plan"], "resource_locations": tampered["resource_locations"]}
    )
    import yaml

    path = tmp_path / "tampered.lock.yaml"
    path.write_text(yaml.safe_dump(tampered, sort_keys=True), encoding="utf-8")
    verification = compiler.verify_lock(path)
    assert not verification.valid
    assert any("scenario.digest" in problem for problem in verification.problems)

    mismatched = copy.deepcopy(lock)
    mismatched["plan"]["entities"]["objects.ghost"] = {}
    mismatched_plan = copy.deepcopy(mismatched["plan"])
    mismatched_plan.pop("digest")
    mismatched["plan"]["digest"] = content_digest(mismatched_plan)
    mismatched["lock_digest"] = content_digest(
        {"plan": mismatched["plan"], "resource_locations": mismatched["resource_locations"]}
    )
    mismatch_path = tmp_path / "entity-mismatch.lock.yaml"
    mismatch_path.write_text(yaml.safe_dump(mismatched, sort_keys=True), encoding="utf-8")
    mismatch_verification = compiler.verify_lock(mismatch_path)
    assert not mismatch_verification.valid
    assert any("deterministic lowering" in problem for problem in mismatch_verification.problems)


@pytest.mark.parametrize("identity", ["scenario://example/missing", "object://cube"])
def test_lock_scenario_source_must_join_exact_scenario_component(
    component_world,
    tmp_path: Path,
    identity: str,
) -> None:
    component_world.register("object://cube", "object")
    component_world.register(
        "scenario://example/locked",
        "scenario",
        defaults={"scene": {"objects": {"cube": {"use": "object://cube"}}}},
    )
    compiler = component_world.compiler()
    lock = compiler.compile_mapping(_run({"use": "scenario://example/locked"})).lock_dict()
    lock["plan"]["scenario"]["source"]["identity"] = identity
    plan_without_digest = copy.deepcopy(lock["plan"])
    plan_without_digest.pop("digest")
    from fastsim.plan import content_digest

    lock["plan"]["digest"] = content_digest(plan_without_digest)
    lock["lock_digest"] = content_digest({"plan": lock["plan"], "resource_locations": lock["resource_locations"]})
    import yaml

    path = tmp_path / f"source-{identity.split(':', 1)[0]}.lock.yaml"
    path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")
    verification = compiler.verify_lock(path)
    assert not verification.valid
    assert any(
        "does not reference a component" in problem
        or "Scenario component" in problem
        or "scenario:// identity" in problem
        for problem in verification.problems
    )


def test_materialized_authoring_round_trips_through_yaml_json_and_toml(component_world, tmp_path: Path) -> None:
    asset = tmp_path / "portable.obj"
    asset.write_bytes(b"portable-inline")
    authored = _run(
        {
            "scene": {
                "objects": {
                    "cube": {
                        "asset": {"uri": "portable.obj", "format": "obj"},
                    }
                }
            }
        }
    )
    compiler = component_world.compiler()
    materialized = compiler.materialize_mapping(authored, source_base=tmp_path)
    assert "mount" not in materialized["scenario"]["scene"]["objects"]["cube"]
    assert "default_robot" not in materialized["control"]

    entity_digests: set[str] = set()
    scenario_digests: set[str] = set()
    for suffix in ("yaml", "json", "toml"):
        path = write_config_file(tmp_path / f"materialized.{suffix}", materialized)
        rebuilt = compiler.compile_file(path)
        entity = thaw(rebuilt.execution_plan.entities)["objects.cube"]
        from fastsim.plan import content_digest

        entity_digests.add(content_digest(entity))
        scenario_digests.add(rebuilt.execution_plan.scenario.digest)
    assert len(entity_digests) == 1
    assert len(scenario_digests) == 1


def test_inline_asset_semantics_use_registered_component_validation(component_world, tmp_path: Path) -> None:
    asset = tmp_path / "robot.urdf"
    asset.write_bytes(b"<robot/>")
    run = _run(
        {
            "scene": {
                "robots": {
                    "robot": {
                        "asset": {
                            "uri": str(asset),
                            "format": "urdf",
                            "semantics": {
                                "joints": ["joint1"],
                                "groups": {"arm": ["missing"]},
                            },
                        }
                    }
                }
            }
        }
    )
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)
    assert "COMPONENT_GROUP_JOINT_NOT_FOUND" in _codes(caught.value)
    assert any(item.path.startswith("scenario.scene.robots.robot.asset.semantics") for item in caught.value.diagnostics)
