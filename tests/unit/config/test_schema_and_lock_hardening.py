from __future__ import annotations

import copy
import math
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from fastsim.config.codecs import (
    dump_config,
    load_config_file,
    load_config_text,
    validate_config_mapping,
    write_config_file,
)
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import PlanLookupError, PlanWriteError, content_digest
from fastsim.plan.immutable import (
    MAX_PORTABLE_DEPTH,
    MAX_PORTABLE_INTEGER_BITS,
    MAX_PORTABLE_NODES,
    FrozenDict,
    PortableValueError,
    freeze,
)


def _codes(error: ConfigCompileError) -> set[str]:
    return {diagnostic.code for diagnostic in error.diagnostics}


def _register_schema_plugin(component_world, schema: dict[Any, Any]) -> None:
    component_world.register(
        "plugin://example/schema-probe",
        "plugin",
        semantics={"plugin": {"role": "extension"}},
        config_schema=schema,
    )


def _schema_run(config: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "schema": "fastsim/2",
        "name": "schema-probe",
        "backend": "isaaclab",
        "scenario": {"scene": {}},
        "plugins": {
            "probe": {
                "use": "plugin://example/schema-probe",
                "config": config or {},
            }
        },
    }


def test_malformed_numeric_bound_is_a_component_traced_diagnostic(component_world) -> None:
    _register_schema_plugin(
        component_world,
        {
            "type": "object",
            "properties": {"threshold": {"type": "number", "minimum": "zero"}},
            "additionalProperties": False,
        },
    )

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_schema_run({"threshold": 1.0}))

    diagnostic = next(item for item in caught.value.diagnostics if item.code == "INVALID_CONFIG_SCHEMA_BOUND")
    assert diagnostic.path == "plugins.probe.config.$schema.properties.threshold.minimum"
    assert "plugin://example/schema-probe" in diagnostic.message


@pytest.mark.parametrize(
    ("schema", "config", "expected_code"),
    [
        (
            {
                "type": "object",
                "properties": {
                    "samples": {
                        "type": "array",
                        "items": {"type": "number", "minimum": True},
                    }
                },
                "additionalProperties": False,
            },
            {"samples": [1]},
            "INVALID_CONFIG_SCHEMA_BOUND",
        ),
        (
            {
                "type": "object",
                "properties": {"name": {"type": "string", "pattern": "^[a-z]+$"}},
                "additionalProperties": False,
            },
            {"name": "ok"},
            "UNKNOWN_CONFIG_SCHEMA_KEYWORD",
        ),
        (
            {
                "type": "object",
                "properties": {"known": {"type": "string"}},
                "required": ["missing"],
            },
            {"known": "value"},
            "UNKNOWN_CONFIG_SCHEMA_REQUIRED_FIELD",
        ),
        (
            {"type": "object", "properties": {}, "additionalProperties": []},
            {},
            "INVALID_CONFIG_SCHEMA_KEYWORD",
        ),
        (
            {"type": "number", "enum": [True]},
            {},
            "INVALID_CONFIG_SCHEMA_ENUM_VALUE",
        ),
        (
            {"type": "number", "minimum": 2, "maximum": 1},
            {},
            "INVALID_CONFIG_SCHEMA_RANGE",
        ),
        (
            {"type": "number", "exclusiveMinimum": 1, "maximum": 1},
            {},
            "INVALID_CONFIG_SCHEMA_RANGE",
        ),
        (
            {"type": "string", "items": {"type": "string"}},
            {},
            "CONFIG_SCHEMA_KEYWORD_TYPE_MISMATCH",
        ),
        (
            {"type": "array", "items": []},
            {},
            "INVALID_CONFIG_SCHEMA",
        ),
    ],
)
def test_schema_dialect_rejects_adversarial_nested_shapes(
    component_world,
    schema: dict[str, Any],
    config: dict[str, Any],
    expected_code: str,
) -> None:
    _register_schema_plugin(component_world, schema)
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_schema_run(config))
    assert expected_code in _codes(caught.value)


def test_huge_integer_schema_bound_never_overflows(component_world) -> None:
    _register_schema_plugin(
        component_world,
        {
            "type": "object",
            "properties": {"threshold": {"type": "integer", "minimum": 10**400}},
            "additionalProperties": False,
        },
    )
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_schema_run({"threshold": 1}))
    assert "CONFIG_BELOW_MINIMUM" in _codes(caught.value)


def test_exclusive_minimum_is_supported_and_enforced(component_world) -> None:
    _register_schema_plugin(
        component_world,
        {
            "type": "object",
            "properties": {"timeout_s": {"type": "number", "exclusiveMinimum": 0.0}},
            "required": ["timeout_s"],
            "additionalProperties": False,
        },
    )

    component_world.compiler().compile_mapping(_schema_run({"timeout_s": 0.1}))
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_schema_run({"timeout_s": 0.0}))
    assert "CONFIG_NOT_ABOVE_EXCLUSIVE_MINIMUM" in _codes(caught.value)


