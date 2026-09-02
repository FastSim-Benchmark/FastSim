from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, replace
from types import SimpleNamespace

import pytest

from fastsim import cli
from fastsim.api import ApplicationState
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import ExecutionPlan, FrozenDict, ResolvedComponent, ScenarioPlan, content_digest, freeze
from fastsim.plugins import PluginContractError

_FORGED_TYPE_NAME = "CLI_FORGED_TYPE_NAME_MUST_NOT_ESCAPE"


class _ForgedNameMeta(type):
    @property
    def __name__(cls) -> str:
        return _FORGED_TYPE_NAME


class _ForgedNameError(Exception, metaclass=_ForgedNameMeta):
    pass


def _plan() -> ExecutionPlan:
    plugin = freeze(
        {
            "access": {
                "control": {},
                "observe": ["robot.joint_position"],
                "services": ["run.info"],
            },
            "bindings": {"robot": "robots.arm"},
            "component": {
                "identity": "plugin://example/reader",
                "manifest_sha256": "a" * 64,
                "variant": "*",
                "version": "1.2.3",
            },
            "config": {"private_token": "must-not-leak"},
            "requirements": {
                "control_groups": {},
                "observation_channels": ["robot.joint_position"],
                "services": ["run.info"],
            },
            "role": "interface",
            "session": {},
        }
    )
    assert isinstance(plugin, FrozenDict)
    component = ResolvedComponent(
        requested="plugin://example/reader",
        identity="plugin://example/reader",
        version="1.2.3",
        kind="plugin",
        manifest_sha256="a" * 64,
        manifest_source="<cli-test>",
        variant="*",
        capabilities=(),
        requires=(),
        semantics=freeze(
            {
                "plugin": {
                    "runtime": {
                        "api_version": "fastsim-plugin-runtime/1",
                        "distribution": "fastsim-plugin-reader",
                        "distribution_version": "1.2.3",
                        "entry_point": "fastsim_reader",
                        "value": "fastsim_reader.plugin:create_factory",
                    }
                }
            }
        ),
        defaults=FrozenDict(),
        config_schema=FrozenDict(),
        resources=(),
    )
    scenario = ScenarioPlan(
        schema="fastsim-scenario-plan/1",
        source=FrozenDict({"authoring_path": "scenario", "kind": "inline"}),
        scene=FrozenDict(),
        behavior=None,
        evaluation=None,
        digest=content_digest({"behavior": None, "evaluation": None, "scene": {}, "schema": "fastsim-scenario-plan/1"}),
    )
    return ExecutionPlan(
        schema="fastsim-execution-plan/2",
        name="cli-test",
        backend="pybullet",
        runtime=FrozenDict(),
        scenario=scenario,
        entities=FrozenDict(),
        control=FrozenDict(),
        plugins=FrozenDict({"reader": plugin}),
        components=(component,),
        provenance=FrozenDict(),
        authoring_sha256="b" * 64,
        effective_sha256="c" * 64,
        digest="d" * 64,
    )


