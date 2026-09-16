from __future__ import annotations

import json
import os
import sys
import time
from argparse import Namespace
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from fastsim import cli, cli_outputs
from fastsim.cli_outputs import OutputCommandError
from fastsim.config.user_settings import load_user_settings, set_user_setting


@pytest.fixture(autouse=True)
def isolated_user_settings(tmp_path: Path, monkeypatch) -> None:
    """Keep ambient user settings and output overrides out of CLI tests."""
    monkeypatch.setenv("FASTSIM_SETTINGS_FILE", str(tmp_path / "user-settings.toml"))
    monkeypatch.delenv("FASTSIM_OUTPUT_ROOT", raising=False)


def test_settings_cli_absence_does_not_create_state(tmp_path: Path, monkeypatch, capsys) -> None:
    selected = tmp_path / "settings" / "config.toml"
    monkeypatch.setenv("FASTSIM_SETTINGS_FILE", str(selected))

    assert cli.main(["settings", "path", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"exists": False, "ok": True, "path": str(selected)}
    assert cli.main(["settings", "list", "--effective", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["exists"] is False
    assert all(item["source"] == "default" and item["value"] is None for item in payload["settings"])
    assert not selected.exists()
    assert not selected.parent.exists()


def test_settings_cli_set_get_export_import_unset_and_reset(tmp_path: Path, monkeypatch, capsys) -> None:
    selected = tmp_path / "settings.toml"
    monkeypatch.setenv("FASTSIM_SETTINGS_FILE", str(selected))
    output = tmp_path / "export.yaml"

    assert cli.main(["settings", "set", "outputs.root", str(tmp_path / "runs"), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["updated"]
    assert cli.main(["settings", "get", "outputs.root", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["source"] == "user_config"
    assert cli.main(["settings", "export", "--to", "yaml", "--output", str(output), "--json"]) == 0
    capsys.readouterr()
    assert output.is_file()

    assert cli.main(["settings", "reset", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["removed"]
    assert cli.main(["settings", "import", str(output), "--replace", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["keys"] == ["outputs.root"]
    assert cli.main(["settings", "unset", "outputs.root", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["removed"]
    assert not selected.exists()


def test_output_root_default_is_unchanged_when_settings_are_absent(tmp_path: Path, monkeypatch, capsys) -> None:
    settings = tmp_path / "missing.toml"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FASTSIM_SETTINGS_FILE", str(settings))

    assert cli.main(["outputs", "root", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "exists": False,
        "ok": True,
        "root": str((tmp_path / "outputs").resolve()),
        "source": "default",
    }
    assert not settings.exists()
    assert not (tmp_path / "outputs").exists()


def test_outputs_list_stats_clean_and_remove_are_bounded(tmp_path: Path, monkeypatch, capsys) -> None:
    root = tmp_path / "outputs"
    nested = root / "run-a"
    nested.mkdir(parents=True)
    complete = nested / "episode.fsr"
    complete.write_bytes(b"FSR")
    incomplete = nested / ".episode.fsr.tx.incomplete"
    incomplete.write_bytes(b"partial")
    old = time.time() - 48 * 3600
    os.utime(incomplete, (old, old))
    outside = tmp_path / "outside.fsr"
    outside.write_bytes(b"outside")
    (root / "escape.fsr").symlink_to(outside)
    monkeypatch.setenv("FASTSIM_OUTPUT_ROOT", str(root))
    monkeypatch.setenv("FASTSIM_SETTINGS_FILE", str(tmp_path / "missing.toml"))

    assert cli.main(["outputs", "list", "--sort", "name", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [item["status"] for item in listed["artifacts"]] == ["incomplete", "complete"]
    assert all("escape" not in item["path"] for item in listed["artifacts"])
    assert cli.main(["outputs", "remove", "escape.fsr", "--yes", "--json"]) == 3
    capsys.readouterr()
    assert outside.exists()

    assert cli.main(["outputs", "stats", "--json"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["artifacts"] == {"complete": 1, "incomplete": 1, "total": 2}

    assert cli.main(["outputs", "clean", "--older-than-hours", "24", "--json"]) == 3
    assert "repeat with --yes" in json.loads(capsys.readouterr().out)["message"]
    assert cli.main(["outputs", "clean", "--older-than-hours", "24", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["removed"] == 1
    assert not incomplete.exists()

    assert cli.main(["outputs", "remove", "run-a/episode.fsr", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["removed"]
    assert not complete.exists()
    assert outside.exists()


def test_relative_output_target_cannot_escape_root(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "outputs"
    root.mkdir()
    (tmp_path / "outside.fsr").write_bytes(b"outside")
    monkeypatch.setenv("FASTSIM_OUTPUT_ROOT", str(root))
    monkeypatch.setenv("FASTSIM_SETTINGS_FILE", str(tmp_path / "missing.toml"))

    assert cli.main(["outputs", "remove", "../outside.fsr", "--yes", "--json"]) == 3


def test_outputs_inspect_verify_and_open_delegate_to_optional_viewer(tmp_path: Path, monkeypatch, capsys) -> None:
    root = tmp_path / "outputs"
    root.mkdir()
    recording = root / "episode.fsr"
    recording.write_bytes(b"synthetic")
    monkeypatch.setenv("FASTSIM_OUTPUT_ROOT", str(root))
    monkeypatch.setenv("FASTSIM_SETTINGS_FILE", str(tmp_path / "missing.toml"))

    class Document:
        @classmethod
        def open(cls, path):
            assert path == recording.resolve()
            return cls()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def inspect(self, *, gap_detail_limit):
            return {
                "file": {"name": "episode.fsr", "size_bytes": 9},
                "integrity": {"completion": "complete", "validated": True},
                "gaps": {"details": [], "details_truncated": False},
            }

    monkeypatch.setattr("fastsim.cli_outputs._viewer_document_type", lambda: Document)
    assert cli.main(["outputs", "inspect", "episode.fsr", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["integrity"]["validated"]
    assert cli.main(["outputs", "verify", "episode.fsr", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]

    observed: list[list[str]] = []
    monkeypatch.setattr(
        "fastsim.cli_outputs._open_viewer", lambda path, args, settings: observed.append([str(path)]) or 0
    )
    assert cli.main(["outputs", "open", "episode.fsr", "--no-browser"]) == 0
    assert observed == [[str(recording.resolve())]]


def test_output_command_errors_have_stable_public_type() -> None:
    payload = cli._portable_cli_error(OutputCommandError("bounded failure"))
    assert payload["error_type"] == "OutputCommandError"


def test_compiler_consumes_optional_deployment_preferences_with_explicit_precedence(
    tmp_path: Path, monkeypatch
) -> None:
    settings_path = tmp_path / "settings.toml"
    registry = tmp_path / "registry.yaml"
    cache = tmp_path / "cache"
    set_user_setting("registries.sources", (str(registry),), path=settings_path)
    set_user_setting("paths.cache_root", (str(cache),), path=settings_path)
    set_user_setting("network.offline", ("true",), path=settings_path)
    set_user_setting("network.timeout_s", ("9.5",), path=settings_path)
    monkeypatch.setenv("FASTSIM_SETTINGS_FILE", str(settings_path))
    observed = {}
    compiler = object()

    def load_project(*args, **kwargs):
        observed["args"] = args
        observed["kwargs"] = kwargs
        return SimpleNamespace(compiler=lambda: compiler, registry=SimpleNamespace(), resolver=object(), root=tmp_path)

    monkeypatch.setattr(cli, "load_project", load_project)
    args = Namespace(
        project=None,
        registry=[],
        offline=False,
        online=False,
        cache_root=None,
        network_timeout=None,
    )
    assert cli._compiler(args, tmp_path / "run.yaml") is compiler
    assert observed["kwargs"]["extra_indexes"] == (registry.resolve(),)
    assert observed["kwargs"]["default_cache_dir"] == str(cache.resolve())
    assert observed["kwargs"]["offline_override"] is True
    assert observed["kwargs"]["resolver_timeout_seconds"] == 9.5

    args.cache_root = tmp_path / "explicit-cache"
    args.network_timeout = 3.0
    args.offline = True
    assert cli._compiler(args, tmp_path / "run.yaml") is compiler
    assert observed["kwargs"]["default_cache_dir"] == args.cache_root
    assert observed["kwargs"]["resolver_timeout_seconds"] == 3.0
    assert observed["kwargs"]["offline_override"] is True

    args.offline = False
    args.online = True
    assert cli._compiler(args, tmp_path / "run.yaml") is compiler
    assert observed["kwargs"]["offline_override"] is False


def test_remote_registry_token_is_read_from_environment_and_scoped_to_origin(tmp_path: Path, monkeypatch) -> None:
    settings_path = tmp_path / "settings.toml"
    digest = "b" * 64
    source = f"https://registry.example/index.yaml#sha256={digest}"
    set_user_setting("registries.sources", (source,), path=settings_path)
    set_user_setting("credentials.registry_token_env", ("TEST_REGISTRY_TOKEN",), path=settings_path)
    monkeypatch.setenv("FASTSIM_SETTINGS_FILE", str(settings_path))
    monkeypatch.setenv("TEST_REGISTRY_TOKEN", "secret-value")
    loads = []
    registry = SimpleNamespace(load_index_uri=lambda *args, **kwargs: loads.append((args, kwargs)))
    compiler = object()
    observed = {}

    def load_project(*args, **kwargs):
        observed.update(kwargs)
        return SimpleNamespace(compiler=lambda: compiler, registry=registry, resolver="resolver", root=tmp_path)

    monkeypatch.setattr(cli, "load_project", load_project)
    args = Namespace(project=None, registry=[], offline=False, online=False, cache_root=None, network_timeout=None)
    assert cli._compiler(args, tmp_path / "run.yaml") is compiler
    assert observed["bearer_tokens_by_origin"] == {"https://registry.example": "secret-value"}
    assert loads[0][1]["sha256"] == digest
    assert loads[0][1]["provider"] == "user:0"
    assert "secret-value" not in settings_path.read_text(encoding="utf-8")


def test_operator_environment_is_inert_when_absent_and_applies_explicit_preferences(
    tmp_path: Path, monkeypatch
) -> None:
    missing = tmp_path / "missing.toml"
    settings = load_user_settings(missing)
    args = Namespace(command="run", gpus=None)
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    before_temp = cli.tempfile.tempdir
    monkeypatch.setattr(cli.tempfile, "tempdir", before_temp)
    cli._prepare_operator_environment(args, settings)
    assert "CUDA_VISIBLE_DEVICES" not in os.environ
    assert cli.tempfile.tempdir == before_temp

    selected = tmp_path / "settings.toml"
    set_user_setting("paths.temp_root", (str(tmp_path / "temporary"),), path=selected)
    set_user_setting("compute.gpu_ids", ("1", "3"), path=selected)
    configured = load_user_settings(selected)
    cli._prepare_operator_environment(args, configured)
    assert os.environ["CUDA_VISIBLE_DEVICES"] == "1,3"
    assert cli.tempfile.tempdir == str((tmp_path / "temporary").resolve())


def test_server_status_uses_configured_default_url(tmp_path: Path, monkeypatch, capsys) -> None:
    settings_path = tmp_path / "settings.toml"
    set_user_setting("server.default_url", ("http://127.0.0.1:8010",), path=settings_path)
    monkeypatch.setenv("FASTSIM_SETTINGS_FILE", str(settings_path))
    monkeypatch.setattr(
        "fastsim.cli_server._get_health",
        lambda base, path, timeout: {
            "body": {"status": "ready"},
            "reachable": True,
            "status_code": 200,
            "url": f"{base}{path}",
        },
    )
    assert cli.main(["server", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ready_now"] is True
    assert payload["url"] == "http://127.0.0.1:8010"
    assert payload["url_source"] == "user_config"


def test_outputs_open_forwards_viewer_preferences_without_importing_viewer_at_startup(
    tmp_path: Path, monkeypatch
) -> None:
    selected = tmp_path / "episode.fsr"
    selected.write_bytes(b"synthetic")
    settings_path = tmp_path / "settings.toml"
    set_user_setting("viewer.cache_root", (str(tmp_path / "viewer-cache"),), path=settings_path)
    set_user_setting("viewer.cache_limit_gb", ("2.5",), path=settings_path)
    set_user_setting("compute.max_workers", ("6",), path=settings_path)
    settings = load_user_settings(settings_path)
    observed = []
    package = ModuleType("fastsim_fsr_viewer")
    package.__path__ = []
    module = ModuleType("fastsim_fsr_viewer.cli")
    module.main = lambda arguments: observed.append(arguments) or 0
    monkeypatch.setitem(sys.modules, "fastsim_fsr_viewer", package)
    monkeypatch.setitem(sys.modules, "fastsim_fsr_viewer.cli", module)
    args = Namespace(
        host="127.0.0.1",
        port=0,
        no_browser=True,
        rebuild_cache=False,
        no_prepare_cache=False,
        cache_dir=None,
        cache_limit_gb=None,
        workers=None,
    )

    assert cli_outputs._open_viewer(selected, args, settings) == 0
    arguments = observed[0]
    assert arguments[:2] == ["serve", str(selected)]
    assert arguments[arguments.index("--cache-dir") + 1] == str((tmp_path / "viewer-cache").resolve())
    assert arguments[arguments.index("--cache-workers") + 1] == "6"
    assert arguments[arguments.index("--cache-max-bytes") + 1] == str(round(2.5 * (1 << 30)))
