"""Run the trusted loopback FastSim Server web control plane."""

from __future__ import annotations

import argparse
import ipaddress
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from web_client.application import create_web_app
from web_client.launcher import (
    ChildSupervisor,
    LaunchConfigurationError,
    LaunchSelection,
    resolve_server_executable,
    validate_local_file,
    validate_selection_values,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        required=True,
        help="trusted local FastSim Run YAML, JSON, or TOML",
    )
    parser.add_argument("--lock", type=Path, default=None, help="optional trusted local Run lock")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="web listener; loopback addresses only (default: 127.0.0.1)",
    )
    parser.add_argument("--port", type=int, default=8080, help="web listener port (default: 8080)")
    parser.add_argument(
        "--server-port",
        type=int,
        default=8000,
        help="private loopback fastsim-server port (default: 8000)",
    )
    parser.add_argument(
        "--authority",
        choices=("exclusive", "operator", "background", "read_only"),
        default="exclusive",
        help="FastSim authority for the child Run (default: exclusive)",
    )
    parser.add_argument("--application-open-timeout", type=float, default=120.0)
    parser.add_argument("--control-timeout", type=float, default=3600.0)
    parser.add_argument("--query-timeout", type=float, default=30.0)
    parser.add_argument("--body-read-timeout", type=float, default=10.0)
    parser.add_argument("--max-in-flight-requests", type=int, default=256)
    parser.add_argument("--max-buffered-body-bytes", type=int, default=32 * 1024 * 1024)
    parser.add_argument("--max-binary-requests", type=int, default=4)
    parser.add_argument(
        "--process-stop-timeout",
        type=float,
        default=None,
        help=(
            "seconds to wait after SIGTERM before last-resort SIGKILL; default is "
            "max(application-open, query, body-read timeouts) + 60; "
            "explicit values may not be smaller"
        ),
    )
    return parser


def _loopback(value: str) -> str:
    try:
        address = ipaddress.ip_address(value)
    except ValueError as exc:
        raise LaunchConfigurationError("web host must be a literal loopback IP address") from exc
    if not address.is_loopback:
        raise LaunchConfigurationError("the demo web launcher is loopback-only")
    return str(address)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        host = _loopback(args.host)
        if not 1 <= args.port <= 65535:
            raise LaunchConfigurationError("web port must be between 1 and 65535")
        if args.port == args.server_port:
            raise LaunchConfigurationError("web and FastSim Server ports must differ")
        selection = LaunchSelection(
            config=validate_local_file(args.config, label="Run config"),
            lock=None if args.lock is None else validate_local_file(args.lock, label="Run lock"),
            server_executable=resolve_server_executable(),
            server_port=args.server_port,
            authority=args.authority,
            application_open_timeout_s=args.application_open_timeout,
            control_timeout_s=args.control_timeout,
            query_timeout_s=args.query_timeout,
            body_read_timeout_s=args.body_read_timeout,
            max_in_flight_requests=args.max_in_flight_requests,
            max_buffered_body_bytes=args.max_buffered_body_bytes,
            max_binary_requests=args.max_binary_requests,
            process_stop_timeout_s=args.process_stop_timeout,
        )
        validate_selection_values(selection)
    except (LaunchConfigurationError, OSError) as exc:
        parser.error(str(exc))

    supervisor = ChildSupervisor(
        selection,
        log_path=Path(__file__).with_name("output") / "fastsim-server.log",
    )
    app = create_web_app(
        supervisor,
        trusted_web_host=host,
        trusted_web_port=args.port,
    )
    try:
        import uvicorn
    except ImportError:
        parser.error("Uvicorn is unavailable; install fastsim-plugin-server in this environment")
    try:
        uvicorn.run(
            app,
            host=host,
            port=args.port,
            workers=1,
            reload=False,
            proxy_headers=False,
            server_header=False,
            access_log=True,
        )
    except KeyboardInterrupt:
        # Uvicorn 0.29 re-raises the signal after a clean lifespan shutdown.
        # Isaac Sim 6.0.1 pins that release, so keep the launcher quiet there.
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