def test_plugins_list_is_metadata_only_and_never_constructs_registry(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "_compile_for_command", lambda _args: _plan())

    class ForbiddenRegistry:
        def __init__(self) -> None:
            raise AssertionError("metadata-only list imported plugin discovery")

    monkeypatch.setattr(cli, "InstalledPluginRegistry", ForbiddenRegistry)
    assert cli.main(["plugins", "list", "run.yaml", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["plugins"][0]["instance"] == "reader"
    assert payload["plugins"][0]["runtime"]["distribution"] == "fastsim-plugin-reader"
    assert "config" not in payload["plugins"][0]
    assert "must-not-leak" not in json.dumps(payload)


def test_plugins_inspect_unknown_instance_is_typed_and_portable(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "_compile_for_command", lambda _args: _plan())
    assert cli.main(["plugins", "inspect", "run.yaml", "missing", "--json"]) == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "error_type": "PluginContractError",
        "message": "unknown compiled plugin instance 'missing'; available: reader",
        "ok": False,
    }


def test_cli_error_type_does_not_read_a_metaclass_name_descriptor() -> None:
    payload = cli._portable_cli_error(_ForgedNameError("bounded failure"))

    assert payload == {
        "error_type": "unavailable",
        "message": "bounded failure",
        "ok": False,
    }
    assert _FORGED_TYPE_NAME not in json.dumps(payload)


def test_plugins_diagnose_explicitly_loads_only_selected_registry(monkeypatch, capsys) -> None:
    plan = _plan()
    trace: list[str] = []
    monkeypatch.setattr(cli, "_compile_for_command", lambda _args: plan)

    class Registry:
        def load_selected(self, selected: ExecutionPlan) -> None:
            assert selected is plan
            trace.append("load_selected")

        def resolve(self, binding):
            trace.append(f"resolve:{binding.instance}")
            return SimpleNamespace(
                api_version="fastsim-plugin-runtime/1",
                distribution="fastsim-plugin-reader",
                distribution_version="1.2.3",
                entry_point="fastsim_reader",
                entry_point_value="fastsim_reader.plugin:create_factory",
            )

    monkeypatch.setattr(cli, "InstalledPluginRegistry", Registry)
    assert cli.main(["plugins", "diagnose", "run.yaml", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert trace == ["load_selected", "resolve:reader"]
    assert payload["plugins"][0]["status"] == "pass"
    assert payload["plugins"][0]["installed"]["distribution_version"] == "1.2.3"


@dataclass(frozen=True)
class _Snapshot:
    state: ApplicationState


class _Run:
    def __init__(self, start_state: ApplicationState = ApplicationState.RUNNING) -> None:
        self.start_state = start_state
        self.closed = False
        self.calls: list[str] = []

    def __enter__(self):
        self.calls.append("enter")
        return self

    def __exit__(self, *_args) -> None:
        self.calls.append("close")
        self.closed = True

    def start(self, timeout=None):
        self.calls.append(f"start:{timeout}")
        return _Snapshot(self.start_state)

    def snapshot(self):
        return _Snapshot(ApplicationState.CLOSED if self.closed else self.start_state)


class _InterruptingRun(_Run):
    def snapshot(self):
        if self.closed:
            return _Snapshot(ApplicationState.CLOSED)
        raise KeyboardInterrupt


def test_run_duration_zero_uses_app_api_and_closes_cleanly(monkeypatch, capsys) -> None:
    plan = _plan()
    run = _Run()
    monkeypatch.setattr(cli, "_compile_for_command", lambda _args: plan)
    monkeypatch.setattr(cli, "open_plan", lambda selected, *, timeout: run if selected is plan else None)

    assert cli.main(["run", "run.yaml", "--duration", "0", "--timeout", "2", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert run.calls == ["enter", "start:2.0", "close"]
    assert payload["state"] == "running"
    assert payload["terminal_state"] == "closed"
    assert payload["ok"] is True
    assert payload["output_root"] is None


def test_run_checkpoint_is_forwarded_to_application_open(monkeypatch, tmp_path, capsys) -> None:
    plan = _plan()
    run = _Run()
    checkpoint = tmp_path / "before-pick.fsc"
    observed: dict[str, object] = {}
    monkeypatch.setattr(cli, "_compile_for_command", lambda _args: plan)

    def open_with_checkpoint(selected, *, timeout, checkpoint):
        observed["plan"] = selected
        observed["timeout"] = timeout
        observed["checkpoint"] = checkpoint
        return run

    monkeypatch.setattr(cli, "open_plan", open_with_checkpoint)

    assert cli.main(
        ["run", "run.yaml", "--checkpoint", str(checkpoint), "--duration", "0", "--timeout", "2", "--json"]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert observed == {"plan": plan, "timeout": 2.0, "checkpoint": checkpoint}
    assert payload["ok"] is True


def test_run_injects_local_output_policy_when_plugin_requests_output(monkeypatch, tmp_path, capsys) -> None:
    plan = _plan()
    plugins = {
        key: dict(value)
        for key, value in plan.plugins.items()
    }
    reader = plugins["reader"]
    reader["requirements"] = {
        **dict(reader["requirements"]),
        "services": ["run.output"],
    }
    output_plan = replace(plan, plugins=freeze(plugins))
    run = _Run()
    observed: dict[str, object] = {}

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_compile_for_command", lambda _args: output_plan)

    def open_with_policy(selected, *, timeout, output_policy):
        observed["plan"] = selected
        observed["timeout"] = timeout
        observed["policy"] = output_policy
        return run

    monkeypatch.setattr(cli, "open_plan", open_with_policy)

    assert cli.main(["run", "run.yaml", "--duration", "0", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert observed["plan"] is output_plan
    assert observed["timeout"] == 30.0
    assert observed["policy"].closed is True
    assert (tmp_path / "outputs").is_dir()
    assert payload["output_root"] == str((tmp_path / "outputs").resolve())


def test_run_output_root_override_is_forwarded_to_policy(monkeypatch, tmp_path, capsys) -> None:
    plan = _plan()
    plugins = {key: dict(value) for key, value in plan.plugins.items()}
    reader = plugins["reader"]
    reader["requirements"] = {
        **dict(reader["requirements"]),
        "services": ["run.output"],
    }
    output_plan = replace(plan, plugins=freeze(plugins))
    run = _Run()
    selected_root = tmp_path / "recordings"

    monkeypatch.setattr(cli, "_compile_for_command", lambda _args: output_plan)
    monkeypatch.setattr(cli, "open_plan", lambda _plan, *, timeout, output_policy: run)

    assert (
        cli.main(
            [
                "run",
                "run.yaml",
                "--duration",
                "0",
                "--output-root",
                str(selected_root),
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert selected_root.is_dir()
    assert payload["output_root"] == str(selected_root.resolve())


def test_run_failed_state_returns_nonzero_after_clean_close(monkeypatch, capsys) -> None:
    run = _Run(ApplicationState.FAILED)
    monkeypatch.setattr(cli, "_compile_for_command", lambda _args: _plan())
    monkeypatch.setattr(cli, "open_plan", lambda _plan, *, timeout: run)

    assert cli.main(["run", "run.yaml", "--duration", "0", "--json"]) == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "failed"
    assert payload["terminal_state"] == "closed"
    assert payload["ok"] is False


def test_run_interrupt_closes_context_and_returns_conventional_exit_code(monkeypatch, capsys) -> None:
    run = _InterruptingRun()
    monkeypatch.setattr(cli, "_compile_for_command", lambda _args: _plan())
    monkeypatch.setattr(cli, "open_plan", lambda _plan, *, timeout: run)
    monkeypatch.setattr(cli.time, "sleep", lambda _seconds: None)

    assert cli.main(["run", "run.yaml", "--json"]) == 130
    payload = json.loads(capsys.readouterr().out)
    assert run.closed
    assert payload["interrupted"] is True
    assert payload["terminal_state"] == "closed"


def test_locked_run_forbids_backend_override_before_compilation() -> None:
    args = argparse.Namespace(
        backend="mujoco",
        lock="run.lock.yaml",
        run="run.yaml",
    )
    with pytest.raises(Exception, match="--backend cannot override"):
        cli._compile_for_command(args)


def test_locked_run_forbids_launch_profile_override_before_compilation() -> None:
    args = argparse.Namespace(
        backend=None,
        launch_profile="visible",
        lock="run.lock.yaml",
        run="run.yaml",
    )

    with pytest.raises(ConfigCompileError) as caught:
        cli._compile_for_command(args)

    assert caught.value.to_dict()["diagnostics"] == [
        {
            "code": "LOCK_LAUNCH_PROFILE_OVERRIDE_FORBIDDEN",
            "message": "--launch-profile cannot override a locked Run",
            "path": "runtime.launch_profile",
            "severity": "error",
        }
    ]


@pytest.mark.parametrize("value", ("-1", "nan", "inf", "-inf"))
def test_duration_rejects_nonfinite_or_negative_values(value: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        cli._non_negative_finite_float(value)


def test_plugin_record_rejects_component_join_ambiguity() -> None:
    plan = _plan()
    duplicate = plan.components[0]
    ambiguous = replace(plan, components=(duplicate, duplicate))
    with pytest.raises(PluginContractError, match="exactly one"):
        cli._plugin_record(ambiguous, "reader")
