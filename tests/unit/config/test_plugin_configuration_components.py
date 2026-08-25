"""Generic preset and nested-component locking for Plugin private config."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from fastsim.config import ComponentRegistry, ConfigCompileError, write_config_file
from fastsim.plan import content_digest, thaw

_POLICY_ID = "model-adapter://fastsim/reference-droid"
_TRANSPORT_ID = "model-transport://fastsim/fake-remote"
_PRESET_ID = "model-preset://fastsim/reference-droid"
_HOST_ID = "plugin://fastsim/model"


def _codes(error: ConfigCompileError) -> set[str]:
    return {item.code for item in error.diagnostics}


def _runtime(name: str) -> dict:
    return {
        "distribution": f"fastsim-{name}",
        "distribution_version": "0.1.0",
        "entry_point_group": "fastsim.config_components",
        "entry_point_name": name,
        "entry_point_value": f"fastsim_{name.replace('-', '_')}:create_factory",
    }


def _register_catalog(component_world, *, policy_digest: str = "1" * 64) -> None:
    component_world.register(
        _HOST_ID,
        "plugin",
        version="0.2.0",
        defaults={"scheduling": {"mode": "servo"}},
        semantics={
            "plugin": {
                "configuration": {
                    "schema": "fastsim-plugin-configuration/1",
                    "components": ["policy", "transport"],
                },
                "role": "extension",
            }
        },
    )
    component_world.register(
        _POLICY_ID,
        "config_component",
        version="0.1.0",
        defaults={"temperature": 0.0},
        semantics={
            "config_component": {
                "schema": "fastsim-config-component/1",
                "api_version": "fastsim-model-adapter/1",
                "capability_digest": f"sha256:{policy_digest}",
                "runtime": _runtime("reference-policy"),
            }
        },
        config_schema={
            "type": "object",
            "properties": {"temperature": {"minimum": 0.0, "type": "number"}},
            "additionalProperties": False,
        },
    )
    component_world.register(
        _TRANSPORT_ID,
        "config_component",
        version="0.1.0",
        defaults={"endpoint": "tcp://127.0.0.1:8000", "timeout_s": 2.0},
        semantics={
            "config_component": {
                "schema": "fastsim-config-component/1",
                "api_version": "fastsim-model-transport/1",
                "capability_digest": f"sha256:{'2' * 64}",
                "runtime": _runtime("fake-transport"),
            }
        },
        config_schema={
            "type": "object",
            "properties": {
                "endpoint": {"type": "string"},
                "timeout_s": {"minimum": 0.0, "type": "number"},
            },
            "additionalProperties": False,
        },
    )
    component_world.register(
        _PRESET_ID,
        "config_preset",
        version="0.1.0",
        defaults={
            "policy": {"use": _POLICY_ID, "config": {"temperature": 0.1}},
            "transport": {
                "use": _TRANSPORT_ID,
                "config": {"endpoint": "tcp://127.0.0.1:9000", "timeout_s": 1.0},
            },
            "scheduling": {"mode": "chunk"},
        },
        semantics={
            "config_preset": {
                "schema": "fastsim-config-preset/1",
                "host": {"identity": _HOST_ID, "version": "0.2.0"},
                "parameters": {"endpoint": "transport.config.endpoint"},
            }
        },
        config_schema={
            "type": "object",
            "properties": {"endpoint": {"type": "string"}},
            "additionalProperties": False,
        },
    )


def _run(config: dict) -> dict:
    return {
        "schema": "fastsim/2",
        "name": "generic-plugin-configuration",
        "backend": "isaaclab",
        "scenario": {"scene": {}},
        "plugins": {"autonomy": {"use": _HOST_ID, "config": config}},
    }


def _preset_config(**params: object) -> dict:
    value: dict = {"preset": _PRESET_ID}
    if params:
        value["params"] = params
    return value


def _recompute_lock_digests(lock: dict) -> None:
    plan_without_digest = copy.deepcopy(lock["plan"])
    plan_without_digest.pop("digest")
    lock["plan"]["digest"] = content_digest(plan_without_digest)
    lock["lock_digest"] = content_digest(
        {"plan": lock["plan"], "resource_locations": lock["resource_locations"]}
    )


def test_preset_expands_to_exact_private_config_locks_and_explain(component_world, tmp_path: Path) -> None:
    _register_catalog(component_world)
    compiled = component_world.compiler().compile_mapping(
        _run(_preset_config(endpoint="tcp://127.0.0.1:9100"))
    )
    plugin = thaw(compiled.execution_plan.plugins)["autonomy"]

    assert plugin["configuration"] == {
        "schema": "fastsim-plugin-configuration-lock/1",
        "preset": {
            "identity": _PRESET_ID,
            "version": "0.1.0",
            "variant": "*",
            "manifest_sha256": plugin["configuration"]["preset"]["manifest_sha256"],
        },
        "components": {
            "policy": {
                "identity": _POLICY_ID,
                "version": "0.1.0",
                "variant": "*",
                "manifest_sha256": plugin["configuration"]["components"]["policy"]["manifest_sha256"],
            },
            "transport": {
                "identity": _TRANSPORT_ID,
                "version": "0.1.0",
                "variant": "*",
                "manifest_sha256": plugin["configuration"]["components"]["transport"]["manifest_sha256"],
            },
        },
    }
    assert plugin["config"]["scheduling"] == {"mode": "chunk"}
    assert plugin["config"]["policy"]["schema"] == "fastsim-config-component-lock/1"
    assert plugin["config"]["policy"]["api_version"] == "fastsim-model-adapter/1"
    assert plugin["config"]["policy"]["distribution"] == "fastsim-reference-policy"
    assert plugin["config"]["policy"]["config"] == {"temperature": 0.1}
    assert plugin["config"]["transport"]["config"]["endpoint"] == "tcp://127.0.0.1:9100"
    assert "preset" not in plugin["config"]
    assert "params" not in plugin["config"]
    assert {item.identity for item in compiled.execution_plan.components} == {
        _HOST_ID,
        _POLICY_ID,
        _TRANSPORT_ID,
        _PRESET_ID,
    }
    assert compiled.explain("plugins.autonomy.config.scheduling.mode").origin["kind"] == (
        "plugin_config_preset_default"
    )
    assert compiled.explain("plugins.autonomy.config.transport.config.endpoint").origin["kind"] == (
        "plugin_config_preset_parameter"
    )
    assert compiled.explain("plugins.autonomy.config.policy.identity").origin["kind"] == (
        "plugin_config_component_manifest"
    )
    assert compiled.explain("plugins.autonomy.configuration.preset").origin["kind"] == "plugin_config_preset"

    lock_path = compiled.write_lock(tmp_path / "run.lock.yaml")
    verification = component_world.compiler().verify_lock(lock_path)
    assert verification.valid, verification.problems


def test_preset_list_override_preserves_leaf_component_provenance_in_lock_roundtrip(
    component_world,
    tmp_path: Path,
) -> None:
    host_id = "plugin://fastsim/list-provenance"
    component_id = "teleop-driver://fastsim/list-provenance"
    preset_id = "teleop-preset://fastsim/list-provenance"
    component_world.register(
        host_id,
        "plugin",
        version="0.1.0",
        semantics={
            "plugin": {
                "configuration": {
                    "schema": "fastsim-plugin-configuration/1",
                    "components": ["defaults_only", "driver"],
                }
            }
        },
    )
    component_world.register(
        component_id,
        "config_component",
        defaults={
            "frames": [
                {"axes": {"joint.1": 0.0}, "sequence": 0},
            ]
        },
        semantics={
            "config_component": {
                "schema": "fastsim-config-component/1",
                "api_version": "fastsim-test-driver/1",
                "capability_digest": f"sha256:{'3' * 64}",
                "runtime": _runtime("list-provenance"),
            }
        },
        config_schema={
            "type": "object",
            "properties": {
                "frames": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "axes": {
                                "type": "object",
                                "additionalProperties": {"type": "number"},
                            },
                            "sequence": {"type": "integer"},
                        },
                        "required": ["axes", "sequence"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["frames"],
            "additionalProperties": False,
        },
    )
    frames = [
        {"axes": {"joint.1": float(index)}, "sequence": index}
        for index in range(3)
    ]
    component_world.register(
        preset_id,
        "config_preset",
        defaults={
            "defaults_only": {"use": component_id, "config": {}},
            "driver": {"use": component_id, "config": {"frames": frames}},
        },
        semantics={
            "config_preset": {
                "schema": "fastsim-config-preset/1",
                "host": {"identity": host_id, "version": "0.1.0"},
                "parameters": {},
            }
        },
    )
    run = _run({"preset": preset_id})
    run["plugins"]["autonomy"]["use"] = host_id
    compiler = component_world.compiler()

    compiled = compiler.compile_mapping(run)
    provenance = thaw(compiled.execution_plan.provenance)
    frame_prefix = "plugins.autonomy.config.driver.config.frames."
    frame_origins = {
        path: origin
        for path, origin in provenance.items()
        if path.startswith(frame_prefix)
    }

    assert frame_origins
    assert {origin["kind"] for origin in frame_origins.values()} == {
        "plugin_config_preset_default"
    }
    default_frame_prefix = "plugins.autonomy.config.defaults_only.config.frames."
    default_frame_origins = {
        path: origin
        for path, origin in provenance.items()
        if path.startswith(default_frame_prefix)
    }
    assert default_frame_origins
    assert {origin["kind"] for origin in default_frame_origins.values()} == {
        "plugin_config_component_default"
    }
    verification = compiler.verify_lock(compiled.write_lock(tmp_path / "list-provenance.lock.yaml"))
    assert verification.valid, verification.problems

    tampered = compiled.lock_dict()
    tampered_leaf = next(iter(sorted(frame_origins)))
    host = tampered["plan"]["plugins"]["autonomy"]["component"]
    tampered["plan"]["provenance"][tampered_leaf] = {
        "component": host["identity"],
        "kind": "component_default",
        "manifest_sha256": host["manifest_sha256"],
        "version": host["version"],
    }
    _recompute_lock_digests(tampered)
    tampered_path = write_config_file(tmp_path / "list-provenance-tampered.lock.yaml", tampered)
    tampered_verification = compiler.verify_lock(tampered_path)
    assert not tampered_verification.valid
    assert any(
        tampered_leaf in problem and "must preserve" in problem
        for problem in tampered_verification.problems
    )

    explicit_run = _run(
        {
            "defaults_only": {"use": component_id},
            "driver": {"use": component_id, "config": {"frames": frames}},
        }
    )
    explicit_run["plugins"]["autonomy"]["use"] = host_id
    explicit = compiler.compile_mapping(explicit_run)
    explicit_provenance = thaw(explicit.execution_plan.provenance)
    explicit_frame_origins = {
        path: origin
        for path, origin in explicit_provenance.items()
        if path.startswith(frame_prefix)
    }
    assert explicit_frame_origins
    assert {origin["kind"] for origin in explicit_frame_origins.values()} == {"authoring"}
    assert all(origin["authoring_path"] == path for path, origin in explicit_frame_origins.items())
    explicit_verification = compiler.verify_lock(
        explicit.write_lock(tmp_path / "list-provenance-explicit.lock.yaml")
    )
    assert explicit_verification.valid, explicit_verification.problems


def test_explicit_advanced_mode_materializes_as_exact_simple_authoring(component_world) -> None:
    _register_catalog(component_world)
    authored = _run(
        {
            "policy": {"use": _POLICY_ID, "config": {"temperature": 0.2}},
            "transport": {"use": _TRANSPORT_ID, "config": {"endpoint": "fake://model"}},
        }
    )
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(authored)
    materialized = compiler.materialize_mapping(_run(_preset_config(endpoint="fake://model")))

    policy = materialized["plugins"]["autonomy"]["config"]["policy"]
    assert policy == {"use": f"{_POLICY_ID}@0.1.0", "config": {"temperature": 0.1}}
    assert set(policy) == {"config", "use"}
    rebuilt = compiler.compile_mapping(materialized)
    first_plugin = thaw(compiler.compile_mapping(_run(_preset_config(endpoint="fake://model"))).execution_plan.plugins)[
        "autonomy"
    ]
    rebuilt_plugin = thaw(rebuilt.execution_plan.plugins)["autonomy"]
    assert rebuilt_plugin["config"] == first_plugin["config"]
    assert rebuilt_plugin["configuration"]["components"] == first_plugin["configuration"]["components"]
    assert rebuilt_plugin["configuration"]["preset"] is None

    explicit_plugin = thaw(compiled.execution_plan.plugins)["autonomy"]
    assert explicit_plugin["configuration"]["preset"] is None
    assert explicit_plugin["config"]["policy"]["config"] == {"temperature": 0.2}
    assert compiled.explain("plugins.autonomy.config.policy.config.temperature").origin["kind"] == "authoring"


@pytest.mark.parametrize(
    ("config", "code"),
    [
        ({"preset": "model-preset://fastsim/missing"}, "COMPONENT_NOT_FOUND"),
        (_preset_config(unknown="value"), "UNKNOWN_CONFIG_PRESET_PARAMETER"),
        (
            {"preset": _PRESET_ID, "policy": {"use": _POLICY_ID}},
            "PLUGIN_PRESET_ADVANCED_CONFIG_CONFLICT",
        ),
        ({"params": {"endpoint": "fake://model"}}, "CONFIG_PRESET_REQUIRED_FOR_PARAMS"),
        (
            {
                "policy": {"use": _POLICY_ID, "distribution": "forged"},
                "transport": {"use": _TRANSPORT_ID},
            },
            "PLUGIN_CONFIG_COMPONENT_LOCK_FIELD_FORBIDDEN",
        ),
    ],
)
def test_invalid_preset_and_advanced_authoring_fail_closed(component_world, config: dict, code: str) -> None:
    _register_catalog(component_world)
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run(config))
    assert code in _codes(caught.value)


def test_preset_is_bound_to_one_exact_host_release(component_world) -> None:
    _register_catalog(component_world)
    component_world.register(
        "model-preset://fastsim/wrong-host",
        "config_preset",
        defaults={
            "policy": {"use": _POLICY_ID},
            "transport": {"use": _TRANSPORT_ID},
        },
        semantics={
            "config_preset": {
                "schema": "fastsim-config-preset/1",
                "host": {"identity": _HOST_ID, "version": "9.0.0"},
                "parameters": {},
            }
        },
    )
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run({"preset": "model-preset://fastsim/wrong-host"}))
    assert "CONFIG_PRESET_HOST_MISMATCH" in _codes(caught.value)


def test_rehashed_lock_rejects_nested_component_runtime_tamper(component_world, tmp_path: Path) -> None:
    _register_catalog(component_world)
    compiler = component_world.compiler()
    lock = compiler.compile_mapping(_run(_preset_config())).lock_dict()
    lock["plan"]["plugins"]["autonomy"]["config"]["policy"]["entry_point_value"] = "evil:factory"
    _recompute_lock_digests(lock)
    lock_path = write_config_file(tmp_path / "tampered.lock.yaml", lock)

    verification = compiler.verify_lock(lock_path)
    assert not verification.valid
    assert any("entry_point_value differs" in problem for problem in verification.problems)

    invalid_config = compiler.compile_mapping(_run(_preset_config())).lock_dict()
    invalid_config["plan"]["plugins"]["autonomy"]["config"]["policy"]["config"]["temperature"] = "hot"
    _recompute_lock_digests(invalid_config)
    invalid_path = write_config_file(tmp_path / "invalid-component-config.lock.yaml", invalid_config)
    invalid_verification = compiler.verify_lock(invalid_path)
    assert not invalid_verification.valid
    assert any("CONFIG_TYPE_MISMATCH" in problem for problem in invalid_verification.problems)


def test_component_manifest_drift_requires_explicit_lock_update(component_world, tmp_path: Path) -> None:
    _register_catalog(component_world)
    compiler = component_world.compiler()
    run = _run(_preset_config())
    run_path = write_config_file(tmp_path / "run.yaml", run)
    lock_path = compiler.compile_file(run_path).write_lock(tmp_path / "run.lock.yaml")

    component_world.registry = ComponentRegistry()
    _register_catalog(component_world, policy_digest="9" * 64)
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_locked(run_path, lock_path)
    assert "LOCK_MISMATCH" in _codes(caught.value)


def test_preset_cannot_parameterize_or_hide_a_component_selection(component_world) -> None:
    _register_catalog(component_world)
    component_world.register(
        "model-preset://fastsim/parameterized-selection",
        "config_preset",
        defaults={
            "policy": {"use": _POLICY_ID},
            "transport": {"use": _TRANSPORT_ID},
        },
        semantics={
            "config_preset": {
                "schema": "fastsim-config-preset/1",
                "host": {"identity": _HOST_ID, "version": "0.2.0"},
                "parameters": {"policy": "policy.use"},
            }
        },
        config_schema={
            "type": "object",
            "properties": {"policy": {"type": "string"}},
            "additionalProperties": False,
        },
    )
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(
            _run(
                {
                    "preset": "model-preset://fastsim/parameterized-selection",
                    "params": {"policy": _TRANSPORT_ID},
                }
            )
        )
    assert "CONFIG_PRESET_PARAMETER_COMPONENT_SELECTION_FORBIDDEN" in _codes(caught.value)

    component_world.register(
        "model-preset://fastsim/hidden-selection",
        "config_preset",
        defaults={
            "policy": {"use": _POLICY_ID},
            "transport": {"use": _TRANSPORT_ID},
            "hidden": {"use": _POLICY_ID},
        },
        semantics={
            "config_preset": {
                "schema": "fastsim-config-preset/1",
                "host": {"identity": _HOST_ID, "version": "0.2.0"},
                "parameters": {},
            }
        },
    )
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run({"preset": "model-preset://fastsim/hidden-selection"}))
    assert "CONFIG_PRESET_UNDECLARED_COMPONENT_USE" in _codes(caught.value)


def test_preset_compiles_equivalently_from_yaml_json_and_toml(component_world, tmp_path: Path) -> None:
    _register_catalog(component_world)
    compiler = component_world.compiler()
    snapshots: list[dict] = []
    for suffix in ("yaml", "json", "toml"):
        path = write_config_file(
            tmp_path / f"run.{suffix}",
            _run(_preset_config(endpoint="tcp://127.0.0.1:9200")),
        )
        plugin = thaw(compiler.compile_file(path).execution_plan.plugins)["autonomy"]
        snapshots.append({"config": plugin["config"], "configuration": plugin["configuration"]})
    assert snapshots[0] == snapshots[1] == snapshots[2]


def test_dotted_component_paths_keep_config_and_join_paths_distinct(component_world, tmp_path: Path) -> None:
    _register_catalog(component_world)
    nested_host = "plugin://fastsim/nested-model"
    nested_preset = "model-preset://fastsim/nested-model"
    component_world.register(
        nested_host,
        "plugin",
        version="0.2.0",
        semantics={
            "plugin": {
                "configuration": {
                    "schema": "fastsim-plugin-configuration/1",
                    "components": ["stack.policy", "stack.transport"],
                },
                "role": "extension",
            }
        },
    )
    component_world.register(
        nested_preset,
        "config_preset",
        defaults={
            "stack": {
                "policy": {"use": _POLICY_ID},
                "transport": {"use": _TRANSPORT_ID},
            }
        },
        semantics={
            "config_preset": {
                "schema": "fastsim-config-preset/1",
                "host": {"identity": nested_host, "version": "0.2.0"},
                "parameters": {},
            }
        },
    )
    run = _run({"preset": nested_preset})
    run["plugins"]["autonomy"]["use"] = nested_host
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(run)
    plugin = thaw(compiled.execution_plan.plugins)["autonomy"]
    assert plugin["config"]["stack"]["policy"]["identity"] == _POLICY_ID
    assert set(plugin["configuration"]["components"]) == {"stack.policy", "stack.transport"}
    assert compiled.explain("plugins.autonomy.config.stack.policy.identity").origin["component"] == _POLICY_ID
    verification = compiler.verify_lock(compiled.write_lock(tmp_path / "nested.lock.yaml"))
    assert verification.valid, verification.problems


def test_plugin_without_configuration_declaration_keeps_legacy_private_config(component_world) -> None:
    component_world.register(
        "plugin://example/legacy-private-config",
        "plugin",
        defaults={"mode": "safe"},
        config_schema={
            "type": "object",
            "properties": {"mode": {"type": "string"}, "preset": {"type": "string"}},
            "additionalProperties": False,
        },
    )
    compiled = component_world.compiler().compile_mapping(
        {
            "schema": "fastsim/2",
            "name": "old-plugin",
            "backend": "pybullet",
            "scenario": {"scene": {}},
            "plugins": {
                "old": {
                    "use": "plugin://example/legacy-private-config",
                    "config": {"preset": "ordinary-business-value"},
                }
            },
        }
    )
    plugin = thaw(compiled.execution_plan.plugins)["old"]
    assert set(plugin) == {"access", "bindings", "component", "config", "requirements", "role", "session"}
    assert plugin["config"] == {"mode": "safe", "preset": "ordinary-business-value"}


def test_registry_admits_only_strict_generic_configuration_contracts(component_world) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register("model-adapter://example/not-a-config-component", "object")
    assert "COMPONENT_KIND_MISMATCH" in _codes(caught.value)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            "model-adapter://example/bad-digest",
            "config_component",
            semantics={
                "config_component": {
                    "schema": "fastsim-config-component/1",
                    "api_version": "fastsim-model-adapter/1",
                    "capability_digest": "sha256:not-a-digest",
                    "runtime": _runtime("bad-digest"),
                }
            },
        )
    assert "INVALID_CONFIG_COMPONENT_CAPABILITY_DIGEST" in _codes(caught.value)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            "plugin://example/overlapping-config-paths",
            "plugin",
            semantics={
                "plugin": {
                    "configuration": {
                        "schema": "fastsim-plugin-configuration/1",
                        "components": ["stack", "stack.policy"],
                    },
                    "role": "extension",
                }
            },
        )
    assert "OVERLAPPING_PLUGIN_CONFIGURATION_COMPONENT_PATH" in _codes(caught.value)
