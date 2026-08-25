"""Small, dependency-free client for the versioned FastSim HTTP API."""

from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TERMINAL_OPERATION_STATES = frozenset({"succeeded", "failed", "cancelled"})


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> dict[str, Any]:
        value = json.loads(self.body.decode("utf-8"))
        if not isinstance(value, dict):
            raise RuntimeError("the server returned a non-object JSON document")
        return value


class HttpFailure(RuntimeError):
    def __init__(self, response: HttpResponse) -> None:
        self.response = response
        try:
            detail = response.json()
        except (UnicodeDecodeError, json.JSONDecodeError, RuntimeError):
            detail = {"body": response.body[:256].decode("utf-8", errors="replace")}
        super().__init__(f"HTTP {response.status}: {detail}")


class FastSimHttpClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout_s: float = 30.0,
        bearer_token: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.bearer_token = bearer_token

    def request(
        self,
        method: str,
        path: str,
        *,
        body: object | None = None,
        headers: dict[str, str] | None = None,
        expected: tuple[int, ...] = (200, 202),
    ) -> HttpResponse:
        request_headers = {"Accept": "application/json", **(headers or {})}
        if self.bearer_token is not None:
            request_headers["Authorization"] = f"Bearer {self.bearer_token}"
        encoded_body = None
        if body is not None:
            encoded_body = json.dumps(body, separators=(",", ":")).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=encoded_body,
            headers=request_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as opened:
                response = HttpResponse(
                    status=opened.status,
                    headers={key.lower(): value for key, value in opened.headers.items()},
                    body=opened.read(),
                )
        except urllib.error.HTTPError as error:
            response = HttpResponse(
                status=error.code,
                headers={key.lower(): value for key, value in error.headers.items()},
                body=error.read(),
            )
        except urllib.error.URLError as error:
            raise RuntimeError(
                f"cannot reach {self.base_url}; start fastsim-server in the other terminal first: {error.reason}"
            ) from None
        if response.status not in expected:
            raise HttpFailure(response)
        return response

    def get_json(self, path: str, *, expected: tuple[int, ...] = (200,)) -> dict[str, Any]:
        return self.request("GET", path, expected=expected).json()

    def post_json(
        self,
        path: str,
        body: object | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        headers = {} if idempotency_key is None else {"Idempotency-Key": idempotency_key}
        return self.request("POST", path, body=body, headers=headers, expected=(202,)).json()

    def delete_json(self, path: str) -> dict[str, Any]:
        return self.request("DELETE", path, expected=(200,)).json()

    def get_bytes(
        self,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        expected: tuple[int, ...] = (200, 206),
    ) -> HttpResponse:
        return self.request(
            "GET",
            path,
            headers={"Accept": "application/octet-stream", **(headers or {})},
            expected=expected,
        )


def add_client_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8000",
        help="FastSim Server base URL (default: http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--token-file",
        type=Path,
        default=None,
        help="optional bearer-token file for an authenticated remote server",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="HTTP and operation polling timeout in seconds (default: 30)",
    )


def client_from_args(args: argparse.Namespace) -> FastSimHttpClient:
    token = None
    if args.token_file is not None:
        token = args.token_file.read_text(encoding="utf-8").strip()
        if not token:
            raise RuntimeError("the bearer-token file is empty")
    return FastSimHttpClient(args.base_url, timeout_s=args.timeout, bearer_token=token)


def operation_id(submission: dict[str, Any]) -> str:
    value = submission.get("operation_id")
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"the submission has no operation_id: {submission}")
    return value


def wait_for_operation(
    client: FastSimHttpClient,
    submitted: str | dict[str, Any],
    *,
    timeout_s: float,
) -> dict[str, Any]:
    identifier = submitted if isinstance(submitted, str) else operation_id(submitted)
    deadline = time.monotonic() + timeout_s
    while True:
        value = client.get_json(f"/api/v1/operations/{urllib.parse.quote(identifier, safe='')}")
        state = value.get("state")
        if state in TERMINAL_OPERATION_STATES:
            return value
        if time.monotonic() >= deadline:
            raise TimeoutError(f"operation {identifier} did not finish within {timeout_s:g} seconds")
        time.sleep(0.05)


def require_succeeded(operation: dict[str, Any]) -> dict[str, Any]:
    if operation.get("state") != "succeeded":
        raise RuntimeError(f"operation did not succeed: {operation}")
    return operation


def query_path(path: str, parameters: list[tuple[str, object]]) -> str:
    return f"{path}?{urllib.parse.urlencode(parameters, doseq=True)}"


def print_json(label: str, value: object) -> None:
    print(f"{label}:\n{json.dumps(value, indent=2, ensure_ascii=False)}")


def start_run(client: FastSimHttpClient, timeout_s: float) -> dict[str, Any]:
    return require_succeeded(wait_for_operation(client, client.post_json("/api/v1/run/start"), timeout_s=timeout_s))


def stop_run(client: FastSimHttpClient, timeout_s: float) -> dict[str, Any]:
    return require_succeeded(wait_for_operation(client, client.post_json("/api/v1/run/stop"), timeout_s=timeout_s))
