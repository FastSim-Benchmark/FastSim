from __future__ import annotations

import asyncio
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from tests.unit.application.test_kinematics_service import (
    _RUN_ID,
    _Backend,
    _entry_points,
    _plan,
    _service,
    _values,
    portable,
    spi,
)

from fastsim.application.kinematics import ApplicationKinematicsService
from fastsim.plan import content_digest, freeze
from fastsim.runtime import RuntimeKernel, RuntimeService


def test_timed_out_close_can_finish_cleanup_after_solver_stops(tmp_path: Path) -> None:
    entered = threading.Event()
    release = threading.Event()
    resources = []
    close_calls = []

    class Solver:
        def __init__(self, model, config) -> None:
            self.inner = portable.PortableKinematicsSolver(model, config)
            self.resource = tempfile.TemporaryFile()  # noqa: SIM115 - owned until provider.close
            resources.append(self.resource)

        @property
        def descriptor(self):
            return self.inner.descriptor

        @property
        def model_digest(self):
            return self.inner.model_digest

        def forward(self, **kwargs):
            return self.inner.forward(**kwargs)

        def solve(self, request, cancellation=None):
            entered.set()
            assert release.wait(3.0)
            return self.inner.solve(request, cancellation)

        def close(self) -> None:
            close_calls.append(1)
            self.inner.close()
            self.resource.close()

    class Factory:
        descriptor = portable.portable_solver_descriptor()

        def create(self, model, config):
            return Solver(model, config)

    async def scenario() -> None:
        try:
            async with _service(tmp_path, factory=Factory) as (service, _runtime, _plan):
                pending = asyncio.create_task(service.solve_values(_values(timeout_s=2.0)))
                assert await asyncio.to_thread(entered.wait, 1.0)
                with pytest.raises(TimeoutError, match="cleanup deadline"):
                    await service.close(time.monotonic() + 0.01)
                assert not resources[0].closed
                release.set()
                await pending
                await service.close(time.monotonic() + 1.0)
                assert resources[0].closed
                assert close_calls == [1]
                await service.close(time.monotonic() + 1.0)
                assert close_calls == [1]
        finally:
            release.set()
            for resource in resources:
                resource.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["timeout", "concurrent_deadline", "failure", "cancel"])
def test_solver_close_ownership_survives_interrupted_cleanup(tmp_path: Path, mode: str) -> None:
    entered = threading.Event()
    release = threading.Event()
    resources = []
    calls = []

    class Solver:
        def __init__(self, model, config) -> None:
            self.inner = portable.PortableKinematicsSolver(model, config)
            self.resource = tempfile.TemporaryFile()  # noqa: SIM115 - owned until provider.close
            resources.append(self.resource)

        @property
        def descriptor(self):
            return self.inner.descriptor

        @property
        def model_digest(self):
            return self.inner.model_digest

        def forward(self, **kwargs):
            return self.inner.forward(**kwargs)

        def solve(self, request, cancellation=None):
            return self.inner.solve(request, cancellation)

        def close(self) -> None:
            calls.append(1)
            entered.set()
            if mode == "failure" and len(calls) == 1:
                raise OSError("injected provider cleanup error")
            assert release.wait(3.0)
            self.resource.close()
            self.inner.close()

    class Factory:
        descriptor = portable.portable_solver_descriptor()

        def create(self, model, config):
            return Solver(model, config)

    async def scenario() -> None:
        try:
            async with _service(tmp_path, factory=Factory) as (service, _runtime, _plan):
                await service.solve_values(_values())
                deadline = time.monotonic() + 0.03 if mode == "timeout" else None
                first = asyncio.create_task(service.close(deadline))
                assert await asyncio.to_thread(entered.wait, 1.0)
                if mode in {"timeout", "failure"}:
                    with pytest.raises(RuntimeError, match="provider close failed"):
                        await first
                elif mode == "cancel":
                    first.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await first
                else:
                    with pytest.raises(TimeoutError, match="cleanup deadline"):
                        await service.close(time.monotonic() + 0.01)
                assert not resources[0].closed
                release.set()
                if mode == "concurrent_deadline":
                    await first
                await service.close(time.monotonic() + 1.0)
                assert resources[0].closed
                assert len(calls) == (2 if mode == "failure" else 1)
                await service.close(time.monotonic() + 1.0)
                assert len(calls) == (2 if mode == "failure" else 1)
        finally:
            release.set()
            for resource in resources:
                resource.close()

    asyncio.run(scenario())


