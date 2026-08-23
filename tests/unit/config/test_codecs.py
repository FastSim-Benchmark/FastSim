from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from fastsim.config import dump_config, load_config_file, load_config_text, write_config_file
from fastsim.diagnostics import ConfigCompileError


def _codes(error: ConfigCompileError) -> set[str]:
    return {item.code for item in error.diagnostics}


def _portable_run() -> dict:
    return {
        "schema": "fastsim/2",
        "name": "portable",
        "backend": "mujoco",
        "runtime": {"physics_hz": 120, "control_hz": 30, "seed": 7},
        "scenario": {
            "scene": {
                "objects": {
                    "cube": {
                        "use": "object://cube",
                        "pose": {"xyz_m": [1.0, 2.0, 3.0], "quat_xyzw": [0.0, 0.0, 0.0, 1.0]},
                        "scale": 0.2,
                    }
                }
            }
        },
    }


def test_yaml_json_toml_round_trip_share_one_portable_model(tmp_path: Path) -> None:
    original = _portable_run()
    for config_format, suffix in (("yaml", ".yaml"), ("json", ".json"), ("toml", ".toml")):
        path = tmp_path / f"run{suffix}"
        write_config_file(path, original, config_format=config_format)
        assert load_config_file(path).data == original


def test_compiler_accepts_json_and_toml_files(component_world, tmp_path: Path) -> None:
    component_world.register("object://cube", "object")
    original = _portable_run()
    compiler = component_world.compiler()
    yaml_path = write_config_file(tmp_path / "run.yaml", original)
    json_path = write_config_file(tmp_path / "run.json", original)
    toml_path = write_config_file(tmp_path / "run.toml", original)
    compiled = [compiler.compile_file(path) for path in (yaml_path, json_path, toml_path)]
    assert len({item.execution_plan.effective_sha256 for item in compiled}) == 1
    assert len({item.execution_plan.scenario.digest for item in compiled}) == 1
    assert len({item.execution_plan.digest for item in compiled}) == 3


def test_json_duplicate_nonfinite_and_syntax_errors_are_typed() -> None:
    with pytest.raises(ConfigCompileError) as caught:
        load_config_text('{"name": "one", "name": "two"}', config_format="json", source="run.json")
    assert _codes(caught.value) == {"DUPLICATE_KEY"}

    with pytest.raises(ConfigCompileError) as caught:
        load_config_text('{"value": NaN}', config_format="json", source="run.json")
    assert _codes(caught.value) == {"JSON_SYNTAX_ERROR"}

    with pytest.raises(ConfigCompileError) as caught:
        load_config_text('{"value":', config_format="json", source="run.json")
    assert _codes(caught.value) == {"JSON_SYNTAX_ERROR"}
    assert caught.value.diagnostics[0].location.line == 1


def test_toml_null_and_yaml_format_specific_values_are_not_silently_changed() -> None:
    with pytest.raises(ConfigCompileError) as caught:
        dump_config({"value": None}, config_format="toml")
    assert _codes(caught.value) == {"TOML_NULL_UNSUPPORTED"}

    with pytest.raises(ConfigCompileError) as caught:
        load_config_text("created: 2026-08-20\n", config_format="yaml", source="run.yaml")
    assert _codes(caught.value) == {"UNSUPPORTED_CONFIG_VALUE"}


def test_toml_null_diagnostic_uses_canonical_escaped_path() -> None:
    with pytest.raises(ConfigCompileError) as caught:
        dump_config({"behavior": {"a.b": None, "a": {"b": 1}}}, config_format="toml")

    diagnostic = caught.value.diagnostics[0]
    assert diagnostic.code == "TOML_NULL_UNSUPPORTED"
    assert diagnostic.path == r"behavior.a\.b"


def test_unknown_suffix_is_rejected_before_parsing(tmp_path: Path) -> None:
    path = tmp_path / "run.ini"
    path.write_text("name=run\n", encoding="utf-8")
    with pytest.raises(ConfigCompileError) as caught:
        load_config_file(path)
    assert _codes(caught.value) == {"UNSUPPORTED_CONFIG_FORMAT"}


def test_json_dump_is_standard_and_preserves_unicode() -> None:
    payload = dump_config({"name": "厨房", "enabled": True}, config_format="json")
    assert json.loads(payload) == {"name": "厨房", "enabled": True}


def test_direct_mapping_uses_the_same_portable_value_rules(component_world) -> None:
    run = _portable_run()
    run["created"] = date(2026, 8, 20)
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run, source="agent-request")
    assert _codes(caught.value) == {"UNSUPPORTED_CONFIG_VALUE"}
    assert caught.value.diagnostics[0].location.source == "agent-request"
