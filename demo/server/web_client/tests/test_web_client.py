# ruff: noqa: E402 -- this source-tree demo is imported from its own parent.

from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

SERVER_DEMO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SERVER_DEMO))

from web_client import launcher as web_launcher
from web_client import main as web_main
from web_client.application import create_web_app
from web_client.launcher import (
    ChildSupervisor,
    LaunchConfigurationError,
    LaunchSelection,
    build_server_argv,
    process_stop_timeout_budget,
    validate_local_file,
    validate_selection_values,
)
from web_client.proxy import (
    MAX_BROWSER_REQUEST_BYTES,
    ProxyPolicyError,
    ProxyTimeoutPolicy,
    proxy_route_allowed,
    proxy_timeout_for_route,
)


def _selection(tmp_path: Path) -> LaunchSelection:
    config = tmp_path / "run.yaml"
    config.write_text("schema: fastsim/2\n", encoding="utf-8")
    executable = tmp_path / "fastsim-server"
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o700)
    return LaunchSelection(
        config=config.resolve(),
        lock=None,
        server_executable=executable.resolve(),
        server_port=8765,
    )


def test_local_config_gate_rejects_missing_suffix_directory_and_symlink(tmp_path: Path) -> None:
    valid = tmp_path / "run.yaml"
    valid.write_text("schema: fastsim/2\n", encoding="utf-8")
    assert validate_local_file(valid, label="Run config") == valid.resolve()

    invalid = tmp_path / "run.txt"
    invalid.write_text("not a config", encoding="utf-8")
    with pytest.raises(LaunchConfigurationError, match="suffix"):
        validate_local_file(invalid, label="Run config")
    with pytest.raises(LaunchConfigurationError, match="regular file"):
        validate_local_file(tmp_path, label="Run config")
    linked = tmp_path / "linked.yaml"
    linked.symlink_to(valid)
    with pytest.raises(LaunchConfigurationError, match="symbolic link"):
        validate_local_file(linked, label="Run config")


def test_child_argv_is_fixed_separate_and_contains_no_shell(tmp_path: Path) -> None:
    selection = _selection(tmp_path)
    lock = tmp_path / "run.lock.yaml"
    lock.write_text("schema: fastsim-lock/1\n", encoding="utf-8")
    selection = LaunchSelection(
        **{field: getattr(selection, field) for field in selection.__dataclass_fields__ if field != "lock"},
        lock=lock.resolve(),
    )
    argv = build_server_argv(selection)

    assert argv[0] == str(selection.server_executable)
    assert argv[1] == str(selection.config)
    assert argv[2:4] == ("--lock", str(lock.resolve()))
    assert argv[argv.index("--host") + 1] == "127.0.0.1"
    assert "--planning-reads" in argv
    assert argv[argv.index("--application-open-timeout") + 1] == "120"
    assert "--workers" not in argv
    assert "--reload" not in argv


def test_launcher_handles_uvicorn_029_keyboard_interrupt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "run.yaml"
    config.write_text("schema: fastsim/2\n", encoding="utf-8")
    executable = tmp_path / "fastsim-server"
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o700)

    monkeypatch.setattr(web_main, "resolve_server_executable", lambda: executable.resolve())

    import uvicorn

    def interrupted(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise KeyboardInterrupt

    monkeypatch.setattr(uvicorn, "run", interrupted)
    assert web_main.main(["--config", str(config), "--port", "18080", "--server-port", "18889"]) == 130


def test_supervisor_reaps_a_child_that_exits_immediately(tmp_path: Path) -> None:
    observed: dict[str, object] = {}

    class FinishedProcess:
        pid = 43210
        returncode = 7

        def poll(self) -> int:
            return 7

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            return 7

    def factory(argv, **kwargs):
        observed["argv"] = argv
        observed["kwargs"] = kwargs
        return FinishedProcess()

    supervisor = ChildSupervisor(
        _selection(tmp_path),
        log_path=tmp_path / "output" / "server.log",
        popen_factory=factory,
    )
    status = asyncio.run(supervisor.start())

    assert status["running"] is False
    assert status["last_returncode"] == 7
    assert observed["argv"] == build_server_argv(supervisor.selection)
    assert observed["kwargs"]["shell"] is False
    assert observed["kwargs"]["start_new_session"] is True


def test_supervisor_allows_full_server_cleanup_before_last_resort_kill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, object] = {}

    class RunningProcess:
        pid = 43211
        returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            assert self.returncode is not None
            return self.returncode

    process = RunningProcess()

    def factory(*args, **kwargs):
        del args, kwargs
        return process

    def terminate_and_reap(child, timeout_s: float) -> None:
        observed["process"] = child
        observed["timeout_s"] = timeout_s
        child.returncode = 0

    monkeypatch.setattr(web_launcher, "_terminate_and_reap", terminate_and_reap)
    supervisor = ChildSupervisor(
        _selection(tmp_path),
        log_path=tmp_path / "output" / "server.log",
        popen_factory=factory,
    )
    assert asyncio.run(supervisor.start())["running"] is True
    stopped = asyncio.run(supervisor.stop())

    assert stopped["running"] is False
    assert stopped["last_returncode"] == 0
    assert observed == {"process": process, "timeout_s": 180.0}