def test_array_item_bounds_are_supported_at_both_inclusive_edges(component_world) -> None:
    _register_schema_plugin(
        component_world,
        {
            "type": "object",
            "properties": {
                "axes": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 2,
                    "maxItems": 4,
                }
            },
            "required": ["axes"],
            "additionalProperties": False,
        },
    )

    component_world.compiler().compile_mapping(_schema_run({"axes": [0.0, 1.0]}))
    component_world.compiler().compile_mapping(_schema_run({"axes": [0.0, 1.0, 2.0, 3.0]}))


@pytest.mark.parametrize(
    ("value", "expected_code"),
    [
        ([0.0], "CONFIG_BELOW_MIN_ITEMS"),
        ([0.0, 1.0, 2.0, 3.0, 4.0], "CONFIG_ABOVE_MAX_ITEMS"),
    ],
)
def test_array_item_bounds_have_distinct_value_diagnostics(
    component_world,
    value: list[float],
    expected_code: str,
) -> None:
    _register_schema_plugin(
        component_world,
        {
            "type": "object",
            "properties": {
                "axes": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 2,
                    "maxItems": 4,
                }
            },
            "required": ["axes"],
            "additionalProperties": False,
        },
    )

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_schema_run({"axes": value}))

    diagnostic = next(item for item in caught.value.diagnostics if item.code == expected_code)
    assert diagnostic.path == "plugins.probe.config.axes"
    assert diagnostic.actual == len(value)


@pytest.mark.parametrize(
    ("schema", "expected_code", "expected_path_suffix"),
    [
        ({"type": "array", "minItems": True}, "INVALID_CONFIG_SCHEMA_BOUND", ".minItems"),
        ({"type": "array", "minItems": 1.0}, "INVALID_CONFIG_SCHEMA_BOUND", ".minItems"),
        ({"type": "array", "minItems": -1}, "INVALID_CONFIG_SCHEMA_BOUND", ".minItems"),
        ({"type": "array", "maxItems": False}, "INVALID_CONFIG_SCHEMA_BOUND", ".maxItems"),
        ({"type": "array", "maxItems": "2"}, "INVALID_CONFIG_SCHEMA_BOUND", ".maxItems"),
        ({"type": "string", "minItems": 1}, "CONFIG_SCHEMA_KEYWORD_TYPE_MISMATCH", "$schema"),
        ({"type": "array", "minItems": 3, "maxItems": 2}, "INVALID_CONFIG_SCHEMA_RANGE", "$schema"),
    ],
)
def test_array_item_bound_schema_is_strict(
    component_world,
    schema: dict[str, Any],
    expected_code: str,
    expected_path_suffix: str,
) -> None:
    _register_schema_plugin(component_world, schema)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_schema_run([]))

    diagnostic = next(item for item in caught.value.diagnostics if item.code == expected_code)
    assert diagnostic.path.endswith(expected_path_suffix)


def test_unique_items_uses_canonical_portable_identity(component_world) -> None:
    _register_schema_plugin(
        component_world,
        {
            "type": "object",
            "properties": {
                "samples": {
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
                    "uniqueItems": True,
                }
            },
            "required": ["samples"],
            "additionalProperties": False,
        },
    )
    duplicate = [
        {"axes": {"joint_a": 0.1, "joint_b": 0.2}, "sequence": 4},
        {"sequence": 4, "axes": {"joint_b": 0.2, "joint_a": 0.1}},
    ]

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_schema_run({"samples": duplicate}))

    diagnostic = next(
        item for item in caught.value.diagnostics if item.code == "CONFIG_DUPLICATE_ARRAY_ITEM"
    )
    assert diagnostic.path == "plugins.probe.config.samples.1"
    assert diagnostic.actual == {"first_index": 0}


def test_unique_items_false_does_not_restrict_duplicates(component_world) -> None:
    _register_schema_plugin(
        component_world,
        {
            "type": "object",
            "properties": {
                "samples": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "uniqueItems": False,
                }
            },
            "required": ["samples"],
            "additionalProperties": False,
        },
    )

    component_world.compiler().compile_mapping(_schema_run({"samples": [1, 1]}))


