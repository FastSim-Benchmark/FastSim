from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace

import pytest

from fastsim import cli
from fastsim.plan import freeze


@pytest.mark.parametrize(
    "argv",
    (
        ("config", "validate", "run.yaml"),
        ("config", "expand", "run.yaml"),
        ("config", "materialize", "run.yaml", "--output", "materialized.yaml"),
        ("config", "explain", "run.yaml", "runtime.launch_profile"),
        ("config", "diff", "before.yaml", "after.yaml"),
        ("config", "lock", "run.yaml"),
        ("plugins", "list", "run.yaml"),
        ("plugins", "inspect", "run.yaml", "controller"),
        ("plugins", "diagnose", "run.yaml"),
        ("run", "run.yaml"),
    ),
)
def test_every_unlocked_compilation_command_accepts_launch_profile(argv: tuple[str, ...]) -> None:
    parsed = cli._parser().parse_args((*argv, "--launch-profile", "headless-physics"))

    assert parsed.launch_profile == "headless-physics"


def test_launch_profile_cli_choices_fail_closed() -> None:
    with pytest.raises(SystemExit) as caught:
        cli._parser().parse_args(("run", "run.yaml", "--launch-profile", "HEADLESS"))

    assert caught.value.code == 2


def test_run_help_documents_launch_profile_choices(capsys) -> None:
    with pytest.raises(SystemExit) as caught:
        cli._parser().parse_args(("run", "--help"))

    assert caught.value.code == 0
    assert "--launch-profile {visible,headless,headless-physics}" in capsys.readouterr().out


def test_unlocked_run_compilation_forwards_launch_profile_override(monkeypatch) -> None:
    plan = object()
    calls = []

    class _Compiler:
        def compile_file(self, path, *, backend_override=None, launch_profile_override=None):
            calls.append((path, backend_override, launch_profile_override))
            return SimpleNamespace(execution_plan=plan)

    monkeypatch.setattr(cli, "_compiler", lambda _args, _start: _Compiler())
    args = argparse.Namespace(
        backend="mujoco",
        launch_profile="visible",
        lock=None,
        run=Path("run.yaml"),
    )

    assert cli._compile_for_command(args) is plan
    assert calls == [(Path("run.yaml"), "mujoco", "visible")]


def test_all_config_compilation_paths_forward_launch_profile_override(monkeypatch, tmp_path, capsys) -> None:
    calls = []

    class _Compiled:
        effective = freeze({"runtime": {"launch_profile": "visible"}})
        execution_plan = SimpleNamespace(backend="pybullet", digest="a" * 64)
        source = "run.yaml"

        def diff(self, _after):
            return ()

        def explain(self, path):
            return SimpleNamespace(to_dict=lambda: {"path": path})

        def write_lock(self, output):
            return output

        def lock_dict(self):
            return {"lock_digest": "b" * 64}

    class _Compiler:
        def compile_file(self, path, *, backend_override=None, launch_profile_override=None):
            calls.append(("compile_file", path, backend_override, launch_profile_override))
            return _Compiled()

        def materialize_file(self, path, *, backend_override=None, launch_profile_override=None):
            calls.append(("materialize_file", path, backend_override, launch_profile_override))
            return {"schema": "fastsim/2"}

    monkeypatch.setattr(cli, "_compiler", lambda _args, _start: _Compiler())
    run = tmp_path / "run.yaml"
    before = tmp_path / "before.yaml"
    after = tmp_path / "after.yaml"
    base = {
        "as_json": True,
        "backend": None,
        "launch_profile": "visible",
        "run": run,
    }
    commands = (
        argparse.Namespace(config_command="validate", **base),
        argparse.Namespace(config_command="expand", **base),
        argparse.Namespace(config_command="explain", path="runtime.launch_profile", **base),
        argparse.Namespace(config_command="lock", output=tmp_path / "run.lock", **base),
        argparse.Namespace(config_command="materialize", output=tmp_path / "materialized.yaml", **base),
        argparse.Namespace(config_command="diff", before=before, after=after, **base),
    )

    for args in commands:
        assert cli._run_config(args) == 0
        capsys.readouterr()

    assert calls == [
        ("compile_file", run, None, "visible"),
        ("compile_file", run, None, "visible"),
        ("compile_file", run, None, "visible"),
        ("compile_file", run, None, "visible"),
        ("materialize_file", run, None, "visible"),
        ("compile_file", before, None, "visible"),
        ("compile_file", after, None, "visible"),
    ]