def test_default_process_stop_timeout_is_derived_from_request_and_cleanup_budgets(
    tmp_path: Path,
) -> None:
    selection = _selection(tmp_path)
    validate_selection_values(selection)
    assert selection.process_stop_timeout_s is None
    assert process_stop_timeout_budget(selection) == 180.0


def test_long_application_open_timeout_expands_automatic_process_stop_budget(
    tmp_path: Path,
) -> None:
    selection = replace(_selection(tmp_path), application_open_timeout_s=900.0)
    validate_selection_values(selection)
    assert process_stop_timeout_budget(selection) == 960.0


def test_long_query_timeout_expands_automatic_process_stop_budget(tmp_path: Path) -> None:
    selection = replace(_selection(tmp_path), query_timeout_s=3600.0)
    validate_selection_values(selection)
    assert process_stop_timeout_budget(selection) == 3660.0


def test_explicit_process_stop_timeout_cannot_undercut_derived_budget(tmp_path: Path) -> None:
    selection = replace(_selection(tmp_path), process_stop_timeout_s=179.9)
    with pytest.raises(LaunchConfigurationError, match="at least 180 seconds"):
        validate_selection_values(selection)


def test_valid_explicit_process_stop_timeout_is_preserved(tmp_path: Path) -> None:
    selection = replace(_selection(tmp_path), process_stop_timeout_s=180.0)
    validate_selection_values(selection)
    assert process_stop_timeout_budget(selection) == 180.0


@pytest.mark.parametrize("value", [0.0, 3600.1])
def test_application_open_timeout_is_bounded(tmp_path: Path, value: float) -> None:
    selection = replace(_selection(tmp_path), application_open_timeout_s=value)
    with pytest.raises(LaunchConfigurationError, match="application-open timeout"):
        validate_selection_values(selection)


def test_web_cli_exposes_open_and_automatic_stop_timeouts() -> None:
    args = web_main.build_parser().parse_args(["--config", "run.yaml"])
    assert args.application_open_timeout == 120.0
    assert args.process_stop_timeout is None


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/health/ready"),
        ("GET", "/api/v1/plugins/model/status"),
        ("GET", "/api/v1/cameras/sensors.overview/png"),
        ("GET", "/api/v1/scene/state"),
        ("POST", "/api/v1/run/start"),
        ("POST", "/api/v1/control/tracks"),
        ("DELETE", "/api/v1/operations/00000000-0000-0000-0000-000000000000"),
    ],
)
def test_proxy_allowlist_accepts_only_public_routes(method: str, path: str) -> None:
    assert proxy_route_allowed(method, path)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "http://example.com/api/v1/state"),
        ("GET", "/api/v1/docs"),
        ("GET", "/api/v1/geometry/resources/private/path"),
        ("POST", "/api/v1/plugins/model/status"),
        ("POST", "/api/v1/run/start/../close"),
        ("DELETE", "/api/v1/run/close"),
    ],
)
def test_proxy_allowlist_rejects_unknown_or_wrong_method_routes(method: str, path: str) -> None:
    assert not proxy_route_allowed(method, path)


def test_proxy_timeout_policy_matches_each_fixed_route_class() -> None:
    policy = ProxyTimeoutPolicy(
        application_open_timeout_s=120.0,
        control_timeout_s=3600.0,
        query_timeout_s=30.0,
        body_read_timeout_s=10.0,
    )

    assert proxy_timeout_for_route("POST", "/api/v1/run/prepare", policy) == 125.0
    assert proxy_timeout_for_route("POST", "/api/v1/run/start", policy) == 125.0
    assert proxy_timeout_for_route("POST", "/api/v1/control/tracks", policy) == 3605.0
    assert proxy_timeout_for_route("POST", "/api/v1/control/joint-paths", policy) == 3605.0
    assert proxy_timeout_for_route("GET", "/api/v1/state", policy) == 35.0
    assert (
        proxy_timeout_for_route(
            "DELETE",
            "/api/v1/operations/00000000-0000-0000-0000-000000000000",
            policy,
        )
        == 35.0
    )