@pytest.mark.parametrize(
    ("schema", "expected_code", "expected_path_suffix"),
    [
        ({"type": "array", "uniqueItems": 1}, "INVALID_CONFIG_SCHEMA_KEYWORD", ".uniqueItems"),
        ({"type": "array", "uniqueItems": "true"}, "INVALID_CONFIG_SCHEMA_KEYWORD", ".uniqueItems"),
        ({"type": "array", "uniqueItems": None}, "INVALID_CONFIG_SCHEMA_KEYWORD", ".uniqueItems"),
        ({"type": "string", "uniqueItems": True}, "CONFIG_SCHEMA_KEYWORD_TYPE_MISMATCH", "$schema"),
    ],
)
def test_unique_items_schema_is_strict(
    component_world,
    schema: dict[str, Any],
    expected_code: str,
    expected_path_suffix: str,
) -> None:
    _register_schema_plugin(component_world, schema)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_schema_run({}))

    diagnostic = next(item for item in caught.value.diagnostics if item.code == expected_code)
    assert diagnostic.path.endswith(expected_path_suffix)


@pytest.mark.parametrize("bound", [math.nan, math.inf, -math.inf])
def test_non_finite_manifest_schema_values_fail_as_typed_diagnostics(component_world, bound: float) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        _register_schema_plugin(component_world, {"type": "number", "minimum": bound})
    assert "FINITE_NUMBER_REQUIRED" in _codes(caught.value)


def test_non_string_manifest_schema_key_fails_as_typed_diagnostic(component_world) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        _register_schema_plugin(component_world, {"type": "object", 1: {}})
    assert "STRING_KEY_REQUIRED" in _codes(caught.value)


def _build_lock(component_world, minimal_run, tmp_path: Path):
    component_world.register("object://cube", "object", with_resource=True)
    component_world.register(
        "plugin://example/audit",
        "plugin",
        semantics={"plugin": {"role": "data_consumer"}},
        config_schema={
            "type": "object",
            "properties": {"label": {"type": "string"}},
            "additionalProperties": False,
        },
    )
    run = copy.deepcopy(minimal_run)
    run["plugins"] = {"audit": {"use": "plugin://example/audit", "config": {"label": "acceptance"}}}
    run_path = tmp_path / "run.yaml"
    run_path.write_text(yaml.safe_dump(run, sort_keys=True), encoding="utf-8")
    compiler = component_world.compiler()
    compiled = compiler.compile_file(run_path)
    return compiler, run_path, compiled.lock_dict()


def _rehash(lock: dict[str, Any]) -> None:
    plan = lock.get("plan")
    if isinstance(plan, dict):
        plan_without_digest = copy.deepcopy(plan)
        plan_without_digest.pop("digest", None)
        plan["digest"] = content_digest(plan_without_digest)
    lock["lock_digest"] = content_digest(
        {
            "plan": lock.get("plan"),
            "resource_locations": lock.get("resource_locations", []),
        }
    )


def _tamper(lock: dict[str, Any], case: str) -> None:
    plan = lock["plan"]
    plugin = plan["plugins"]["audit"]
    if case == "missing_plugins":
        del plan["plugins"]
    elif case == "extra_plan_field":
        plan["legacy"] = True
    elif case == "extra_plugin_field":
        plugin["priority"] = 100
    elif case == "wrong_plugin_block_type":
        plugin["requirements"] = []
    elif case == "unhashable_plugin_role":
        plugin["role"] = []
    elif case == "unhashable_binding_default":
        plugin["requirements"]["bindings"]["target"] = {
            "default": [],
            "kinds": ["object"],
            "required": False,
        }
    elif case == "missing_component_metadata":
        del plugin["component"]["manifest_sha256"]
    elif case == "wrong_component_identity":
        plugin["component"]["identity"] = "object://cube"
    elif case == "missing_plugin_runtime_field":
        component = next(item for item in plan["components"] if item["identity"] == "plugin://example/audit")
        del component["semantics"]["plugin"]["runtime"]["value"]
    elif case == "unknown_plugin_runtime_field":
        component = next(item for item in plan["components"] if item["identity"] == "plugin://example/audit")
        component["semantics"]["plugin"]["runtime"]["group"] = "fastsim.plugins"
    elif case == "bad_plugin_runtime_value":
        component = next(item for item in plan["components"] if item["identity"] == "plugin://example/audit")
        component["semantics"]["plugin"]["runtime"]["value"] = "module:factory [extra]"
    elif case == "wrong_resource_location_type":
        lock["resource_locations"][0]["local_path"] = []
    elif case == "wrong_plan_schema":
        plan["schema"] = "fastsim-execution-plan/999"
    else:  # pragma: no cover - protects the test table
        raise AssertionError(case)


