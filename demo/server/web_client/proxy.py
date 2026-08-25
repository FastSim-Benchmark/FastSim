"""Method-specific same-origin proxy policy for one loopback FastSim Server."""

from __future__ import annotations

import asyncio
import json
import re
import urllib.error
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final, Protocol

from fastapi import Request

MAX_BROWSER_REQUEST_BYTES: Final = 1024 * 1024
MAX_BROWSER_RESPONSE_BYTES: Final = 16 * 1024 * 1024
PROXY_TRANSPORT_MARGIN_S: Final = 5.0

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_ENTITY = r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}"
_PLUGIN = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"

_GET_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"/health/(?:live|ready)",
        r"/api/v1",
        r"/api/v1/capabilities",
        r"/api/v1/run(?:/snapshot)?",
        r"/api/v1/scenario(?:/(?:source|scene|behavior|evaluation))?",
        r"/api/v1/plugins/status",
        rf"/api/v1/plugins/{_PLUGIN}/status",
        r"/api/v1/plugins/events",
        r"/api/v1/state",
        r"/api/v1/control/(?:targets|state)",
        rf"/api/v1/operations(?:/{_UUID})?",
        r"/api/v1/scene/(?:catalog|state)",
        r"/api/v1/frames/(?:catalog|transform)",
        r"/api/v1/geometry/(?:capabilities|catalog|transforms)",
        rf"/api/v1/cameras/{_ENTITY}/(?:rgb|png)",
        rf"/api/v1/fluids/{_ENTITY}/particles",
    )
)
_LIFECYCLE_POST_PATTERN = re.compile(r"/api/v1/run/(?:prepare|start|pause|resume|step|reset|stop|close)")
_CONTROL_WRITE_POST_PATTERN = re.compile(r"/api/v1/control/(?:joint-paths|tracks)")
_POST_PATTERNS = (_LIFECYCLE_POST_PATTERN, _CONTROL_WRITE_POST_PATTERN)
_DELETE_PATTERNS = (re.compile(rf"/api/v1/operations/{_UUID}"),)
_ALLOWED_BY_METHOD = {
    "GET": _GET_PATTERNS,
    "POST": _POST_PATTERNS,
    "DELETE": _DELETE_PATTERNS,
}
_FORWARD_REQUEST_HEADERS = frozenset({"accept", "content-type", "idempotency-key", "range"})
_FORWARD_RESPONSE_HEADERS = frozenset(
    {
        "accept-ranges",
        "cache-control",
        "content-range",
        "content-type",
        "location",
        "retry-after",
    }
)


class ProxyPolicyError(ValueError):
    """The browser request is outside the fixed FastSim proxy policy."""


class UpstreamUnavailableError(RuntimeError):
    """The owned FastSim Server child cannot currently answer."""


class _ReadableResponseBody(Protocol):
    def read(self, size: int = -1, /) -> bytes:
        """Read at most ``size`` response bytes."""


@dataclass(frozen=True, slots=True)
class UpstreamResponse:
    status: int
    headers: dict[str, str]
    body: bytes


@dataclass(frozen=True, slots=True)
class ProxyTimeoutPolicy:
    application_open_timeout_s: float
    control_timeout_s: float
    query_timeout_s: float
    body_read_timeout_s: float


def canonical_proxy_path(raw_path: str) -> str:
    path = "/" + raw_path.lstrip("/")
    if "\\" in path or "//" in path or any(part in {".", ".."} for part in path.split("/")):
        raise ProxyPolicyError("the proxy path is not canonical")
    return path


def proxy_route_allowed(method: str, path: str) -> bool:
    try:
        canonical = canonical_proxy_path(path)
    except ProxyPolicyError:
        return False
    return any(pattern.fullmatch(canonical) for pattern in _ALLOWED_BY_METHOD.get(method.upper(), ()))


def proxy_timeout_for_route(method: str, path: str, policy: ProxyTimeoutPolicy) -> float:
    """Derive a bounded upstream timeout solely from the trusted launch policy."""

    canonical = canonical_proxy_path(path)
    normalized_method = method.upper()
    if not proxy_route_allowed(normalized_method, canonical):
        raise ProxyPolicyError(f"{normalized_method} {canonical} is outside the fixed proxy allowlist")
    if normalized_method == "POST" and _LIFECYCLE_POST_PATTERN.fullmatch(canonical):
        deadline = max(policy.application_open_timeout_s, policy.body_read_timeout_s)
    elif normalized_method == "POST" and _CONTROL_WRITE_POST_PATTERN.fullmatch(canonical):
        deadline = max(
            policy.application_open_timeout_s,
            policy.control_timeout_s,
            policy.body_read_timeout_s,
        )
    else:
        deadline = max(policy.query_timeout_s, policy.body_read_timeout_s)
    return deadline + PROXY_TRANSPORT_MARGIN_S


