from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any, cast

import pytest
from tests.unit.application.test_service_broker import _plan

import fastsim.api.kinematics as kinematics_contract
from fastsim.api import (
    DEFAULT_KINEMATICS_SOLVER_ID,
    KINEMATICS_SOLVE_SERVICE_ID,
    ApplicationKinematicsClient,
    KinematicsSolveError,
    KinematicsSolveErrorCode,
)
from fastsim.application.kinematics import ApplicationKinematicsService, KinematicsSolveValues
from fastsim.runtime import RuntimeService

_ROOT = Path(__file__).resolve().parents[3]


class _RootHarness:
    def __init__(self) -> None:
        self.values: KinematicsSolveValues | None = None
        self.request: object | None = None

    async def kinematics_descriptor_async(self) -> object:
        return "descriptor"

    async def kinematics_solve_values_async(self, values: KinematicsSolveValues) -> object:
        self.values = values
        return "solution"

    async def kinematics_solve_async(self, request: object) -> object:
        self.request = request
        return "advanced-solution"


class _ApplicationHarness:
    def __init__(self) -> None:
        self.root = _RootHarness()
        self.prepared = 0

    async def _ensure_prepared(self) -> None:
        self.prepared += 1

    async def _invoke_kinematics(self, operation) -> object:
        return await operation

    def _root_required(self) -> _RootHarness:
        return self.root


def test_public_service_identity_and_error_values_are_stable() -> None:
    assert KINEMATICS_SOLVE_SERVICE_ID == "fastsim.kinematics.solve@1"
    assert DEFAULT_KINEMATICS_SOLVER_ID == "kinematics-solver://fastsim/portable"
    error = KinematicsSolveError(
        KinematicsSolveErrorCode.STALE_GENERATION,
        "generation changed",
        request_id="request-1",
        run_id="run-1",
        generation=2,
        entity_id="robots.arm",
    )
    assert error.code is KinematicsSolveErrorCode.STALE_GENERATION
    assert error.args == ("generation changed",)
    assert error.__cause__ is None and error.__context__ is None


def test_beginner_client_builds_one_bounded_internal_request_without_spi_types() -> None:
    async def scenario() -> None:
        application = _ApplicationHarness()
        client = ApplicationKinematicsClient(cast(Any, application))

        result = await client.solve(
            "arm",
            "base",
            "tool",
            xyz_m=[1, 0.25, 0],
            quat_xyzw=[0, 0, 0, 2],
            group="arm",
            timeout_s=0.5,
            seed=7,
        )

        assert result == "solution"
        assert application.prepared == 1
        values = application.root.values
        assert values is not None
        assert values.robot == "arm"
        assert values.base_frame == "base"
        assert values.tip_frame == "tool"
        assert values.xyz_m == (1.0, 0.25, 0.0)
        assert values.quat_xyzw == (0.0, 0.0, 0.0, 2.0)
        assert values.group == "arm"
        assert values.start is None
        assert values.request_id and len(values.request_id) == 32
        assert values.timeout_s == 0.5
        assert values.seed == 7

        assert await client.descriptor() == "descriptor"
        advanced = object()
        assert await client.solve_request(advanced) == "advanced-solution"
        assert application.root.request is advanced

    import asyncio

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("changes", "error_type"),
    (
        ({"robot": ""}, TypeError),
        ({"xyz_m": (0.0, 0.0)}, ValueError),
        ({"quat_xyzw": (0.0, float("nan"), 0.0, 1.0)}, TypeError),
        ({"quat_xyzw": (0.0, 0.0, 0.0, 0.0)}, ValueError),
        ({"base_frame": "not a frame"}, TypeError),
        ({"request_id": "not an identifier"}, TypeError),
        ({"position_tolerance_m": 0.0}, ValueError),
        ({"position_tolerance_m": 1_001.0}, ValueError),
        ({"orientation_tolerance_rad": 4.0}, ValueError),
        ({"max_iterations": 1.5}, TypeError),
        ({"max_iterations": 0}, ValueError),
        ({"timeout_s": 301.0}, ValueError),
        ({"collision_mode": "automatic"}, ValueError),
        ({"seed": True}, TypeError),
        ({"max_solutions": 65}, ValueError),
        ({"locked_joints": "not-a-sequence"}, TypeError),
    ),
)
def test_beginner_client_rejects_malformed_values_before_owner_loop(
    changes: dict[str, object],
    error_type: type[Exception],
) -> None:
    async def scenario() -> None:
        application = _ApplicationHarness()
        client = ApplicationKinematicsClient(cast(Any, application))
        values: dict[str, object] = {
            "robot": "arm",
            "base_frame": "base",
            "tip_frame": "tool",
            "xyz_m": (0.0, 0.0, 0.0),
            "quat_xyzw": (0.0, 0.0, 0.0, 1.0),
        }
        values.update(changes)
        with pytest.raises(error_type):
            await client.solve(**values)  # type: ignore[arg-type]
        assert application.prepared == 0
        assert application.root.values is None

    import asyncio

    asyncio.run(scenario())


def test_optional_spi_exports_fail_with_one_actionable_message_when_not_installed(monkeypatch) -> None:
    def missing(name: str):
        assert name == "fastsim_kinematics_solver_spi"
        raise ModuleNotFoundError(name)

    monkeypatch.setattr(kinematics_contract, "import_module", missing)
    with pytest.raises(ModuleNotFoundError, match="optional 'kinematics' extra"):
        kinematics_contract.__getattr__("Pose")


def test_base_import_never_attempts_to_import_optional_kinematics_packages() -> None:
    script = """
import importlib.abc
import sys

class BlockOptionalKinematics(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith('fastsim_kinematics_solver_'):
            raise AssertionError(f'unexpected optional import: {fullname}')
        return None

sys.meta_path.insert(0, BlockOptionalKinematics())
import fastsim
assert not any(name.startswith('fastsim_kinematics_solver_') for name in sys.modules)
print(fastsim.__version__)
"""
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(_ROOT / "src")
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=_ROOT,
        env=environment,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_solver_packages_are_an_extra_and_never_a_base_dependency() -> None:
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    base = tuple(project["dependencies"])
    extra = tuple(project["optional-dependencies"]["kinematics"])
    assert all("kinematics-solver" not in requirement for requirement in base)
    assert extra == (
        "fastsim-kinematics-solver-portable==0.1.0",
        "fastsim-kinematics-solver-spi==0.1.0",
    )


def test_service_construction_and_close_have_no_discovery_executor_or_thread_cost() -> None:
    async def scenario() -> None:
        calls = 0

        def forbidden_discovery():
            nonlocal calls
            calls += 1
            raise AssertionError("optional discovery must remain dormant")

        runtime = cast(RuntimeService, object.__new__(RuntimeService))
        service = ApplicationKinematicsService(
            _plan({}),
            runtime,
            run_id="lazy-kinematics-run",
            entry_points=forbidden_discovery,
        )
        assert not service.activated
        assert service._executor is None
        assert calls == 0
        await service.close()
        assert calls == 0
        assert service._executor is None

    import asyncio

    asyncio.run(scenario())