@pytest.mark.parametrize(
    ("case", "problem_fragment"),
    [
        ("missing_plugins", "missing required field 'plugins'"),
        ("extra_plan_field", "unexpected field 'legacy'"),
        ("extra_plugin_field", "unexpected field 'priority'"),
        ("wrong_plugin_block_type", "requirements must be a mapping"),
        ("unhashable_plugin_role", "role must be one of"),
        ("unhashable_binding_default", "default must be null or 'control'"),
        ("missing_component_metadata", "missing required field 'manifest_sha256'"),
        ("wrong_component_identity", "canonical plugin:// identity"),
        ("missing_plugin_runtime_field", "runtime provenance field is required"),
        ("unknown_plugin_runtime_field", "runtime provenance contains an unknown field"),
        ("bad_plugin_runtime_value", "exact module:attribute"),
        ("wrong_resource_location_type", "local_path must be a non-empty string"),
        ("wrong_plan_schema", "fastsim-execution-plan/2"),
    ],
)
def test_rehashed_structural_lock_tamper_is_rejected(
    component_world,
    minimal_run,
    tmp_path: Path,
    case: str,
    problem_fragment: str,
) -> None:
    compiler, run_path, lock = _build_lock(component_world, minimal_run, tmp_path)
    _tamper(lock, case)
    _rehash(lock)
    lock_path = tmp_path / f"{case}.lock.yaml"
    lock_path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")

    verification = compiler.verify_lock(lock_path)
    assert not verification.valid
    assert any(problem_fragment in problem for problem in verification.problems)
    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_locked(run_path, lock_path)
    assert "LOCK_VERIFICATION_FAILED" in _codes(caught.value)


def test_rehashed_duplicate_resource_location_is_rejected_with_exact_path(
    component_world,
    minimal_run,
    tmp_path: Path,
) -> None:
    compiler, run_path, lock = _build_lock(component_world, minimal_run, tmp_path)
    lock["resource_locations"].append(copy.deepcopy(lock["resource_locations"][0]))
    _rehash(lock)
    lock_path = tmp_path / "duplicate-resource-location.lock.yaml"
    lock_path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")

    verification = compiler.verify_lock(lock_path)
    assert not verification.valid
    assert verification.problems == (
        "DUPLICATE_RESOURCE_LOCATION [lock.resource_locations.1]: resource locator duplicates "
        "lock.resource_locations.0",
        "resource locations do not exactly match plan resources",
    )
    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_locked(run_path, lock_path)
    assert _codes(caught.value) == {"LOCK_VERIFICATION_FAILED"}


def test_valid_shape_runtime_provenance_tamper_is_rejected_against_fresh_compilation(
    component_world,
    minimal_run,
    tmp_path: Path,
) -> None:
    compiler, run_path, lock = _build_lock(component_world, minimal_run, tmp_path)
    component = next(item for item in lock["plan"]["components"] if item["identity"] == "plugin://example/audit")
    component["semantics"]["plugin"]["runtime"]["entry_point"] = "example.audit.alternate"
    _rehash(lock)
    lock_path = tmp_path / "valid-runtime-tamper.lock.yaml"
    lock_path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")

    assert compiler.verify_lock(lock_path).valid
    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_locked(run_path, lock_path)
    assert "LOCK_MISMATCH" in _codes(caught.value)


def test_lock_huge_integer_and_mixed_key_probes_never_raise_native_errors(
    component_world, minimal_run, tmp_path: Path
) -> None:
    compiler, _, lock = _build_lock(component_world, minimal_run, tmp_path)
    lock["plan"]["plugins"]["audit"]["session"] = {"lease": {"timeout_s": 10**400}}
    _rehash(lock)
    huge_path = tmp_path / "huge.lock.yaml"
    huge_path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")
    huge_verification = compiler.verify_lock(huge_path)
    assert not huge_verification.valid
    assert any("positive finite number" in problem for problem in huge_verification.problems)

    lock["plan"][1] = "mixed-key"
    mixed_path = tmp_path / "mixed.lock.yaml"
    mixed_path.write_text(yaml.safe_dump(lock, sort_keys=False), encoding="utf-8")
    verification = compiler.verify_lock(mixed_path)
    assert not verification.valid
    assert any("STRING_KEY_REQUIRED" in problem for problem in verification.problems)


def _nested_mapping(depth: int) -> dict[str, Any]:
    value: Any = 0
    for _ in range(depth):
        value = {"next": value}
    assert isinstance(value, dict)
    return value


def _nested_yaml(depth: int) -> str:
    lines = []
    for index in range(depth):
        indentation = "  " * index
        lines.append(f"{indentation}k{index}:" if index < depth - 1 else f"{indentation}k{index}: 0")
    return "\n".join(lines) + "\n"


def test_portable_depth_boundary_is_exact_and_canonical() -> None:
    accepted = _nested_mapping(MAX_PORTABLE_DEPTH)
    validate_config_mapping(accepted)
    assert content_digest(accepted) == content_digest(copy.deepcopy(accepted))

    rejected = _nested_mapping(MAX_PORTABLE_DEPTH + 1)
    with pytest.raises(ConfigCompileError) as caught:
        validate_config_mapping(rejected)
    assert _codes(caught.value) == {"PORTABLE_VALUE_DEPTH_EXCEEDED"}
    with pytest.raises(PortableValueError) as portable:
        content_digest(rejected)
    assert portable.value.code == "PORTABLE_VALUE_DEPTH_EXCEEDED"


