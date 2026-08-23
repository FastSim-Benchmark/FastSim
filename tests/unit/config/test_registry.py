from __future__ import annotations

import copy
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from fastsim.config import ComponentManifest, ComponentRegistry, dump_config, write_config_file
from fastsim.diagnostics import ConfigCompileError


def _codes(error: ConfigCompileError) -> set[str]:
    return {item.code for item in error.diagnostics}


def _runtime_plugin_manifest() -> dict:
    return {
        "schema": "fastsim-component/2",
        "id": "plugin://example/interface",
        "version": "1.0.0",
        "kind": "plugin",
        "semantics": {
            "plugin": {
                "role": "interface",
                "bindings": {
                    "allowed_entity_kinds": ["articulation", "robot"],
                    "implicit": "scenario_aliases",
                    "mode": "dynamic",
                },
                "runtime": {
                    "api_version": "fastsim-plugin-runtime/1",
                    "distribution": "fastsim-plugin-interface",
                    "distribution_version": "1.0.0",
                    "entry_point": "fastsim.interface",
                    "value": "fastsim_plugin_interface.plugin:create_factory",
                },
                "services": {"optional": [], "required": []},
            }
        },
        "variants": {"*": {}},
    }


def test_plugin_manifest_runtime_provenance_is_required_strict_and_digest_bound() -> None:
    baseline = _runtime_plugin_manifest()
    manifest = ComponentManifest.from_mapping(baseline, source="manifest.yaml", provider="test")

    changed = copy.deepcopy(baseline)
    changed["semantics"]["plugin"]["runtime"]["entry_point"] = "fastsim.interface.v2"
    changed_manifest = ComponentManifest.from_mapping(changed, source="manifest.yaml", provider="test")
    assert changed_manifest.digest != manifest.digest

    missing = copy.deepcopy(baseline)
    del missing["semantics"]["plugin"]["runtime"]
    with pytest.raises(ConfigCompileError) as caught:
        ComponentManifest.from_mapping(missing, source="manifest.yaml", provider="test")
    assert _codes(caught.value) == {"PLUGIN_RUNTIME_REQUIRED"}


@pytest.mark.parametrize(
    ("field", "value", "code"),
    (
        ("entry_point", "bad entry point", "INVALID_PLUGIN_RUNTIME_FIELD"),
        ("value", "module:factory [extra]", "INVALID_PLUGIN_RUNTIME_FIELD"),
        ("distribution", "-invalid", "INVALID_PLUGIN_RUNTIME_FIELD"),
        ("distribution_version", "1.0 0", "INVALID_PLUGIN_RUNTIME_FIELD"),
        ("api_version", "fastsim-plugin-runtime/99", "PLUGIN_RUNTIME_API_VERSION_MISMATCH"),
        ("unknown", "value", "UNKNOWN_PLUGIN_RUNTIME_FIELD"),
    ),
)
def test_plugin_manifest_runtime_provenance_rejects_noncanonical_fields(
    field: str,
    value: str,
    code: str,
) -> None:
    candidate = _runtime_plugin_manifest()
    candidate["semantics"]["plugin"]["runtime"][field] = value
    with pytest.raises(ConfigCompileError) as caught:
        ComponentManifest.from_mapping(candidate, source="manifest.yaml", provider="test")
    assert code in _codes(caught.value)


def test_versionless_reference_uses_only_explicit_stable(component_world) -> None:
    component_world.register("robot://franka", "robot", version="1.0.0", stable=True)
    component_world.register("robot://franka", "robot", version="2.0.0", stable=False)
    assert str(component_world.registry.resolve("robot://franka", "isaaclab").manifest.version) == "1.0.0"
    assert str(component_world.registry.resolve("robot://franka@2", "isaaclab").manifest.version) == "2.0.0"


def test_versionless_reference_never_guesses_latest(component_world) -> None:
    component_world.register("robot://franka", "robot", stable=False)
    with pytest.raises(ConfigCompileError) as caught:
        component_world.registry.resolve("robot://franka", "isaaclab")
    assert _codes(caught.value) == {"STABLE_COMPONENT_REQUIRED"}


