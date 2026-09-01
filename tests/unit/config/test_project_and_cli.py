from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from fastsim.cli import main
from fastsim.config import discover_project, load_config_file, load_project, write_config_file
from fastsim.config.user_settings import set_user_setting
from fastsim.diagnostics import ConfigCompileError

_ABSENT = object()


def _write_project(root: Path) -> tuple[Path, Path, Path]:
    components = root / "components"
    components.mkdir(parents=True)
    asset = components / "cube.bin"
    asset.write_bytes(b"cube")
    manifest = {
        "schema": "fastsim-component/1",
        "id": "object://cube",
        "version": "1.0.0",
        "kind": "object",
        "variants": {
            "*": {
                "resources": {
                    "model": {
                        "format": "binary",
                        "role": "simulation",
                        "sha256": hashlib.sha256(b"cube").hexdigest(),
                        "uri": "cube.bin",
                    }
                }
            }
        },
    }
    manifest_path = components / "cube.yaml"
    manifest_text = yaml.safe_dump(manifest, sort_keys=True)
    manifest_path.write_text(manifest_text, encoding="utf-8")
    index = {
        "schema": "fastsim-registry-index/1",
        "components": {
            "object://cube": {
                "stable": "1.0.0",
                "releases": {
                    "1.0.0": {
                        "manifest": "cube.yaml",
                        "sha256": hashlib.sha256(manifest_text.encode()).hexdigest(),
                    }
                },
            }
        },
    }
    index_path = components / "index.yaml"
    index_path.write_text(yaml.safe_dump(index, sort_keys=True), encoding="utf-8")
    project_dir = root / ".fastsim"
    project_dir.mkdir()
    project_path = project_dir / "project.yaml"
    project_path.write_text(
        yaml.safe_dump(
            {
                "schema": "fastsim-project/1",
                "installed_packages": False,
                "registries": [{"name": "local", "path": "components/index.yaml"}],
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    run = {
        "schema": "fastsim/2",
        "name": "cli",
        "backend": "isaaclab",
        "scenario": {"scene": {"objects": {"cube": {"use": "object://cube"}}}},
    }
    run_path = root / "runs" / "run.yaml"
    run_path.parent.mkdir()
    run_path.write_text(yaml.safe_dump(run, sort_keys=True), encoding="utf-8")
    changed_path = root / "runs" / "changed.yaml"
    run["scenario"]["scene"]["objects"]["cube"]["scale"] = 2
    changed_path.write_text(yaml.safe_dump(run, sort_keys=True), encoding="utf-8")
    return project_path, run_path, changed_path


def _write_plugin_policy_project(root: Path, limits=_ABSENT) -> tuple[Path, Path]:
    components = root / "components"
    components.mkdir(parents=True)
    manifest = {
        "schema": "fastsim-component/2",
        "id": "plugin://example/reader",
        "version": "1.0.0",
        "kind": "plugin",
        "semantics": {
            "plugin": {
                "role": "data_consumer",
                "bindings": {
                    "allowed_entity_kinds": ["articulation", "robot"],
                    "implicit": "scenario_aliases",
                    "mode": "dynamic",
                },
                "runtime": {
                    "api_version": "fastsim-plugin-runtime/1",
                    "distribution": "fastsim-plugin-reader",
                    "distribution_version": "1.0.0",
                    "entry_point": "fastsim.reader",
                    "value": "fastsim_plugin_reader:create_factory",
                },
                "services": {"optional": ["scene.query"], "required": []},
            }
        },
        "variants": {"*": {}},
    }
    manifest_path = components / "reader.yaml"
    manifest_text = yaml.safe_dump(manifest, sort_keys=True)
    manifest_path.write_text(manifest_text, encoding="utf-8")
    index = {
        "schema": "fastsim-registry-index/1",
        "components": {
            "plugin://example/reader": {
                "stable": "1.0.0",
                "releases": {
                    "1.0.0": {
                        "manifest": "reader.yaml",
                        "sha256": hashlib.sha256(manifest_text.encode()).hexdigest(),
                    }
                },
            }
        },
    }
    index_path = components / "plugin-index.yaml"
    index_path.write_text(yaml.safe_dump(index, sort_keys=True), encoding="utf-8")
    project_data = {
        "schema": "fastsim-project/1",
        "installed_packages": False,
        "registries": [{"name": "local", "path": "components/plugin-index.yaml"}],
    }
    if limits is not _ABSENT:
        project_data["plugin_access_limits"] = limits
    project_dir = root / ".fastsim"
    project_dir.mkdir()
    project_path = project_dir / "project.yaml"
    project_path.write_text(yaml.safe_dump(project_data, sort_keys=True), encoding="utf-8")
    run = {
        "schema": "fastsim/2",
        "name": "project-policy",
        "backend": "mujoco",
        "scenario": {"scene": {}},
        "plugins": {"reader": {"use": "plugin://example/reader"}},
    }
    run_path = root / "run.yaml"
    run_path.write_text(yaml.safe_dump(run, sort_keys=True), encoding="utf-8")
    return project_path, run_path


def test_project_discovery_is_nearest_exact_ancestor(tmp_path: Path) -> None:
    project, run, _ = _write_project(tmp_path)
    nested = run.parent / "nested" / "deeper"
    nested.mkdir(parents=True)
    assert discover_project(nested) == project
    context = load_project(run)
    assert context.root == tmp_path
    assert context.registry.resolve("object://cube", "mujoco").manifest.identity == "object://cube"


def test_project_configuration_supports_toml_and_rejects_ambiguous_files(tmp_path: Path) -> None:
    project, run, _ = _write_project(tmp_path)
    project_data = load_config_file(project).data
    project.unlink()
    toml_project = write_config_file(project.with_suffix(".toml"), project_data)
    assert discover_project(run) == toml_project
    assert load_project(run).registry.resolve("object://cube", "mujoco").manifest.identity == "object://cube"

    write_config_file(project, project_data)
    with pytest.raises(ConfigCompileError) as caught:
        discover_project(run)
    assert {item.code for item in caught.value.diagnostics} == {"AMBIGUOUS_PROJECT_CONFIG"}


def test_all_compiler_commands_and_format_conversion(tmp_path: Path, capsys) -> None:
    project, run, changed = _write_project(tmp_path)
    common = ["--project", str(project), "--json"]

    assert main(["config", "validate", str(run), *common]) == 0
    validated = json.loads(capsys.readouterr().out)
    assert validated["ok"] and len(validated["plan_digest"]) == 64

    assert main(["config", "expand", str(run), *common]) == 0
    expanded = json.loads(capsys.readouterr().out)
    assert expanded["scenario"]["scene"]["objects"]["cube"]["scale"] == [1.0, 1.0, 1.0]

    assert main(["config", "explain", str(run), "scenario.scene.objects.cube.scale", *common]) == 0
    explained = json.loads(capsys.readouterr().out)
    assert explained["path"] == "scenario.scene.objects.cube.scale"

    assert main(["config", "diff", str(run), str(changed), *common]) == 0
    differences = json.loads(capsys.readouterr().out)["differences"]
    assert {item["path"] for item in differences} == {
        "scenario.scene.objects.cube.scale.0",
        "scenario.scene.objects.cube.scale.1",
        "scenario.scene.objects.cube.scale.2",
    }

    lock = tmp_path / "accepted.lock"
    assert main(["config", "lock", str(run), "--output", str(lock), *common]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    assert lock.is_file()

    assert main(["config", "verify-lock", str(lock), *common]) == 0
    assert json.loads(capsys.readouterr().out)["valid"]

    converted = tmp_path / "converted.json"
    assert main(["config", "convert", str(run), "--to", "json", "--output", str(converted)]) == 0
    assert Path(capsys.readouterr().out.strip()) == converted
    assert json.loads(converted.read_text(encoding="utf-8"))["schema"] == "fastsim/2"
    assert main(["config", "validate", str(converted), *common]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]


def test_optional_user_registry_is_a_real_project_fallback(tmp_path: Path, monkeypatch, capsys) -> None:
    project, run, _ = _write_project(tmp_path)
    project_data = yaml.safe_load(project.read_text(encoding="utf-8"))
    project_data["registries"] = []
    project.write_text(yaml.safe_dump(project_data, sort_keys=True), encoding="utf-8")
    settings_path = tmp_path / "user-settings.toml"
    set_user_setting(
        "registries.sources",
        (str(tmp_path / "components" / "index.yaml"),),
        path=settings_path,
    )
    monkeypatch.setenv("FASTSIM_SETTINGS_FILE", str(settings_path))

    assert main(["config", "validate", str(run), "--project", str(project), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["backend"] == "isaaclab"


def test_cli_json_error_contract_and_backend_override(tmp_path: Path, capsys) -> None:
    project, run, _ = _write_project(tmp_path)
    assert main(["config", "validate", str(run), "--project", str(project), "--backend", "mujoco", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["backend"] == "mujoco"
    run.write_text("schema: legacy\nname: bad\nbackend: isaaclab\nscenario:\n  scene: {}\n", encoding="utf-8")
    assert main(["config", "validate", str(run), "--project", str(project), "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert {item["code"] for item in payload["diagnostics"]} == {"UNSUPPORTED_SCHEMA"}


def test_cli_human_error_goes_to_stderr(tmp_path: Path, capsys) -> None:
    project, run, _ = _write_project(tmp_path)
    run.write_text("schema: fastsim/2\nname: bad\nbackend: isaaclab\nscenario: []\n", encoding="utf-8")
    assert main(["config", "validate", str(run), "--project", str(project)]) == 2
    captured = capsys.readouterr()
    assert "SCENARIO_MAPPING_REQUIRED" in captured.err
    assert captured.out == ""


def test_cli_plan_boundary_errors_keep_json_exit_contract(tmp_path: Path, capsys) -> None:
    project, run, _ = _write_project(tmp_path)
    common = ["--project", str(project), "--json"]
    hostile_index = "scenario.scene.objects.cube.scale." + "9" * 5_000
    assert main(["config", "explain", str(run), hostile_index, *common]) == 2
    explained = json.loads(capsys.readouterr().out)
    assert {item["code"] for item in explained["diagnostics"]} == {"EXPLAIN_PATH_NOT_FOUND"}

    assert main(["config", "lock", str(run), "--output", "bad\0lock.yaml", *common]) == 2
    locked = json.loads(capsys.readouterr().out)
    assert {item["code"] for item in locked["diagnostics"]} == {"LOCK_WRITE_FAILED"}


def test_project_plugin_access_limits_absent_exact_and_empty_modes(tmp_path: Path) -> None:
    absent_root = tmp_path / "absent"
    absent_root.mkdir()
    _, absent_run = _write_plugin_policy_project(absent_root)
    absent_context = load_project(absent_run)
    assert absent_context.plugin_access_limits is None
    development = absent_context.compiler().compile_file(absent_run)
    assert development.execution_plan.plugins["reader"]["access"]["services"] == ("scene.query",)
    assert development.explain("plugins.reader.access").origin["policy_mode"] == "manifest_only_development"

    exact_root = tmp_path / "exact"
    exact_root.mkdir()
    _, exact_run = _write_plugin_policy_project(
        exact_root,
        {"plugin://example/reader": {"services": ["scene.query"]}},
    )
    exact_context = load_project(exact_run)
    assert exact_context.plugin_access_limits is not None
    exact = exact_context.compiler().compile_file(exact_run)
    assert exact.execution_plan.plugins["reader"]["access"]["services"] == ("scene.query",)
    assert exact.execution_plan.plugins["reader"]["access"]["observe"] == ()
    exact_origin = exact.explain("plugins.reader.access").origin
    assert exact_origin["policy_mode"] == "exact_identity_allowlist"
    assert exact_origin["policy_source"] == "project.plugin_access_limits"

    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    _, empty_run = _write_plugin_policy_project(empty_root, {})
    empty = load_project(empty_run).compiler().compile_file(empty_run)
    assert empty.execution_plan.plugins["reader"]["access"] == {
        "services": (),
        "control": {},
        "observe": (),
    }
    assert empty.explain("plugins.reader.access").origin["listed"] is False
    assert len({development.execution_plan.digest, exact.execution_plan.digest, empty.execution_plan.digest}) == 3


@pytest.mark.parametrize(
    "limits",
    [
        None,
        [],
        {"plugin://example/reader": None},
        {"plugin://example/reader": {"observe": ["bad channel"]}},
    ],
)
def test_project_plugin_access_limits_shape_is_strict(tmp_path: Path, limits) -> None:
    root = tmp_path / "invalid"
    root.mkdir()
    _, run = _write_plugin_policy_project(root, limits)
    with pytest.raises(ConfigCompileError):
        load_project(run)


@pytest.mark.parametrize(
    "operation",
    [
        lambda root: discover_project("bad\0start"),
        lambda root: load_project(root, project_file="bad\0project.yaml"),
        lambda root: load_project(root, extra_indexes=("bad\0index.yaml",), require_project=False),
    ],
)
def test_project_public_path_arguments_never_leak_native_value_error(tmp_path: Path, operation) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        operation(tmp_path)
    assert {diagnostic.code for diagnostic in caught.value.diagnostics} == {"INVALID_PROJECT_PATH"}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("trusted_roots", ["bad\0root"]),
        ("cache_dir", "bad\0cache"),
        ("registries", [{"path": "bad\0index.yaml"}]),
    ],
)
def test_project_configured_paths_reject_nul_before_filesystem_access(
    tmp_path: Path,
    field: str,
    value,
) -> None:
    project_dir = tmp_path / ".fastsim"
    project_dir.mkdir()
    project_path = project_dir / "project.yaml"
    project_path.write_text(
        yaml.safe_dump(
            {
                "schema": "fastsim-project/1",
                "installed_packages": False,
                field: value,
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigCompileError) as caught:
        load_project(project_path)
    assert {diagnostic.code for diagnostic in caught.value.diagnostics} == {"PORTABLE_STRING_INVALID_UNICODE"}