def test_yaml_depth_boundary_and_parser_recursion_are_typed() -> None:
    assert load_config_text(_nested_yaml(MAX_PORTABLE_DEPTH), config_format="yaml").data
    for depth in (MAX_PORTABLE_DEPTH + 1, 256, 512, 1_024):
        with pytest.raises(ConfigCompileError) as caught:
            load_config_text(_nested_yaml(depth), config_format="yaml", source="deep.yaml")
        assert _codes(caught.value) <= {"PORTABLE_VALUE_DEPTH_EXCEEDED", "YAML_VALUE_LIMIT_EXCEEDED"}


def test_portable_node_limit_is_exact_without_recursive_traversal() -> None:
    accepted = {"values": [None] * (MAX_PORTABLE_NODES - 2)}
    validate_config_mapping(accepted)
    rejected = {"values": [None] * (MAX_PORTABLE_NODES - 1)}
    with pytest.raises(ConfigCompileError) as caught:
        validate_config_mapping(rejected)
    assert _codes(caught.value) == {"PORTABLE_VALUE_NODE_LIMIT_EXCEEDED"}


@pytest.mark.parametrize("indirect", [False, True])
def test_direct_and_indirect_manifest_schema_cycles_are_typed(component_world, indirect: bool) -> None:
    schema: dict[str, Any] = {}
    if indirect:
        child = {"parent": schema}
        schema["child"] = child
    else:
        schema["self"] = schema
    with pytest.raises(ConfigCompileError) as caught:
        _register_schema_plugin(component_world, schema)
    assert _codes(caught.value) == {"PORTABLE_VALUE_CYCLE"}


def test_cyclic_run_config_defaults_and_canonical_digest_are_typed(component_world) -> None:
    cycle: dict[str, Any] = {}
    cycle["self"] = cycle
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register("object://cycle", "object", defaults=cycle)
    assert _codes(caught.value) == {"PORTABLE_VALUE_CYCLE"}

    _register_schema_plugin(component_world, {})
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_schema_run(cycle))
    assert _codes(caught.value) == {"PORTABLE_VALUE_CYCLE"}
    with pytest.raises(PortableValueError) as portable:
        content_digest(cycle)
    assert portable.value.code == "PORTABLE_VALUE_CYCLE"


def test_portable_integer_bit_boundary_is_stable() -> None:
    maximum = (1 << MAX_PORTABLE_INTEGER_BITS) - 1
    assert content_digest({"value": maximum}) == content_digest({"value": maximum})
    for value in (1 << MAX_PORTABLE_INTEGER_BITS, -(1 << MAX_PORTABLE_INTEGER_BITS)):
        with pytest.raises(ConfigCompileError) as caught:
            validate_config_mapping({"value": value})
        assert _codes(caught.value) == {"PORTABLE_INTEGER_OUT_OF_RANGE"}
        with pytest.raises(PortableValueError) as portable:
            content_digest({"value": value})
        assert portable.value.code == "PORTABLE_INTEGER_OUT_OF_RANGE"


@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("case", ["schema", "defaults", "manifest_session", "resource", "config", "run_session"])
def test_oversized_integers_in_manifest_and_run_paths_are_typed(component_world, sign: int, case: str) -> None:
    huge = sign * 10**5_000
    with pytest.raises(ConfigCompileError) as caught:
        if case == "schema":
            _register_schema_plugin(component_world, {"type": "number", "minimum": huge})
        elif case == "defaults":
            component_world.register("object://huge-default", "object", defaults={"value": huge})
        elif case == "manifest_session":
            component_world.register(
                "plugin://example/huge-session",
                "plugin",
                semantics={
                    "plugin": {
                        "role": "extension",
                        "session": {"defaults": {"lease": {"timeout_s": huge}}},
                    }
                },
            )
        elif case == "resource":
            component_world.register(
                "object://huge-resource",
                "object",
                variants={
                    "*": {
                        "resources": {
                            "model": {
                                "uri": "asset.bin",
                                "sha256": "0" * 64,
                                "role": "simulation",
                                "format": huge,
                            }
                        }
                    }
                },
            )
        else:
            _register_schema_plugin(component_world, {})
            run = _schema_run({"value": huge} if case == "config" else {})
            if case == "run_session":
                run["plugins"]["probe"]["session"] = {"lease": {"timeout_s": huge}}
            component_world.compiler().compile_mapping(run)
    assert _codes(caught.value) == {"PORTABLE_INTEGER_OUT_OF_RANGE"}


