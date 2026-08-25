"""Validated local configuration selection and one-child process ownership."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import signal
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CONFIG_SUFFIXES = frozenset({".json", ".toml", ".yaml", ".yml"})
PROCESS_STOP_CLEANUP_MARGIN_S = 60.0


class LaunchConfigurationError(ValueError):
    """The trusted local launch selection is unsafe or invalid."""


class ChildAlreadyRunningError(RuntimeError):
    """Exactly one FastSim Server child is already owned by this launcher."""


@dataclass(frozen=True, slots=True)
class LaunchSelection:
    config: Path
    lock: Path | None
    server_executable: Path
    server_port: int = 8000
    authority: str = "exclusive"
    application_open_timeout_s: float = 120.0
    control_timeout_s: float = 3600.0
    query_timeout_s: float = 30.0
    body_read_timeout_s: float = 10.0
    max_in_flight_requests: int = 256
    max_buffered_body_bytes: int = 32 * 1024 * 1024
    max_binary_requests: int = 4
    process_stop_timeout_s: float | None = None


def process_stop_timeout_budget(selection: LaunchSelection) -> float:
    """Return the configured or automatically derived graceful shutdown budget."""

    minimum = (
        max(
            selection.application_open_timeout_s,
            selection.query_timeout_s,
            selection.body_read_timeout_s,
        )
        + PROCESS_STOP_CLEANUP_MARGIN_S
    )
    return minimum if selection.process_stop_timeout_s is None else selection.process_stop_timeout_s


def validate_local_file(path: Path, *, label: str) -> Path:
    """Resolve one trusted operator-selected config without accepting a symlink."""

    expanded = path.expanduser()
    if expanded.is_symlink():
        raise LaunchConfigurationError(f"{label} must not be a symbolic link: {path}")
    try:
        resolved = expanded.resolve(strict=True)
    except OSError as exc:
        raise LaunchConfigurationError(f"{label} does not exist: {path}") from exc
    if not resolved.is_file():
        raise LaunchConfigurationError(f"{label} must be a regular file: {path}")
    if resolved.suffix.lower() not in CONFIG_SUFFIXES:
        choices = ", ".join(sorted(CONFIG_SUFFIXES))
        raise LaunchConfigurationError(f"{label} must use one of these suffixes: {choices}")
    return resolved


def resolve_server_executable() -> Path:
    """Resolve only the installed fastsim-server console command."""

    candidate = shutil.which("fastsim-server")
    if candidate is None:
        raise LaunchConfigurationError(
            "fastsim-server is not installed in this environment; install fastsim-plugin-server first"
        )
    resolved = Path(candidate).resolve(strict=True)
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise LaunchConfigurationError(f"fastsim-server is not executable: {resolved}")
    return resolved


def build_server_argv(selection: LaunchSelection) -> tuple[str, ...]:
    """Build a fixed exec argv; no browser value or shell fragment is accepted."""

    argv = [
        str(selection.server_executable),
        str(selection.config),
        "--host",
        "127.0.0.1",
        "--port",
        str(selection.server_port),
        "--authority",
        selection.authority,
        "--planning-reads",
        "--application-open-timeout",
        f"{selection.application_open_timeout_s:g}",
        "--control-timeout",
        f"{selection.control_timeout_s:g}",
        "--query-timeout",
        f"{selection.query_timeout_s:g}",
        "--body-read-timeout",
        f"{selection.body_read_timeout_s:g}",
        "--max-in-flight-requests",
        str(selection.max_in_flight_requests),
        "--max-buffered-body-bytes",
        str(selection.max_buffered_body_bytes),
        "--max-binary-requests",
        str(selection.max_binary_requests),
    ]
    if selection.lock is not None:
        argv[2:2] = ["--lock", str(selection.lock)]
    return tuple(argv)


class ChildSupervisor:
    """Own, reap, and stop at most one direct fastsim-server child."""

    def __init__(
        self,
        selection: LaunchSelection,
        *,
        log_path: Path,
        popen_factory: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
    ) -> None:
        self.selection = selection
        self.log_path = log_path
        self._popen_factory = popen_factory
        self._lock = asyncio.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._log_handle: Any | None = None
        self._last_returncode: int | None = None

    @property
    def upstream_base_url(self) -> str:
        return f"http://127.0.0.1:{self.selection.server_port}"

    def _reap_finished(self) -> None:
        process = self._process
        if process is None:
            return
        returncode = process.poll()
        if returncode is None:
            return
        process.wait()
        self._last_returncode = returncode
        self._process = None
        self._close_log()

    def _close_log(self) -> None:
        if self._log_handle is not None:
            self._log_handle.close()
            self._log_handle = None

    def status(self) -> dict[str, object]:
        self._reap_finished()
        process = self._process
        return {
            "running": process is not None,
            "pid": None if process is None else process.pid,
            "last_returncode": self._last_returncode,
            "config_name": self.selection.config.name,
            "lock_selected": self.selection.lock is not None,
            "server_port": self.selection.server_port,
        }

    async def start(self) -> dict[str, object]:
        async with self._lock:
            self._reap_finished()
            if self._process is not None:
                raise ChildAlreadyRunningError("a fastsim-server child is already running")
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            log_handle = self.log_path.open("ab", buffering=0)
            try:
                process = self._popen_factory(
                    build_server_argv(self.selection),
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    shell=False,
                    close_fds=True,
                    start_new_session=True,
                )
            except BaseException:
                log_handle.close()
                raise
            self._log_handle = log_handle
            self._process = process
            self._last_returncode = None
            return self.status()

    async def stop(self) -> dict[str, object]:
        async with self._lock:
            self._reap_finished()
            process = self._process
            if process is None:
                return self.status()
            await asyncio.to_thread(
                _terminate_and_reap,
                process,
                process_stop_timeout_budget(self.selection),
            )
            self._last_returncode = process.returncode
            self._process = None
            self._close_log()
            return self.status()

    async def shutdown(self) -> None:
        await self.stop()


def _terminate_and_reap(process: subprocess.Popen[bytes], timeout_s: float) -> None:
    if process.poll() is not None:
        process.wait()
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        process.wait()
        return
    try:
        process.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=timeout_s)


def validate_selection_values(selection: LaunchSelection) -> None:
    if not 1 <= selection.server_port <= 65535:
        raise LaunchConfigurationError("server port must be between 1 and 65535")
    if selection.authority not in {"exclusive", "operator", "background", "read_only"}:
        raise LaunchConfigurationError("unsupported FastSim authority")
    for label, value, upper in (
        ("application-open timeout", selection.application_open_timeout_s, 3600.0),
        ("control timeout", selection.control_timeout_s, 86_400.0),
        ("query timeout", selection.query_timeout_s, 3600.0),
        ("body-read timeout", selection.body_read_timeout_s, 3600.0),
    ):
        if not 0.0 < value <= upper:
            raise LaunchConfigurationError(f"{label} must be greater than zero and at most {upper:g}")
    if not 1 <= selection.max_in_flight_requests <= 10_000:
        raise LaunchConfigurationError("max in-flight requests must be between 1 and 10000")
    if not 1 <= selection.max_buffered_body_bytes <= 1024 * 1024 * 1024:
        raise LaunchConfigurationError("max buffered body bytes must be between 1 and 1 GiB")
    if not 1 <= selection.max_binary_requests <= 1024:
        raise LaunchConfigurationError("max binary requests must be between 1 and 1024")
    required_stop_timeout = (
        max(
            selection.application_open_timeout_s,
            selection.query_timeout_s,
            selection.body_read_timeout_s,
        )
        + PROCESS_STOP_CLEANUP_MARGIN_S
    )
    configured_stop_timeout = selection.process_stop_timeout_s
    if configured_stop_timeout is not None and not (required_stop_timeout <= configured_stop_timeout <= 7200.0):
        raise LaunchConfigurationError(
            "process stop timeout must be at least "
            f"{required_stop_timeout:g} seconds for the selected request timeouts "
            "and at most 7200 seconds"
        )


__all__ = (
    "ChildAlreadyRunningError",
    "ChildSupervisor",
    "LaunchConfigurationError",
    "LaunchSelection",
    "build_server_argv",
    "process_stop_timeout_budget",
    "resolve_server_executable",
    "validate_local_file",
    "validate_selection_values",
)
