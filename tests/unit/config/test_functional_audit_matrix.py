from __future__ import annotations

import copy
import random

import pytest

from fastsim.config import discover_project, dump_config, load_config_text, load_project, write_config_file
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import content_digest, join_path, split_path, thaw
from fastsim.plan._recording_capture import recording_capture_owner


@pytest.mark.parametrize("seed", range(24))
def test_seeded_forward_alias_version_selection_matches_independent_prefix_oracle(component_world, seed: int) -> None:
    versions = ["1.0.0", "1.2.1", "1.2.10", "1.9.0", "2.0.0", "2.1.0"]
    shuffled = versions.copy()
    random.Random(seed).shuffle(shuffled)
    registry = component_world.registry
    registry.register_alias("object://outer", "object://inner")
    registry.register_alias("object://inner", "object://cube")
    for version in shuffled:
        component_world.register("object://cube", "object", version=version, stable=version == "1.2.1")

    for selector in (None, "1", "1.2", "1.2.1", "2", "2.0"):
        if selector is None:
            expected = "1.2.1"
        else:
            prefix = tuple(map(int, selector.split(".")))
            accepted = [tuple(map(int, version.split("."))) for version in versions]
            expected = ".".join(map(str, max(version for version in accepted if version[: len(prefix)] == prefix)))
        requested = "object://outer" + ("" if selector is None else "@" + selector)
        assert str(registry.resolve(requested, "pybullet").manifest.version) == expected
    with pytest.raises(ConfigCompileError):
        registry.register_alias("object://cube", "object://outer")
    assert str(registry.resolve("object://outer@1.2", "pybullet").manifest.version) == "1.2.10"


@pytest.mark.parametrize("backend", ["isaaclab", "mujoco", "pybullet"])
@pytest.mark.parametrize("explicit", [False, True], ids=["defaults", "authored-overrides"])
def test_defaults_variants_overrides_and_materialized_lock_complete_roundtrip(
    component_world, backend, explicit
) -> None:
    shape_schema = {
        "type": "object",
        "properties": {
            "x": {"type": "number"},
            "y": {"type": "number"},
        },
        "additionalProperties": False,
    }
    component_world.register(
        "object://cube",
        "object",
        defaults={"params": {"shape": {"x": 0.25, "y": 0.5}, "sequence": [1, 2]}},
        config_schema={
            "type": "object",
            "properties": {
                "shape": shape_schema,
                "sequence": {"type": "array", "items": {"type": "integer"}},
            },
            "additionalProperties": False,
        },
        variants={"*": {}, "isaaclab": {"defaults": {"params": {"shape": {"y": 0.75}}}}},
    )
    component_world.register(
        "plugin://audit/config",
        "plugin",
        defaults={"gain": 1, "nested": {"mode": "base", "weight": 2}, "steps": [0, 1]},
        config_schema={
            "type": "object",
            "properties": {
                "gain": {"type": "integer"},
                "nested": {
                    "type": "object",
                    "properties": {
                        "mode": {"type": "string"},
                        "weight": {"type": "integer"},
                    },
                    "additionalProperties": False,
                },
                "steps": {"type": "array", "items": {"type": "integer"}},
            },
            "additionalProperties": False,
        },
    )
    instance = {"use": "object://cube"}
    plugin = {"use": "plugin://audit/config"}
    run = {
        "schema": "fastsim/2",
        "name": "functional-matrix",
        "backend": backend,
        "scenario": {"scene": {"objects": {"a": instance, "b": instance}}},
        "plugins": {"audit": plugin},
    }
    if explicit:
        instance["params"] = {"shape": {"x": 1.25}, "sequence": [3]}
        plugin["config"] = {"gain": 3, "nested": {"mode": "authored"}, "steps": [8]}
        run["overrides"] = [{"path": "plugins.audit.config.nested.mode", "value": "override"}]
    original = copy.deepcopy(run)
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(run)
    plan = compiled.execution_plan
    assert thaw(plan.entities["objects.a"]["params"]) == {
        "shape": {"x": 1.25 if explicit else 0.25, "y": 0.75 if backend == "isaaclab" else 0.5},
        "sequence": [3] if explicit else [1, 2],
    }
    assert thaw(plan.plugins["audit"]["config"]) == {
        "gain": 3 if explicit else 1,
        "nested": {"mode": "override" if explicit else "base", "weight": 2},
        "steps": [8] if explicit else [0, 1],
    }
    assert run == original
    materialized = compiler.materialize_mapping(run)
    roundtrip = compiler.compile_mapping(materialized)
    assert roundtrip.execution_plan.scenario.scene == plan.scenario.scene
    assert roundtrip.execution_plan.plugins == plan.plugins
    run_path = write_config_file(component_world.root / "materialized.json", materialized)
    from_file = compiler.compile_file(run_path)
    lock_path = from_file.write_lock(component_world.root / "materialized.lock.yaml")
    assert compiler.verify_lock(lock_path).valid
    assert compiler.compile_locked(run_path, lock_path).execution_plan.digest == from_file.execution_plan.digest

    bad = copy.deepcopy(run)
    bad["scenario"]["scene"]["objects"]["a"].setdefault("params", {})["unknown"] = 1
    with pytest.raises(ConfigCompileError):
        compiler.compile_mapping(bad)
    assert compiler.compile_mapping(run).execution_plan.digest == compiled.execution_plan.digest
    instance["enabled"] = False
    assert plan.entities["objects.a"]["enabled"] is True
    assert plan.entities["objects.b"]["enabled"] is True