def test_invalid_cleanup_deadline_does_not_close_admission(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _service(tmp_path) as (service, _runtime, _plan):
            with pytest.raises(TypeError, match="deadline"):
                await service.close(float("nan"))
            response = await service.solve_values(_values())
            assert response.status.value == "success"

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["timeout", "failure"])
def test_retry_retains_all_solvers_and_does_not_repeat_successful_close(tmp_path: Path, mode: str) -> None:
    entered = threading.Event()
    release = threading.Event()
    resources = {}
    calls = {"robots.arm": 0, "robots.second": 0}

    class Solver:
        def __init__(self, model, config):
            self.inner = portable.PortableKinematicsSolver(model, config)
            self.identity = model.model_id
            self.resource = tempfile.TemporaryFile()  # noqa: SIM115 - owned until provider.close
            resources[self.identity] = self.resource

        @property
        def descriptor(self):
            return self.inner.descriptor

        @property
        def model_digest(self):
            return self.inner.model_digest

        def forward(self, **kwargs):
            return self.inner.forward(**kwargs)

        def solve(self, request, cancellation=None):
            return self.inner.solve(request, cancellation)

        def close(self):
            calls[self.identity] += 1
            if self.identity == "robots.arm":
                entered.set()
                if mode == "failure" and calls[self.identity] == 1:
                    raise OSError("first solver close failed")
                assert release.wait(3.0)
            self.resource.close()
            self.inner.close()

    class Factory:
        descriptor = portable.portable_solver_descriptor()

        def create(self, model, config):
            return Solver(model, config)

    async def scenario() -> None:
        plan = _plan(tmp_path)
        original = plan.components[0]
        second = replace(original, identity="robot://test/second")
        entity = dict(plan.entities["robots.arm"])
        entity["component"] = {**dict(entity["component"]), "identity": second.identity}
        provisional = replace(
            plan,
            components=(*plan.components, second),
            entities=freeze({**dict(plan.entities), "robots.second": entity}),
        )
        plan = replace(provisional, digest=content_digest(provisional.to_dict(include_digest=False, portable=True)))
        runtime = RuntimeService(RuntimeKernel(plan, _Backend(("shoulder", "elbow"), (0.4, -0.6)), run_id=_RUN_ID))
        runtime.prepare(timeout=1.0)
        service = ApplicationKinematicsService(plan, runtime, run_id=_RUN_ID, entry_points=_entry_points(Factory))
        try:
            await service.solve_values(_values(request_id="first"))
            await service.solve_values(
                replace(
                    _values(request_id="second"),
                    robot="robots.second",
                    start=spi.JointState(("shoulder", "elbow"), (0.4, -0.6), ("rad", "rad")),
                )
            )
            first = asyncio.create_task(service.close(time.monotonic() + (0.03 if mode == "timeout" else 1.0)))
            assert await asyncio.to_thread(entered.wait, 1.0)
            with pytest.raises(RuntimeError, match="provider close failed"):
                await first
            assert calls["robots.second"] == (0 if mode == "timeout" else 1)
            assert resources["robots.second"].closed is (mode == "failure")
            release.set()
            await service.close(time.monotonic() + 1.0)
            assert all(resource.closed for resource in resources.values())
            assert calls == {"robots.arm": 1 if mode == "timeout" else 2, "robots.second": 1}
        finally:
            release.set()
            await service.close(time.monotonic() + 1.0)
            runtime.close(timeout=1.0)
            for resource in resources.values():
                resource.close()

    asyncio.run(scenario())
