"""Loopback-only web UI and bounded same-origin FastSim HTTP proxy."""

from __future__ import annotations

import ipaddress
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import RequestResponseEndpoint

from web_client.launcher import ChildAlreadyRunningError, ChildSupervisor
from web_client.proxy import (
    ProxyPolicyError,
    ProxyTimeoutPolicy,
    UpstreamUnavailableError,
    proxy_error_payload,
    proxy_to_upstream,
)

STATIC_ROOT = Path(__file__).with_name("static")


def create_web_app(
    supervisor: ChildSupervisor,
    *,
    trusted_web_host: str,
    trusted_web_port: int,
) -> FastAPI:
    """Create the optional demo UI without starting a simulator at import time."""

    trusted_authorities = _trusted_authorities(trusted_web_host, trusted_web_port)
    trusted_origin = _trusted_origin(trusted_web_host, trusted_web_port)
    proxy_timeout_policy = ProxyTimeoutPolicy(
        application_open_timeout_s=supervisor.selection.application_open_timeout_s,
        control_timeout_s=supervisor.selection.control_timeout_s,
        query_timeout_s=supervisor.selection.query_timeout_s,
        body_read_timeout_s=supervisor.selection.body_read_timeout_s,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await supervisor.shutdown()

    app = FastAPI(
        title="FastSim Server Web Client",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.supervisor = supervisor

    @app.exception_handler(ProxyPolicyError)
    async def proxy_policy_error(_: Request, exc: ProxyPolicyError) -> Response:
        return _local_error(403, "local_mutation_denied", str(exc))

    @app.middleware("http")
    async def browser_security_headers(
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        if request.headers.get("host", "") not in trusted_authorities:
            response = _local_error(
                400,
                "untrusted_host",
                "the Host header does not match this launcher's loopback listener",
            )
        else:
            response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' blob:; style-src 'self'; "
            "script-src 'self'; connect-src 'self'; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_ROOT / "index.html", media_type="text/html")

    @app.get("/local/process/status")
    async def process_status() -> JSONResponse:
        return JSONResponse(supervisor.status(), headers={"Cache-Control": "no-store"})

    @app.post("/local/process/start")
    async def process_start(request: Request) -> Response:
        _require_local_mutation(request, trusted_origin=trusted_origin)
        try:
            status = await supervisor.start()
        except ChildAlreadyRunningError as exc:
            return _local_error(409, "server_already_running", str(exc))
        except OSError:
            return _local_error(503, "server_start_failed", "fastsim-server could not be started")
        return JSONResponse(status, status_code=202, headers={"Cache-Control": "no-store"})

    @app.post("/local/process/stop")
    async def process_stop(request: Request) -> JSONResponse:
        _require_local_mutation(request, trusted_origin=trusted_origin)
        status = await supervisor.stop()
        return JSONResponse(status, headers={"Cache-Control": "no-store"})

    @app.api_route(
        "/sim/{path:path}",
        methods=["GET", "POST", "DELETE"],
        include_in_schema=False,
    )
    async def simulator_proxy(request: Request, path: str) -> Response:
        if not supervisor.status()["running"]:
            return _local_error(503, "server_not_running", "launch fastsim-server first")
        try:
            upstream = await proxy_to_upstream(
                supervisor.upstream_base_url,
                request,
                path,
                timeout_policy=proxy_timeout_policy,
                trusted_origin=trusted_origin,
            )
        except ProxyPolicyError as exc:
            return _local_error(403, "proxy_route_denied", str(exc))
        except UpstreamUnavailableError as exc:
            return _local_error(502, "upstream_unavailable", str(exc), retryable=True)
        return Response(
            content=upstream.body,
            status_code=upstream.status,
            headers=upstream.headers,
            media_type=None,
        )

    app.mount("/assets", StaticFiles(directory=STATIC_ROOT), name="assets")
    return app


def _require_local_mutation(request: Request, *, trusted_origin: str) -> None:
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site == "cross-site":
        raise ProxyPolicyError("cross-site process mutation is not allowed")
    origin = request.headers.get("origin")
    if origin is not None and origin != trusted_origin:
        raise ProxyPolicyError("cross-origin process mutation is not allowed")


def _trusted_authorities(host: str, port: int) -> frozenset[str]:
    address = ipaddress.ip_address(host)
    literal = f"[{address.compressed}]" if address.version == 6 else address.compressed
    authorities = {f"{literal}:{port}"}
    if port == 80:
        authorities.add(literal)
    return frozenset(authorities)


def _trusted_origin(host: str, port: int) -> str:
    address = ipaddress.ip_address(host)
    literal = f"[{address.compressed}]" if address.version == 6 else address.compressed
    suffix = "" if port == 80 else f":{port}"
    return f"http://{literal}{suffix}"


def _local_error(
    status: int,
    code: str,
    message: str,
    *,
    retryable: bool = False,
) -> Response:
    payload = proxy_error_payload(code, message)
    return Response(
        content=payload,
        status_code=status,
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


__all__ = ("STATIC_ROOT", "create_web_app")