def test_backend_variant_is_exact_then_neutral(component_world) -> None:
    component_world.register(
        "object://cube",
        "object",
        variants={"isaaclab": {"capabilities": ["usd"]}, "*": {"capabilities": ["mesh"]}},
    )
    assert component_world.registry.resolve("object://cube", "isaaclab").variant_name == "isaaclab"
    assert component_world.registry.resolve("object://cube", "mujoco").variant_name == "*"


def test_missing_backend_variant_fails(component_world) -> None:
    component_world.register("object://cube", "object", variants={"isaaclab": {}})
    with pytest.raises(ConfigCompileError) as caught:
        component_world.registry.resolve("object://cube", "mujoco")
    assert _codes(caught.value) == {"BACKEND_VARIANT_NOT_FOUND"}


def test_same_release_with_different_content_is_ambiguous(component_world) -> None:
    component_world.register("object://cube", "object", provider="one")
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register("object://cube", "object", capabilities=["different"], provider="two")
    assert _codes(caught.value) == {"AMBIGUOUS_COMPONENT"}


def test_alias_resolves_and_cycle_is_rejected(component_world) -> None:
    component_world.register("robot://vendor/franka", "robot")
    component_world.registry.register_alias("robot://franka", "robot://vendor/franka")
    assert component_world.registry.resolve("robot://franka", "isaaclab").manifest.identity == "robot://vendor/franka"
    component_world.registry.register_alias("robot://a", "robot://b")
    with pytest.raises(ConfigCompileError) as caught:
        component_world.registry.register_alias("robot://b", "robot://a")
    assert _codes(caught.value) == {"COMPONENT_ALIAS_CYCLE"}


def test_manifest_is_leaf_only() -> None:
    data = {
        "schema": "fastsim-component/1",
        "id": "robot://franka",
        "version": "1.0.0",
        "kind": "robot",
        "defaults": {"nested": {"use": "object://cube"}},
        "variants": {"*": {}},
    }
    with pytest.raises(ConfigCompileError) as caught:
        ComponentManifest.from_mapping(data, source="manifest.yaml", provider="test")
    assert "RECURSIVE_COMPONENT_FORBIDDEN" in _codes(caught.value)


def test_articulated_component_semantics_validate_groups_and_duplicates(component_world) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            "robot://broken",
            "robot",
            semantics={
                "joints": ["joint1", "joint1"],
                "links": "base_link",
                "groups": {"arm": ["joint1", "missing_joint"]},
            },
        )
    assert {
        "COMPONENT_GROUP_JOINT_NOT_FOUND",
        "DUPLICATE_COMPONENT_SEMANTIC",
        "INVALID_COMPONENT_SEMANTICS",
    } <= _codes(caught.value)


def test_embedded_base_joint_manifest_declaration_is_strict_and_resolvable(component_world) -> None:
    component_world.register(
        "robot://mobile-arm",
        "robot",
        semantics={
            "joints": ["base_x", "base_y", "base_yaw", "arm_joint"],
            "joint_units": {"base_x": "m", "base_y": "m", "base_yaw": "rad", "arm_joint": "rad"},
            "groups": {"arm": ["arm_joint"], "base": ["base_x", "base_y", "base_yaw"]},
            "embedded_base_joints": {
                "declaration_id": "mobile-base-physical-v1",
                "group": "base",
                "supported_models": ["holonomic"],
            },
        },
    )
    selected = component_world.registry.resolve("robot://mobile-arm", "pybullet")
    declaration = selected.manifest.semantics["embedded_base_joints"]
    assert declaration["declaration_id"] == "mobile-base-physical-v1"


@pytest.mark.parametrize(
    "declaration",
    (
        {"declaration_id": "mobile-base-physical-v1", "group": "base"},
        {
            "declaration_id": "mobile-base-physical-v1",
            "group": "missing",
            "supported_models": ["holonomic"],
        },
        {
            "declaration_id": "mobile-base-physical-v1",
            "group": "base",
            "supported_models": ["holonomic", "ackermann"],
        },
        {
            "declaration_id": "mobile-base-physical-v1",
            "group": "base",
            "supported_models": ["flying"],
        },
    ),
)
def test_embedded_base_joint_manifest_rejects_missing_or_noncanonical_declarations(
    component_world,
    declaration,
) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            "robot://invalid-mobile-arm",
            "robot",
            semantics={
                "joints": ["base_x", "base_y", "base_yaw", "arm_joint"],
                "joint_units": {
                    "base_x": "m",
                    "base_y": "m",
                    "base_yaw": "rad",
                    "arm_joint": "rad",
                },
                "groups": {"arm": ["arm_joint"], "base": ["base_x", "base_y", "base_yaw"]},
                "embedded_base_joints": declaration,
            },
        )
    assert "INVALID_EMBEDDED_BASE_JOINTS" in _codes(caught.value)


