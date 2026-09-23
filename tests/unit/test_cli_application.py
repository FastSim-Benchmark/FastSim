from __future__ import annotations

import argparse
import json
from pathlib import Path
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from fastsim import cli
from fastsim.api import ApplicationState
from fastsim.config.user_settings import set_user_setting
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import ExecutionPlan, FrozenDict, ResolvedComponent, ScenarioPlan, content_digest, freeze
from fastsim.plugins import PluginContractError

_FORGED_TYPE_NAME = "CLI_FORGED_TYPE_NAME_MUST_NOT_ESCAPE"


@pytest.fixture(autouse=True)
def isolated_user_settings(tmp_path: Path, monkeypatch) -> Path:
    """CLI unit tests must not consume the operator's real output settings."""
    selected = tmp_path / "user-settings.toml"
    monkeypatch.setenv("FASTSIM_SETTINGS_FILE", str(selected))
    monkeypatch.delenv("FASTSIM_OUTPUT_ROOT", raising=False)
    return selected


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

    assert (
        cli.main(["run", "run.yaml", "--checkpoint", str(checkpoint), "--duration", "0", "--timeout", "2", "--json"])
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert observed == {"plan": plan, "timeout": 2.0, "checkpoint": checkpoint}
    assert payload["ok"] is True


def test_run_injects_local_output_policy_when_plugin_requests_output(
    monkeypatch, tmp_path, capsys, isolated_user_settings
) -> None:
    plan = _plan()
    plugins = {key: dict(value) for key, value in plan.plugins.items()}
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
    assert not isolated_user_settings.exists()


@pytest.mark.parametrize("selected_source", ["user_config", "environment", "command_line"])
def test_run_output_root_precedence_is_forwarded_to_policy(
    monkeypatch, tmp_path, capsys, isolated_user_settings, selected_source
) -> None:
    plan = _plan()
    plugins = {key: dict(value) for key, value in plan.plugins.items()}
    reader = plugins["reader"]
    reader["requirements"] = {
        **dict(reader["requirements"]),
        "services": ["run.output"],
    }
    output_plan = replace(plan, plugins=freeze(plugins))
    run = _Run()
    roots = {source: tmp_path / source for source in ("user_config", "environment", "command_line")}
    set_user_setting("outputs.root", (str(roots["user_config"]),), path=isolated_user_settings)
    settings_before = isolated_user_settings.read_bytes()
    if selected_source in {"environment", "command_line"}:
        monkeypatch.setenv("FASTSIM_OUTPUT_ROOT", str(roots["environment"]))
    selected_root = roots[selected_source]
    arguments = ["run", "run.yaml", "--duration", "0", "--json"]
    if selected_source == "command_line":
        arguments.extend(["--output-root", str(selected_root)])

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_compile_for_command", lambda _args: output_plan)
    monkeypatch.setattr(cli, "open_plan", lambda _plan, *, timeout, output_policy: run)

    assert cli.main(arguments) == 0
    payload = json.loads(capsys.readouterr().out)
    assert selected_root.is_dir()
    assert payload["output_root"] == str(selected_root.resolve())
    assert all(not root.exists() for root in roots.values() if root != selected_root)
    assert not (tmp_path / "outputs").exists()
    assert isolated_user_settings.read_bytes() == settings_before


def test_run_failed_state_returns_nonzero_after_clean_close(monkeypatch, capsys) -> None:
    run = _Run(ApplicationState.FAILED)
    monkeypatch.setattr(cli, "_compile_for_command", lambda _args: _plan())
    monkeypatch.setattr(cli, "open_plan", lambda _plan, *, timeout: run)

    assert cli.main(["run", "run.yaml", "--duration", "0", "--json"]) == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "failed"
    assert payload["terminal_state"] == "closed"
    assert payload["ok"] is False


def test_run_preserves_original_failure_when_close_replaces_snapshot(monkeypatch, capsys) -> None:
    from fastsim.api.snapshots import ApplicationFailureRecord
    from fastsim.plugins.events import PluginFailureRecord, PluginLifecyclePhase

    primary = ApplicationFailureRecord("plugin.background", "ValueError", "planner has no path", True)
    plugin = PluginFailureRecord("mission", "fastsim/mission", PluginLifecyclePhase.TASK,
                                 "ValueError", "planner has no path", True)

    class FailedRun(_Run):
        def start(self, timeout=None):
            return SimpleNamespace(state=ApplicationState.FAILED, failures=(primary,),
                                   plugins=SimpleNamespace(failures=(plugin,), private_token="must-not-leak"))

    run = FailedRun()
    monkeypatch.setattr(cli, "_compile_for_command", lambda _args: _plan())
    monkeypatch.setattr(cli, "open_plan", lambda _plan, *, timeout: run)
    assert cli.main(["run", "run.yaml", "--json"]) == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["terminal_state"] == "closed"
    assert payload["failures"] == [
        {"source": "application", "operation": "plugin.background", "error_type": "ValueError",
         "message": "planner has no path", "fatal": True},
        {"source": "plugin", "instance": "mission", "phase": "task", "error_type": "ValueError",
         "message": "planner has no path", "fatal": True},
    ]
    assert "must-not-leak" not in json.dumps(payload)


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


def test_results_prefix_groups_repeated_local_runs_without_mutating_plan(monkeypatch, tmp_path, capsys):
    plan = _plan()
    plugins = {key: dict(value) for key, value in plan.plugins.items()}
    plugins["reader"]["requirements"] = {"services": ["run.output"]}
    plan = replace(plan, plugins=freeze(plugins))
    monkeypatch.setattr(cli, "_compile_for_command", lambda args: plan)
    monkeypatch.setattr(cli, "open_plan", lambda *args, **kwargs: _Run())
    destinations = []
    for _ in range(2):
        assert (
            cli.main(
                [
                    "run",
                    str(tmp_path / "run.yaml"),
                    "--results-prefix",
                    "coffee/batch-001/",
                    "--output-root",
                    str(tmp_path / "outputs"),
                    "--duration",
                    "0",
                    "--json",
                ]
            )
            == 0
        )
        result = json.loads(capsys.readouterr().out)
        destinations.append(result["output_root"])
        assert result["plan_digest"] == plan.digest
    assert destinations[0] != destinations[1]
    assert all(Path(value).parent == tmp_path / "outputs" / "coffee" / "batch-001" for value in destinations)


@pytest.mark.parametrize(
    "prefix", ["/tmp/escape", "../escape", "x/../escape", "x//y", "x/.private", "s3://bucket", "a\\b", "%2e%2e", "x\n"]
)
def test_results_prefix_rejected_before_compilation(prefix, monkeypatch):
    monkeypatch.setattr(cli, "_compile_for_command", lambda args: pytest.fail("must reject before compiling"))
    with pytest.raises(SystemExit) as error:
        cli.main(["run", "run.yaml", "--results-prefix", prefix])
    assert error.value.code == 2


@pytest.mark.parametrize("upload_state,exit_code", [("complete", 0), ("failed", 3)])
def test_builtin_data_binding_precedes_compile_and_reports_upload(
    monkeypatch, tmp_path, capsys, upload_state, exit_code
):
    from fastsim.integrations.data_service import cli as data_cli

    plan = _plan()
    plugins = {key: dict(value) for key, value in plan.plugins.items()}
    plugins["reader"]["requirements"] = {"services": ["run.output"]}
    plan = replace(plan, plugins=freeze(plugins))
    events = []
    run = _Run()
    run.run_id = "runtime-id"
    bound = tmp_path / "materialized.yaml"

    def prepare(args):
        assert args.data_service == "10.0.0.8:8003"
        assert args.launch_profile == "visible"
        args.run = bound
        args.result_library = "results"
        events.append("bind")
        return {"library_id": "assets", "version": "v1"}

    def compile_bound(args):
        assert args.run == bound
        assert events == ["bind"]
        events.append("compile")
        return plan

    class Upload:
        def associate_run(self, run_id, *, plan_digest):
            assert run_id == "runtime-id" and plan_digest == plan.digest
            events.append("associate")

        def finish(self, *, wait_seconds):
            assert run.closed
            events.append("finish")

        def status(self):
            return {"state": upload_state}

    monkeypatch.setattr(data_cli, "prepare_cli", prepare)
    monkeypatch.setattr(data_cli, "result_session", lambda *args, **kwargs: Upload())
    monkeypatch.setattr(cli, "_compile_for_command", compile_bound)
    monkeypatch.setattr(cli, "open_plan", lambda *args, **kwargs: run)
    assert (
        cli.main(
            [
                "run",
                "1e.yaml",
                "--data-service",
                "10.0.0.8:8003",
                "--launch-profile",
                "visible",
                "--output-root",
                str(tmp_path / "outputs"),
                "--duration",
                "0",
                "--json",
            ]
        )
        == exit_code
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["assets"]["library_id"] == "assets"
    assert payload["result_upload"]["state"] == upload_state
    assert payload["ok"] is (exit_code == 0)
    assert events == ["bind", "compile", "associate", "finish"]


def test_local_run_does_not_contact_data_service(monkeypatch, tmp_path, capsys):
    from fastsim.integrations.data_service import cli as data_cli

    source = tmp_path / "run.yaml"
    source.write_text("schema: fastsim/2\n")
    monkeypatch.setattr(data_cli, "prepare_cli", lambda args: pytest.fail("local run contacted data service"))
    monkeypatch.setattr(cli, "_compile_for_command", lambda args: _plan())
    monkeypatch.setattr(cli, "open_plan", lambda *args, **kwargs: _Run())
    assert cli.main(["run", str(source), "--duration", "0", "--json"]) == 0
    assert "assets" not in json.loads(capsys.readouterr().out)