@pytest.mark.parametrize("config_format", ["yaml", "json", "toml"])
def test_text_codecs_preserve_common_portable_values_and_literal_paths(config_format: str) -> None:
    source = {
        "words": {"a.b": "\u4e2d\u6587", "slash\\key": "line1\nline2"},
        "items": [{"value": 2.5}, {"value": -3}],
        "enabled": False,
        "empty": {},
    }
    text = dump_config(source, config_format=config_format)
    loaded = load_config_text(text, config_format=config_format, source="roundtrip." + config_format)
    assert content_digest(loaded.data) == content_digest(source)
    for name in source["words"]:
        assert split_path(join_path("words", name)) == ("words", name)
    loaded.data["words"]["a.b"] = "changed"
    assert source["words"]["a.b"] == "\u4e2d\u6587"


@pytest.mark.parametrize(
    "config_format,invalid",
    [
        ("yaml", "name: first\nname: second\n"),
        ("json", '{"name":"first","name":"second"}'),
        ("toml", 'name="first"\nname="second"\n'),
    ],
)
def test_duplicate_text_rejection_allows_next_valid_parse(config_format, invalid) -> None:
    with pytest.raises(ConfigCompileError):
        load_config_text(invalid, config_format=config_format, source="duplicate." + config_format)
    expected = {"name": "valid", "values": [1, 2, 3]}
    assert (
        load_config_text(dump_config(expected, config_format=config_format), config_format=config_format).data
        == expected
    )


@pytest.mark.parametrize("level", [None, 4], ids=["default", "authored"])
def test_nested_config_component_default_override_and_materialization(component_world, level) -> None:
    component_world.register(
        "worker://audit/example",
        "config_component",
        defaults={"level": 1},
        semantics={
            "config_component": {
                "schema": "fastsim-config-component/1",
                "api_version": "audit-worker/1",
                "capability_digest": "sha256:" + "1" * 64,
                "runtime": {
                    "distribution": "audit-worker",
                    "distribution_version": "1.0.0",
                    "entry_point_group": "fastsim.config_components",
                    "entry_point_name": "worker",
                    "entry_point_value": "audit_worker:create_factory",
                },
            }
        },
        config_schema={
            "type": "object",
            "properties": {"level": {"type": "integer", "minimum": 0}},
            "additionalProperties": False,
        },
    )
    component_world.register(
        "plugin://audit/worker",
        "plugin",
        semantics={
            "plugin": {
                "configuration": {"schema": "fastsim-plugin-configuration/1", "components": ["worker"]},
            }
        },
    )
    run = {
        "schema": "fastsim/2",
        "name": "nested-component",
        "backend": "isaaclab",
        "scenario": {"scene": {}},
        "plugins": {
            "audit": {
                "use": "plugin://audit/worker",
                "config": {
                    "worker": {"use": "worker://audit/example"},
                },
            }
        },
    }
    if level is not None:
        run["plugins"]["audit"]["config"]["worker"]["config"] = {"level": level}
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(run)
    roundtrip = compiler.compile_mapping(compiler.materialize_mapping(run))
    assert compiled.execution_plan.plugins == roundtrip.execution_plan.plugins
    assert compiled.execution_plan.plugins["audit"]["config"]["worker"]["config"]["level"] == (
        1 if level is None else level
    )
    invalid = copy.deepcopy(run)
    invalid["plugins"]["audit"]["config"]["worker"]["config"] = {"level": -1}
    with pytest.raises(ConfigCompileError):
        compiler.compile_mapping(invalid)
    assert compiler.compile_mapping(run).execution_plan.digest == compiled.execution_plan.digest


def test_recording_owner_uses_effective_service_requirements_after_roundtrip(component_world) -> None:
    component_world.register(
        "plugin://audit/record",
        "plugin",
        semantics={
            "plugin": {
                "role": "data_consumer",
                "recording_sources": ["run.lifecycle"],
                "services": {"required": ["run.lifecycle"], "optional": []},
            }
        },
    )
    run = {
        "schema": "fastsim/2",
        "name": "record-owner",
        "backend": "pybullet",
        "scenario": {"scene": {}},
        "plugins": {"recorder": {"use": "plugin://audit/record"}},
    }
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(run)
    owner = recording_capture_owner(compiled.execution_plan)
    assert owner.instance == "recorder"
    assert owner.sources == frozenset({"lifecycle"})
    assert owner == recording_capture_owner(compiler.compile_mapping(compiler.materialize_mapping(run)).execution_plan)


def test_project_discovery_and_compiler_are_consistent_from_nested_directory(tmp_path) -> None:
    project_path = tmp_path / ".fastsim" / "project.json"
    project = {"schema": "fastsim-project/1", "installed_packages": False, "registries": []}
    write_config_file(project_path, project)
    nested = tmp_path / "runs" / "nested"
    nested.mkdir(parents=True)
    assert discover_project(nested) == project_path
    context = load_project(nested)
    assert context.root == tmp_path
    run = {"schema": "fastsim/2", "name": "project-defaults", "backend": "pybullet", "scenario": {"scene": {}}}
    assert context.compiler().compile_mapping(run).execution_plan.runtime["physics_hz"] == 60.0