def test_sensor_channel_semantics_require_dtype_shape_unit_and_frame(component_world) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            "sensor://broken",
            "sensor",
            semantics={
                "channels": {
                    "rgb": {"dtype": "uint8", "shape": [0, 640, 3], "unit": "1"},
                    "depth": "float32",
                }
            },
        )
    assert _codes(caught.value) == {"INVALID_SENSOR_SEMANTICS"}


def test_explicit_index_maps_identity_to_manifest(component_world, tmp_path: Path) -> None:
    manifest = {
        "schema": "fastsim-component/1",
        "id": "robot://franka",
        "version": "1.0.0",
        "kind": "robot",
        "variants": {"*": {}},
    }
    manifest_path = tmp_path / "franka.yaml"
    manifest_text = yaml.safe_dump(manifest, sort_keys=True)
    manifest_path.write_text(manifest_text, encoding="utf-8")
    index = {
        "schema": "fastsim-registry-index/1",
        "components": {
            "robot://franka": {
                "stable": "1.0.0",
                "releases": {
                    "1.0.0": {
                        "manifest": "franka.yaml",
                        "sha256": hashlib.sha256(manifest_text.encode()).hexdigest(),
                    }
                },
            }
        },
    }
    index_path = tmp_path / "index.yaml"
    index_path.write_text(yaml.safe_dump(index, sort_keys=True), encoding="utf-8")
    registry = ComponentRegistry()
    registry.load_index(index_path, resolver=component_world.resolver, provider="project")
    selection = registry.resolve("robot://franka", "mujoco")
    assert selection.manifest.provider == "project"
    assert str(selection.manifest.version) == "1.0.0"


def test_registry_index_and_manifest_use_the_shared_json_toml_codecs(component_world, tmp_path: Path) -> None:
    manifest = {
        "schema": "fastsim-component/1",
        "id": "object://portable-cube",
        "version": "1.0.0",
        "kind": "object",
        "variants": {"*": {}},
    }
    manifest_path = tmp_path / "portable-cube.toml"
    manifest_text = dump_config(manifest, config_format="toml")
    manifest_path.write_text(manifest_text, encoding="utf-8")
    index = {
        "schema": "fastsim-registry-index/1",
        "components": {
            "object://portable-cube": {
                "stable": "1.0.0",
                "releases": {
                    "1.0.0": {
                        "manifest": manifest_path.name,
                        "sha256": hashlib.sha256(manifest_text.encode()).hexdigest(),
                    }
                },
            }
        },
    }
    index_path = write_config_file(tmp_path / "index.json", index)
    registry = ComponentRegistry()
    registry.load_index(index_path, resolver=component_world.resolver, provider="portable")
    assert registry.resolve("object://portable-cube", "isaaclab").manifest.provider == "portable"


def test_installed_entry_point_requires_distribution_file_provenance(component_world, tmp_path, monkeypatch) -> None:
    class FakeEntryPoint:
        name = "community-trajectory-auditor"
        dist = SimpleNamespace(name="fastsim-community-trajectory-auditor")

        @staticmethod
        def load():
            return lambda: tmp_path / "index.yaml"

    monkeypatch.setattr(
        "fastsim.config.registry.metadata.entry_points",
        lambda *, group: [FakeEntryPoint()] if group == "fastsim.components" else [],
    )
    registry = ComponentRegistry()
    with pytest.raises(ConfigCompileError) as caught:
        registry.load_installed_packages(resolver=component_world.resolver)
    assert _codes(caught.value) == {"PACKAGE_DISTRIBUTION_UNVERIFIED"}