def test_oversized_integer_mapping_key_does_not_render_the_scalar(component_world) -> None:
    huge = 10**5_000
    with pytest.raises(ConfigCompileError) as caught:
        _register_schema_plugin(component_world, {huge: {}})
    diagnostic = caught.value.diagnostics[0]
    assert diagnostic.code == "STRING_KEY_REQUIRED"
    assert diagnostic.actual == "int"


@pytest.mark.parametrize("config_format", ["yaml", "json", "toml"])
@pytest.mark.parametrize("digits", [5_001, 10_001])
def test_text_codecs_reject_hostile_integer_tokens_without_native_errors(config_format: str, digits: int) -> None:
    scalar = "9" * digits
    text = f"value: {scalar}\n" if config_format == "yaml" else f'{{"value": {scalar}}}'
    if config_format == "toml":
        text = f"value = {scalar}\n"
    with pytest.raises(ConfigCompileError) as caught:
        load_config_text(text, config_format=config_format)
    assert caught.value.diagnostics


@pytest.mark.parametrize("value", ["\ud800", "\udfff"])
def test_lone_unicode_surrogates_in_values_and_keys_are_typed(value: str) -> None:
    for payload in ({"value": value}, {value: "value"}):
        with pytest.raises(ConfigCompileError) as caught:
            validate_config_mapping(payload)
        assert _codes(caught.value) == {"PORTABLE_STRING_INVALID_UNICODE"}
        with pytest.raises(ConfigCompileError):
            dump_config(payload, config_format="json")


def test_valid_emoji_and_json_surrogate_pair_share_one_digest() -> None:
    parsed = load_config_text('{"value": "\\ud83d\\ude00"}', config_format="json").data
    assert parsed == {"value": "😀"}
    assert content_digest(parsed) == content_digest({"value": "😀"})


def test_frozendict_and_sequence_subclass_fail_with_portable_errors() -> None:
    class BadList(list):
        def __iter__(self):
            raise TypeError("hostile iterator")

    with pytest.raises(PortableValueError) as mapping_error:
        FrozenDict({"valid": 1, 2: 3})
    assert mapping_error.value.code == "STRING_KEY_REQUIRED"
    with pytest.raises(PortableValueError) as sequence_error:
        freeze({"items": BadList([1])})
    assert sequence_error.value.code == "PORTABLE_VALUE_INSPECTION_FAILED"


@pytest.mark.parametrize("value", [10**400, -(10**400)])
@pytest.mark.parametrize("field", ["runtime", "scale", "pose", "joint"])
def test_float_backed_run_fields_reject_unrepresentable_portable_integers(
    component_world, minimal_run, value: int, field: str
) -> None:
    if field == "joint":
        component_world.register(
            "robot://arm",
            "robot",
            semantics={"joints": ["joint1"], "links": [], "frames": [], "groups": {"arm": ["joint1"]}},
        )
        run = {
            "schema": "fastsim/2",
            "name": "huge-joint",
            "backend": "isaaclab",
            "scenario": {
                "scene": {"robots": {"arm": {"use": "robot://arm", "initial_state": {"joints": {"joint1": value}}}}}
            },
        }
    else:
        component_world.register("object://cube", "object")
        run = copy.deepcopy(minimal_run)
        if field == "runtime":
            run["runtime"] = {"physics_hz": value}
        elif field == "scale":
            run["scenario"]["scene"]["objects"]["cube"]["scale"] = value
        else:
            run["scenario"]["scene"]["objects"]["cube"]["pose"] = {
                "xyz_m": [value, 0, 0],
                "quat_xyzw": [0, 0, 0, 1],
            }
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)
    assert {"FINITE_NUMBER_REQUIRED", "POSITIVE_NUMBER_REQUIRED"} & _codes(caught.value)


def test_extreme_finite_rate_ratio_is_diagnostic_not_overflow(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"physics_hz": 1e308, "control_hz": 5e-324, "rate_policy": "exact"}
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(minimal_run)
    assert "INEXACT_CONTROL_RATE" in _codes(caught.value)


def test_unhashable_rate_policy_and_plugin_role_are_typed(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"rate_policy": []}
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(minimal_run)
    assert "INVALID_RATE_POLICY" in _codes(caught.value)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            "plugin://example/bad-role",
            "plugin",
            semantics={"plugin": {"role": []}},
        )
    assert "INVALID_PLUGIN_ROLE" in _codes(caught.value)


@pytest.mark.parametrize(
    "backend_capabilities",
    [42, {"isaaclab": 1}, {"isaaclab": ["rigid_body", 2]}, {1: ["rigid_body"]}],
)
def test_programmatic_backend_capabilities_are_typed(component_world, backend_capabilities: Any) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler(backend_capabilities=backend_capabilities)
    assert _codes(caught.value) == {"INVALID_BACKEND_CAPABILITIES"}