async def read_bounded_body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            declared_size = int(declared)
        except ValueError as exc:
            raise ProxyPolicyError("Content-Length is invalid") from exc
        if declared_size < 0 or declared_size > MAX_BROWSER_REQUEST_BYTES:
            raise ProxyPolicyError("browser request body exceeds 1 MiB")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BROWSER_REQUEST_BYTES:
            raise ProxyPolicyError("browser request body exceeds 1 MiB")
    return bytes(body)


def selected_request_headers(request: Request) -> dict[str, str]:
    return {name: value for name, value in request.headers.items() if name.lower() in _FORWARD_REQUEST_HEADERS}


def upstream_request(
    base_url: str,
    method: str,
    path: str,
    query: str,
    body: bytes,
    headers: dict[str, str],
    timeout_s: float,
) -> UpstreamResponse:
    target = f"{base_url}{path}"
    if query:
        target = f"{target}?{query}"
    request = urllib.request.Request(
        target,
        data=body if body else None,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as opened:
            return _read_upstream(opened.status, opened.headers.items(), opened)
    except urllib.error.HTTPError as error:
        return _read_upstream(error.code, error.headers.items(), error)
    except urllib.error.URLError as error:
        raise UpstreamUnavailableError(f"FastSim Server is unavailable: {error.reason}") from None


def _read_upstream(
    status: int,
    header_items: Iterable[tuple[str, str]],
    opened: _ReadableResponseBody,
) -> UpstreamResponse:
    body = opened.read(MAX_BROWSER_RESPONSE_BYTES + 1)
    if len(body) > MAX_BROWSER_RESPONSE_BYTES:
        raise UpstreamUnavailableError("FastSim response exceeds the web demo's 16 MiB safety bound")
    headers = {
        name.lower(): value
        for name, value in header_items
        if name.lower() in _FORWARD_RESPONSE_HEADERS or name.lower().startswith("x-fastsim-")
    }
    return UpstreamResponse(status=status, headers=headers, body=body)


async def proxy_to_upstream(
    base_url: str,
    request: Request,
    path: str,
    *,
    timeout_policy: ProxyTimeoutPolicy,
    trusted_origin: str,
) -> UpstreamResponse:
    method = request.method.upper()
    canonical = canonical_proxy_path(path)
    if not proxy_route_allowed(method, canonical):
        raise ProxyPolicyError(f"{method} {canonical} is outside the fixed proxy allowlist")
    if method in {"POST", "DELETE"}:
        _require_same_origin_browser(request, trusted_origin=trusted_origin)
    body = await read_bounded_body(request)
    if method == "POST" and body and request.headers.get("content-type", "").partition(";")[0] != "application/json":
        raise ProxyPolicyError("proxied POST bodies must use application/json")
    timeout_s = proxy_timeout_for_route(method, canonical, timeout_policy)
    return await asyncio.to_thread(
        upstream_request,
        base_url,
        method,
        canonical,
        request.url.query,
        body,
        selected_request_headers(request),
        timeout_s,
    )


def _require_same_origin_browser(request: Request, *, trusted_origin: str) -> None:
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site == "cross-site":
        raise ProxyPolicyError("cross-site mutation is not allowed")
    origin = request.headers.get("origin")
    if origin is not None and origin != trusted_origin:
        raise ProxyPolicyError("cross-origin mutation is not allowed")


def proxy_error_payload(code: str, message: str) -> bytes:
    return json.dumps(
        {"error": {"code": code, "message": message, "retryable": False}},
        separators=(",", ":"),
    ).encode("utf-8")


__all__ = (
    "MAX_BROWSER_REQUEST_BYTES",
    "MAX_BROWSER_RESPONSE_BYTES",
    "PROXY_TRANSPORT_MARGIN_S",
    "ProxyPolicyError",
    "ProxyTimeoutPolicy",
    "UpstreamResponse",
    "UpstreamUnavailableError",
    "canonical_proxy_path",
    "proxy_error_payload",
    "proxy_route_allowed",
    "proxy_timeout_for_route",
    "proxy_to_upstream",
    "read_bounded_body",
    "selected_request_headers",
    "upstream_request",
)