def test_proxy_timeout_considers_body_deadline_and_rejects_non_allowlisted_route() -> None:
    policy = ProxyTimeoutPolicy(
        application_open_timeout_s=2.0,
        control_timeout_s=3.0,
        query_timeout_s=1.0,
        body_read_timeout_s=10.0,
    )

    assert proxy_timeout_for_route("POST", "/api/v1/run/prepare", policy) == 15.0
    assert proxy_timeout_for_route("GET", "/api/v1/state", policy) == 15.0
    with pytest.raises(ProxyPolicyError, match="outside the fixed proxy allowlist"):
        proxy_timeout_for_route("POST", "/api/v1/private", policy)


class FakeSupervisor:
    def __init__(self) -> None:
        self.running = False
        self.shutdown_calls = 0
        self.selection = type(
            "Selection",
            (),
            {
                "application_open_timeout_s": 120.0,
                "control_timeout_s": 3600.0,
                "query_timeout_s": 30.0,
                "body_read_timeout_s": 10.0,
            },
        )()
        self.upstream_base_url = "http://127.0.0.1:9"

    def status(self) -> dict[str, object]:
        return {
            "running": self.running,
            "pid": 123 if self.running else None,
            "last_returncode": None,
            "config_name": "run.yaml",
            "lock_selected": False,
            "server_port": 9,
        }

    async def start(self) -> dict[str, object]:
        self.running = True
        return self.status()

    async def stop(self) -> dict[str, object]:
        self.running = False
        return self.status()

    async def shutdown(self) -> None:
        self.shutdown_calls += 1
        self.running = False


def test_static_control_plane_and_process_endpoints_need_no_simulator() -> None:
    supervisor = FakeSupervisor()
    app = create_web_app(  # type: ignore[arg-type]
        supervisor,
        trusted_web_host="127.0.0.1",
        trusted_web_port=8080,
    )
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        index = client.get("/")
        script = client.get("/assets/app.mjs")
        styles = client.get("/assets/styles.css")
        assert index.status_code == script.status_code == styles.status_code == 200
        assert "Simulation control plane" in index.text
        assert "sensors.overview" in index.text
        assert "Content-Security-Policy" in index.headers

        unavailable = client.get("/sim/api/v1/run")
        assert unavailable.status_code == 503
        assert unavailable.json()["error"]["code"] == "server_not_running"

        launched = client.post("/local/process/start")
        assert launched.status_code == 202
        assert launched.json()["running"] is True
        denied = client.get("/sim/api/v1/docs")
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "proxy_route_denied"

        oversized = client.post(
            "/sim/api/v1/run/start",
            content=b"x" * (MAX_BROWSER_REQUEST_BYTES + 1),
            headers={"Content-Type": "application/json"},
        )
        assert oversized.status_code == 403
        assert oversized.json()["error"]["code"] == "proxy_route_denied"

        stopped = client.post("/local/process/stop")
        assert stopped.status_code == 200
        assert stopped.json()["running"] is False
    assert supervisor.shutdown_calls == 1


def test_cross_origin_process_mutation_is_rejected() -> None:
    supervisor = FakeSupervisor()
    app = create_web_app(  # type: ignore[arg-type]
        supervisor,
        trusted_web_host="127.0.0.1",
        trusted_web_port=8080,
    )
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        response = client.post(
            "/local/process/start",
            headers={"Origin": "https://attacker.invalid", "Sec-Fetch-Site": "cross-site"},
        )
    assert response.status_code == 403
    assert supervisor.running is False


def test_dns_rebinding_host_is_rejected_before_any_process_mutation() -> None:
    supervisor = FakeSupervisor()
    app = create_web_app(  # type: ignore[arg-type]
        supervisor,
        trusted_web_host="127.0.0.1",
        trusted_web_port=8080,
    )
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        response = client.post(
            "/local/process/start",
            headers={
                "Host": "attacker.invalid:8080",
                "Origin": "http://attacker.invalid:8080",
                "Sec-Fetch-Site": "same-origin",
            },
        )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "untrusted_host"
    assert supervisor.running is False


def test_trusted_host_does_not_override_cross_origin_proxy_mutation() -> None:
    supervisor = FakeSupervisor()
    supervisor.running = True
    app = create_web_app(  # type: ignore[arg-type]
        supervisor,
        trusted_web_host="127.0.0.1",
        trusted_web_port=8080,
    )
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        response = client.post(
            "/sim/api/v1/run/start",
            headers={
                "Origin": "https://attacker.invalid",
                "Sec-Fetch-Site": "cross-site",
            },
        )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "proxy_route_denied"


def test_no_browser_asset_contains_a_private_path_or_shell_launcher() -> None:
    static = Path(__file__).resolve().parents[1] / "static"
    combined = "\n".join(path.read_text(encoding="utf-8") for path in sorted(static.iterdir()))
    assert "/home/" not in combined
    assert "subprocess" not in combined
    assert "fastsim-server run.yaml" not in combined
    assert os.linesep in combined