def test_derived_execution_plan_node_amplification_is_typed(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {
        "rate_policy": "accumulate",
        "sensor_hz": {f"sensor_{index}": 30 for index in range(30_000)},
    }
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(minimal_run)
    assert _codes(caught.value) == {"COMPILED_VALUE_LIMIT_EXCEEDED"}


@pytest.mark.parametrize("index", ["9" * 5_000, "²"])
def test_override_list_indices_are_ascii_and_length_bounded(component_world, minimal_run, index: str) -> None:
    component_world.register("object://cube", "object")
    minimal_run["scenario"]["scene"]["objects"]["cube"]["pose"] = {
        "xyz_m": [0, 0, 0],
        "quat_xyzw": [0, 0, 0, 1],
    }
    minimal_run["overrides"] = [
        {"path": f"scenario.scene.objects.cube.pose.xyz_m.{index}", "value": 1},
    ]
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(minimal_run)
    assert "OVERRIDE_PATH_NOT_FOUND" in _codes(caught.value)


@pytest.mark.parametrize("uri", ["a\0b", "https://[", "https://example.com:bad/x", "a" * 5_000])
def test_manifest_resource_uri_is_rejected_before_resolver(component_world, uri: str) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            "object://bad-resource",
            "object",
            variants={
                "*": {
                    "resources": {
                        "model": {
                            "uri": uri,
                            "sha256": "0" * 64,
                            "role": "simulation",
                            "format": "usd",
                        }
                    }
                }
            },
        )
    expected = "PORTABLE_STRING_INVALID_UNICODE" if "\0" in uri else "INVALID_RESOURCE_URI"
    assert expected in _codes(caught.value)


@pytest.mark.parametrize(
    "variant",
    [
        {"capabilities": [[]]},
        {"requires": 1},
        {"semantics": []},
        {"defaults": []},
    ],
)
def test_manifest_variant_wrong_types_fail_at_registration(component_world, variant: dict[str, Any]) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register("object://bad-variant", "object", variants={"*": variant})
    assert caught.value.diagnostics


def test_prebuilt_manifest_is_revalidated_and_digest_bound(component_world) -> None:
    manifest = component_world.register("object://prebuilt", "object")
    cycle: dict[str, Any] = {}
    cycle["self"] = cycle
    with pytest.raises(ConfigCompileError) as caught:
        component_world.registry.register(replace(manifest, config_schema=cycle))
    assert "PORTABLE_VALUE_CYCLE" in _codes(caught.value)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.registry.register(replace(manifest, digest="0" * 64))
    assert "INVALID_COMPONENT_MANIFEST_DIGEST" in _codes(caught.value)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.registry.register(42)
    assert "INVALID_COMPONENT_MANIFEST_OBJECT" in _codes(caught.value)


@pytest.mark.parametrize("alias,target", [("bad", "object://valid"), ("object://alias", "bad")])
def test_invalid_aliases_are_typed(component_world, alias: str, target: str) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.registry.register_alias(alias, target)
    assert _codes(caught.value) == {"INVALID_COMPONENT_ALIAS"}


def test_huge_component_version_selector_is_typed(component_world) -> None:
    component_world.register("object://example/x", "object")
    with pytest.raises(ConfigCompileError) as caught:
        component_world.registry.resolve("object://example/x@" + "9" * 5_000, "isaaclab")
    assert _codes(caught.value) == {"INVALID_COMPONENT_REFERENCE"}


@pytest.mark.parametrize("source", ["https://[", "https://example.com:bad/x", "bad\0source"])
def test_manifest_source_metadata_is_safe(component_world, source: str) -> None:
    manifest = {
        "schema": "fastsim-component/1",
        "id": "object://source-probe",
        "version": "1.0.0",
        "kind": "object",
        "variants": {"*": {}},
    }
    with pytest.raises(ConfigCompileError) as caught:
        component_world.registry.register(manifest, source=source)
    assert caught.value.diagnostics


def test_invalid_utf8_and_nul_paths_are_typed(component_world, tmp_path: Path) -> None:
    invalid_config = tmp_path / "invalid.yaml"
    invalid_config.write_bytes(b"\xff\xfe")
    with pytest.raises(ConfigCompileError) as caught:
        load_config_file(invalid_config)
    assert _codes(caught.value) == {"CONFIG_READ_FAILED"}
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_file("bad\0path.yaml")
    assert _codes(caught.value) == {"CONFIG_READ_FAILED"}

    invalid_lock = tmp_path / "invalid.lock.yaml"
    invalid_lock.write_bytes(b"\xff\xfe")
    verification = component_world.compiler().verify_lock(invalid_lock)
    assert not verification.valid
    assert any("LOCK_READ_FAILED" in problem for problem in verification.problems)
    assert not component_world.compiler().verify_lock("bad\0lock.yaml").valid


