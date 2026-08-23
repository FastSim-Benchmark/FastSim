from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from fastsim.cli import main
from fastsim.config import load_config_file, write_config_file


def _write_manifest(root: Path, manifest: dict[str, object]) -> tuple[Path, str]:
    identity = str(manifest["id"])
    path = root / f"{identity.replace('://', '-').replace('/', '-')}.yaml"
    text = yaml.safe_dump(manifest, sort_keys=True)
    path.write_text(text, encoding="utf-8")
    return path, hashlib.sha256(text.encode()).hexdigest()


def _write_project(root: Path) -> tuple[Path, dict[str, object]]:
    components = root / "components"
    components.mkdir(parents=True)
    asset = components / "cube.obj"
    asset.write_bytes(b"cube")

    object_manifest = {
        "schema": "fastsim-component/1",
        "id": "object://example/cube",
        "version": "1.4.0",
        "kind": "object",
        "variants": {
            "*": {
                "resources": {
                    "model": {
                        "uri": "cube.obj",
                        "format": "obj",
                        "role": "simulation",
                        "sha256": hashlib.sha256(b"cube").hexdigest(),
                    }
                }
            }
        },
    }
    scenario_manifest = {
        "schema": "fastsim-component/1",
        "id": "scenario://example/inspection",
        "version": "2.1.0",
        "kind": "scenario",
        "defaults": {
            "scene": {
                "objects": {
                    "cube": {
                        "use": "object://example/cube",
                        "pose": {"xyz_m": [0.25, 0.0, 0.5]},
                    }
                }
            },
            "behavior": {"program": "inspect"},
            "evaluation": {"success": {"kind": "visible"}},
        },
        "variants": {"*": {}},
    }
    plugin_manifest = {
        "schema": "fastsim-component/2",
        "id": "plugin://example/observer",
        "version": "1.2.3",
        "kind": "plugin",
        "semantics": {
            "plugin": {
                "bindings": {
                    "allowed_entity_kinds": ["articulation", "robot"],
                    "implicit": "scenario_aliases",
                    "mode": "dynamic",
                },
                "role": "data_consumer",
                "runtime": {
                    "api_version": "fastsim-plugin-runtime/1",
                    "distribution": "fastsim-example-observer",
                    "distribution_version": "1.2.3",
                    "entry_point": "fastsim.example.observer",
                    "value": "fastsim_example_observer:create_factory",
                },
                "services": {"optional": [], "required": []},
            }
        },
        "config_schema": {
            "type": "object",
            "properties": {"label": {"type": "string"}},
            "additionalProperties": False,
        },
        "variants": {"*": {}},
    }

    releases: dict[str, object] = {}
    for manifest in (object_manifest, scenario_manifest, plugin_manifest):
        path, digest = _write_manifest(components, manifest)
        releases[str(manifest["id"])] = {
            "stable": str(manifest["version"]),
            "releases": {
                str(manifest["version"]): {
                    "manifest": path.name,
                    "sha256": digest,
                }
            },
        }
    index = {
        "schema": "fastsim-registry-index/1",
        "components": releases,
    }
    (components / "index.yaml").write_text(yaml.safe_dump(index, sort_keys=True), encoding="utf-8")

    project_dir = root / ".fastsim"
    project_dir.mkdir()
    project = project_dir / "project.yaml"
    project.write_text(
        yaml.safe_dump(
            {
                "schema": "fastsim-project/1",
                "installed_packages": False,
                "cache_dir": ".fastsim/private-cache-token",
                "registries": [{"name": "local", "path": "components/index.yaml"}],
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return project, {
        "schema": "fastsim/2",
        "name": "materialize-cli",
        "backend": "pybullet",
        "scenario": {"use": "scenario://example/inspection"},
        "plugins": {
            "observer": {
                "use": "plugin://example/observer",
                "config": {"label": "acceptance"},
            }
        },
    }


@pytest.mark.parametrize(
    ("input_suffix", "output_suffix"),
    (("yaml", "json"), ("json", "toml"), ("toml", "yaml")),
)
def test_materialize_reference_supports_all_input_and_output_formats_and_recompiles(
    tmp_path: Path,
    capsys,
    input_suffix: str,
    output_suffix: str,
) -> None:
    project, run = _write_project(tmp_path)
    source = write_config_file(tmp_path / f"run.{input_suffix}", run)
    output = tmp_path / f"materialized.{output_suffix}"
    common = ["--project", str(project), "--json"]

    assert main(["config", "materialize", str(source), "--output", str(output), *common]) == 0
    response = json.loads(capsys.readouterr().out)
    assert response == {"ok": True, "output": str(output.resolve()), "schema": "fastsim/2"}

    materialized = load_config_file(output).data
    assert materialized["scenario"]["behavior"] == {"program": "inspect"}
    assert materialized["scenario"]["evaluation"] == {"success": {"kind": "visible"}}
    assert materialized["scenario"]["scene"]["objects"]["cube"]["use"] == "object://example/cube@1.4.0"
    assert materialized["plugins"]["observer"]["use"] == "plugin://example/observer@1.2.3"
    assert set(materialized["plugins"]["observer"]) == {"use", "access", "session", "bindings", "config"}

    assert main(["config", "validate", str(output), *common]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_materialize_inline_scenario_preserves_payload_and_canonicalizes_local_asset(
    tmp_path: Path,
    capsys,
) -> None:
    project, run = _write_project(tmp_path)
    asset = tmp_path / "local asset.obj"
    asset.write_bytes(b"inline")
    run["scenario"] = {
        "scene": {
            "objects": {
                "private": {
                    "asset": {
                        "uri": asset.name,
                        "format": "obj",
                    },
                    "scale": [1.0, 2.0, 3.0],
                }
            }
        },
        "behavior": {"program": "inline"},
    }
    source = write_config_file(tmp_path / "inline.yaml", run)
    output = tmp_path / "inline-materialized.json"

    assert (
        main(
            [
                "config",
                "materialize",
                str(source),
                "--output",
                str(output),
                "--project",
                str(project),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["ok"] is True
    text = output.read_text(encoding="utf-8")
    assert "%20" in text

    materialized = load_config_file(output).data
    assert materialized["scenario"]["behavior"] == {"program": "inline"}
    assert "evaluation" not in materialized["scenario"]
    entity = materialized["scenario"]["scene"]["objects"]["private"]
    assert entity["scale"] == [1.0, 2.0, 3.0]
    assert entity["asset"]["resources"]["model"]["uri"] == asset.resolve().as_uri()

    assert main(["config", "validate", str(output), "--project", str(project), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_materialize_rejects_secret_bearing_resource_uri_without_echo_or_output(tmp_path: Path, capsys) -> None:
    project, run = _write_project(tmp_path)
    asset = tmp_path / "secret.obj"
    asset.write_bytes(b"inline")
    run["scenario"] = {
        "scene": {
            "objects": {
                "private": {
                    "asset": {
                        "uri": f"file://uri-user:uri-password@localhost{asset}?token=uri-secret#uri-private",
                        "format": "obj",
                    }
                }
            }
        }
    }
    source = write_config_file(tmp_path / "secret.yaml", run)
    output = tmp_path / "must-not-exist.json"

    assert (
        main(
            [
                "config",
                "materialize",
                str(source),
                "--output",
                str(output),
                "--project",
                str(project),
                "--json",
            ]
        )
        == 2
    )
    response = capsys.readouterr().out
    assert "INVALID_RESOURCE_URI" in response
    for secret in ("uri-user", "uri-password", "token", "uri-secret", "uri-private"):
        assert secret not in response
    assert not output.exists()


@pytest.mark.parametrize(
    ("mutate", "expected_code"),
    (
        (lambda run: run.update({"scenario": {}}), "SCENARIO_SCENE_REQUIRED"),
        (lambda _run: None, "UNSUPPORTED_CONFIG_FORMAT"),
    ),
)
def test_materialize_failures_are_structured_and_leave_no_output(
    tmp_path: Path,
    capsys,
    mutate,
    expected_code: str,
) -> None:
    project, run = _write_project(tmp_path)
    mutate(run)
    source = write_config_file(tmp_path / "run.yaml", run)
    suffix = "yaml" if expected_code != "UNSUPPORTED_CONFIG_FORMAT" else "txt"
    output = tmp_path / f"materialized.{suffix}"

    assert (
        main(
            [
                "config",
                "materialize",
                str(source),
                "--output",
                str(output),
                "--project",
                str(project),
                "--json",
            ]
        )
        == 2
    )
    response = json.loads(capsys.readouterr().out)
    assert response["ok"] is False
    assert expected_code in {item["code"] for item in response["diagnostics"]}
    assert not output.exists()


def test_materialize_write_failure_is_structured_and_atomic(tmp_path: Path, capsys) -> None:
    project, run = _write_project(tmp_path)
    source = write_config_file(tmp_path / "run.yaml", run)
    blocking_parent = tmp_path / "not-a-directory"
    blocking_parent.write_text("block", encoding="utf-8")
    output = blocking_parent / "materialized.yaml"

    assert (
        main(
            [
                "config",
                "materialize",
                str(source),
                "--output",
                str(output),
                "--project",
                str(project),
                "--json",
            ]
        )
        == 2
    )
    response = json.loads(capsys.readouterr().out)
    assert response["ok"] is False
    assert {item["code"] for item in response["diagnostics"]} == {"CONFIG_WRITE_FAILED"}
    assert blocking_parent.read_text(encoding="utf-8") == "block"
    assert not output.exists()
