"""Small dependency-free CLI client for FastSim Server health endpoints."""

from __future__ import annotations

import argparse
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from fastsim.config.user_settings import UserSettings, effective_setting


def add_server_parser(commands: argparse._SubParsersAction) -> None:
    server = commands.add_parser("server", help="Inspect a separately running FastSim Server")
    subcommands = server.add_subparsers(dest="server_command", required=True)
    status = subcommands.add_parser("status", help="Read Server liveness and readiness")
    status.add_argument("--url", help="Server base URL; otherwise use server.default_url")
    status.add_argument("--timeout", type=_positive_float, default=2.0)
    status.add_argument("--wait", type=_non_negative_float, default=0.0, help="Wait up to this many seconds for ready")
    status.add_argument("--json", action="store_true", dest="as_json", help="Emit stable JSON")


def run_server(args: argparse.Namespace, settings: UserSettings) -> tuple[dict[str, Any], int]:
    if args.server_command != "status":
        raise AssertionError(args.server_command)
    configured = effective_setting(settings, "server.default_url")
    raw_url = args.url or configured.value
    if raw_url is None:
        raise ValueError("server URL is required; pass --url or set server.default_url")
    base_url = _validate_base_url(str(raw_url))
    deadline = time.monotonic() + args.wait
    latest: dict[str, Any] | None = None
    while True:
        latest = {
            "live": _get_health(base_url, "/health/live", args.timeout),
            "ready": _get_health(base_url, "/health/ready", args.timeout),
        }
        if latest["ready"]["reachable"] and latest["ready"]["status_code"] == 200:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        time.sleep(min(0.25, remaining))
    assert latest is not None
    ok = bool(latest["live"]["reachable"] and latest["live"]["status_code"] == 200)
    ready = bool(latest["ready"]["reachable"] and latest["ready"]["status_code"] == 200)
    return {
        "live": latest["live"],
        "ok": ok,
        "ready": latest["ready"],
        "ready_now": ready,
        "url": base_url,
        "url_source": "command_line" if args.url else configured.source,
    }, 0 if ok else 3


def _get_health(base_url: str, path: str, timeout: float) -> dict[str, Any]:
    url = f"{base_url}{path}"
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "FastSim-CLI/1"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read(1 << 20)
            content_type = response.headers.get_content_type()
            body: object
            if content_type == "application/json":
                body = json.loads(payload.decode("utf-8"))
            else:
                body = payload.decode("utf-8", errors="replace")[:4096]
            return {"body": body, "reachable": True, "status_code": response.status, "url": url}
    except urllib.error.HTTPError as error:
        return {"error": f"HTTP {error.code}", "reachable": True, "status_code": error.code, "url": url}
    except (OSError, ValueError, urllib.error.URLError) as error:
        return {"error": str(error)[:1024], "reachable": False, "status_code": None, "url": url}


def _validate_base_url(value: str) -> str:
    parsed = urllib.parse.urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("server URL must be a secret-free HTTP(S) base URL")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))


def _positive_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0.0:
        raise argparse.ArgumentTypeError("value must be finite and positive")
    return parsed


def _non_negative_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0.0:
        raise argparse.ArgumentTypeError("value must be finite and non-negative")
    return parsed


__all__ = ("add_server_parser", "run_server")