def test_explain_indices_and_output_paths_never_leak_native_errors(
    component_world, minimal_run, tmp_path: Path
) -> None:
    component_world.register("object://cube", "object")
    minimal_run["scenario"]["scene"]["objects"]["cube"]["scale"] = [1, 1, 1]
    compiled = component_world.compiler().compile_mapping(minimal_run)
    assert compiled.explain("scenario.scene.objects.cube.scale.2").value == 1.0
    for path in ("scenario.scene.objects.cube.scale." + "9" * 5_000, "scenario.scene.objects.cube.scale.²"):
        with pytest.raises(PlanLookupError) as caught:
            compiled.explain(path)
        assert caught.value.code == "EXPLAIN_PATH_NOT_FOUND"

    with pytest.raises(ConfigCompileError) as caught:
        write_config_file("bad\0run.yaml", minimal_run)
    assert _codes(caught.value) == {"CONFIG_WRITE_FAILED"}
    with pytest.raises(PlanWriteError) as caught:
        compiled.write_lock("bad\0run.lock.yaml")
    assert caught.value.code == "LOCK_WRITE_FAILED"


def test_registry_index_release_digest_type_is_validated(component_world, tmp_path: Path) -> None:
    index = {
        "schema": "fastsim-registry-index/1",
        "components": {
            "object://indexed": {
                "stable": "1.0.0",
                "releases": {"1.0.0": {"manifest": "missing.yaml", "sha256": True}},
            }
        },
    }
    index_path = tmp_path / "index.yaml"
    index_path.write_text(yaml.safe_dump(index), encoding="utf-8")
    with pytest.raises(ConfigCompileError) as caught:
        component_world.registry.load_index(index_path, resolver=component_world.resolver)
    assert _codes(caught.value) == {"INVALID_RELEASE_ENTRY"}


def _lock_with_raw_scalar(lock: dict[str, Any], target: str, scalar: str) -> str:
    sentinel = "HOSTILE_INTEGER_SENTINEL"
    plugin = lock["plan"]["plugins"]["audit"]
    if target == "config":
        plugin["config"]["hostile"] = sentinel
    elif target == "session":
        plugin["session"] = {"lease": {"timeout_s": sentinel}}
    elif target == "defaults":
        component = next(item for item in lock["plan"]["components"] if item["identity"] == "plugin://example/audit")
        component["defaults"]["hostile"] = sentinel
    elif target == "resource":
        lock["resource_locations"][0]["local_path"] = sentinel
    else:  # pragma: no cover
        raise AssertionError(target)
    payload = yaml.safe_dump(lock, sort_keys=True)
    assert sentinel in payload
    return payload.replace(sentinel, scalar)


@pytest.mark.parametrize("target", ["config", "session", "defaults", "resource"])
@pytest.mark.parametrize("sign", ["", "-"])
@pytest.mark.parametrize("digits", [5_001, 10_001])
def test_lock_huge_integer_paths_are_always_invalid(
    component_world, minimal_run, tmp_path: Path, target: str, sign: str, digits: int
) -> None:
    compiler, _, lock = _build_lock(component_world, minimal_run, tmp_path)
    lock_path = tmp_path / f"huge-{target}-{sign or 'positive'}-{digits}.lock.yaml"
    lock_path.write_text(_lock_with_raw_scalar(lock, target, sign + "9" * digits), encoding="utf-8")
    verification = compiler.verify_lock(lock_path)
    assert not verification.valid
    assert verification.problems


@pytest.mark.parametrize("depth", [256, 512, 1_024])
def test_deep_lock_yaml_is_invalid_without_native_recursion(component_world, tmp_path: Path, depth: int) -> None:
    nested = _nested_yaml(depth)
    lock_path = tmp_path / f"deep-{depth}.lock.yaml"
    lock_path.write_text(
        "schema: fastsim-lock/2\nattack:\n" + "\n".join(f"  {line}" for line in nested.splitlines()),
        encoding="utf-8",
    )
    verification = component_world.compiler().verify_lock(lock_path)
    assert not verification.valid
    assert verification.problems


def test_lock_unsafe_local_paths_are_structurally_invalid(component_world, minimal_run, tmp_path: Path) -> None:
    compiler, _, lock = _build_lock(component_world, minimal_run, tmp_path)
    for index, local_path in enumerate(("a" * 5_000, "bad\0path", "relative/cache/model.onnx")):
        candidate = copy.deepcopy(lock)
        candidate["resource_locations"][0]["local_path"] = local_path
        if "\0" not in local_path:
            _rehash(candidate)
        lock_path = tmp_path / f"bad-path-{index}.lock.yaml"
        lock_path.write_text(yaml.safe_dump(candidate), encoding="utf-8")
        verification = compiler.verify_lock(lock_path)
        assert not verification.valid
        assert any("portable path length" in problem for problem in verification.problems)
        if "\0" in local_path:
            assert any("outside the portable configuration model" in problem for problem in verification.problems)
