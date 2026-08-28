from __future__ import annotations

import asyncio
import hashlib
import math
import threading
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

import numpy as np
import pytest

import fastsim.application.kinematics as kinematics_implementation
from fastsim.api import KinematicsSolveError, KinematicsSolveErrorCode
from fastsim.application.kinematics import ApplicationKinematicsService, KinematicsSolveValues
from fastsim.plan import (
    ExecutionPlan,
    FrozenDict,
    ResolvedComponent,
    ResourceRecord,
    ScenarioPlan,
    content_digest,
    freeze,
)
from fastsim.runtime import (
    BackendTick,
    RuntimeKernel,
    RuntimeService,
    WorldStateFieldSchema,
    WorldStateValue,
)

spi = pytest.importorskip("fastsim_kinematics_solver_spi")
portable = pytest.importorskip("fastsim_kinematics_solver_portable")

_RUN_ID = "kinematics-test-run"
_URDF = f"""
<robot name="two_link">
  <link name="base"/><link name="link1"/><link name="link2"/><link name="tool"/>
  <joint name="shoulder" type="revolute">
    <parent link="base"/><child link="link1"/><axis xyz="0 0 1"/>
    <limit lower="{-math.pi}" upper="{math.pi}" effort="1" velocity="1"/>
  </joint>
  <joint name="elbow" type="continuous">
    <parent link="link1"/><child link="link2"/><origin xyz="1 0 0"/><axis xyz="0 0 1"/>
  </joint>
  <joint name="tool_fixed" type="fixed">
    <parent link="link2"/><child link="tool"/><origin xyz="1 0 0"/>
  </joint>
</robot>
"""


@dataclass(frozen=True, slots=True)
class _Distribution:
    name: str
    version: str


class _EntryPoint:
    group = "fastsim.kinematics_solvers"

    def __init__(self, load, *, version: str = "0.1.0") -> None:
        descriptor = load().descriptor
        self.name = descriptor.entry_point_name
        self.value = descriptor.entry_point_value
        self.dist = _Distribution(cast(str, descriptor.distribution), version)
        self._load = load

    def load(self):
        return self._load


class _Backend:
    def __init__(self, joint_ids: tuple[str, ...], positions: tuple[float, ...]) -> None:
        self.joint_ids = joint_ids
        self.positions = positions
        self.tick = 0

    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        del plan, seed
        self.tick = 0
        return BackendTick(0, 0.0)

    def reset(self, *, seed: int) -> BackendTick:
        del seed
        self.tick = 0
        return BackendTick(0, 0.0)

    def step(self) -> BackendTick:
        self.tick += 1
        return BackendTick(self.tick, self.tick / 60.0)

    def read_observation(self, entity_id: str, provider_key: str) -> object:
        raise AssertionError(f"unexpected observation read: {entity_id}.{provider_key}")

    def read_world_state(self) -> Mapping[str, WorldStateValue]:
        path = "robots.arm.joint_position"
        return MappingProxyType(
            {
                path: WorldStateValue(
                    WorldStateFieldSchema(
                        path=path,
                        dtype="float64",
                        shape=(len(self.positions),),
                        unit="rad",
                        frame="robots.arm/base",
                        provider="test.backend",
                        provider_version="1",
                    ),
                    np.asarray(self.positions, dtype=np.float64),
                )
            }
        )

    def close(self) -> None:
        return None


def _frozen(value: object) -> FrozenDict[str, Any]:
    result = freeze(value)
    assert isinstance(result, FrozenDict)
    return cast(FrozenDict[str, Any], result)


def _resource(path: Path, *, name: str, role: str, media_type: str) -> ResourceRecord:
    payload = path.read_bytes()
    return ResourceRecord(
        name=name,
        role=role,
        format=media_type,
        requested_uri=f"asset://test/{path.name}",
        resolved_uri=path.as_uri(),
        local_path=str(path),
        sha256=hashlib.sha256(payload).hexdigest(),
        cache_hit=False,
    )


def _plan(
    tmp_path: Path,
    *,
    entity_kind: str = "robot",
    groups: Mapping[str, tuple[str, ...]] | None = None,
    joint_ids: tuple[str, ...] = ("shoulder", "elbow"),
) -> ExecutionPlan:
    urdf = tmp_path / "arm.urdf"
    urdf.write_text(_URDF, encoding="utf-8")
    usd = tmp_path / "arm.usda"
    usd.write_text("#usda 1.0\n", encoding="utf-8")
    semantics = _frozen(
        {
            "frames": ["base", "tool"],
            "groups": {"arm": list(joint_ids)} if groups is None else groups,
            "joints": list(joint_ids),
            "joint_units": {joint_id: "rad" for joint_id in joint_ids},
            "links": ["base", "link1", "link2", "tool"],
        }
    )
    component = ResolvedComponent(
        requested="robot://test/arm",
        identity="robot://test/arm",
        version="1.0.0",
        kind=entity_kind,
        manifest_sha256="a" * 64,
        manifest_source=str(tmp_path / "manifest.yaml"),
        variant="isaaclab",
        capabilities=(),
        requires=(),
        semantics=semantics,
        defaults=FrozenDict(),
        config_schema=FrozenDict(),
        resources=(
            _resource(usd, name="simulation", role="simulation", media_type="model/vnd.usd"),
            _resource(urdf, name="kinematics", role="kinematics", media_type="model/vnd.urdf+xml"),
        ),
    )
    component_ref = {
        "identity": component.identity,
        "version": component.version,
        "variant": component.variant,
        "manifest_sha256": component.manifest_sha256,
    }
    entities = _frozen(
        {
            "robots.arm": {
                "id": "robots.arm",
                "kind": entity_kind,
                "enabled": True,
                "component": component_ref,
            }
        }
    )
    scene = _frozen(
        {
            "robots": {
                "arm": {
                    "id": "robots.arm",
                    "kind": entity_kind,
                    "enabled": True,
                    "component": component_ref,
                }
            }
        }
    )
    scenario = ScenarioPlan(
        schema="fastsim-scenario-plan/1",
        source=FrozenDict({"authoring_path": "scenario", "kind": "inline"}),
        scene=scene,
        behavior=None,
        evaluation=None,
        digest=content_digest(
            {
                "behavior": None,
                "evaluation": None,
                "scene": scene,
                "schema": "fastsim-scenario-plan/1",
            }
        ),
    )
    provisional = ExecutionPlan(
        schema="fastsim-execution-plan/2",
        name="kinematics-test",
        backend="isaaclab",
        runtime=FrozenDict(),
        scenario=scenario,
        entities=entities,
        control=FrozenDict(),
        plugins=FrozenDict(),
        components=(component,),
        provenance=FrozenDict(),
        authoring_sha256="b" * 64,
        effective_sha256="c" * 64,
        digest="0" * 64,
    )
    return replace(provisional, digest=content_digest(provisional.to_dict(include_digest=False, portable=True)))


def _entry_points(factory=portable.solver_factory, *, version: str = "0.1.0"):
    return lambda: (_EntryPoint(factory, version=version),)


@asynccontextmanager
async def _service(
    tmp_path: Path,
    *,
    factory=portable.solver_factory,
    entry_points=None,
    groups: Mapping[str, tuple[str, ...]] | None = None,
    joint_ids: tuple[str, ...] = ("shoulder", "elbow"),
    positions: tuple[float, ...] = (0.4, -0.6),
) -> AsyncIterator[tuple[ApplicationKinematicsService, RuntimeService, ExecutionPlan]]:
    plan = _plan(tmp_path, groups=groups, joint_ids=joint_ids)
    runtime = RuntimeService(RuntimeKernel(plan, _Backend(joint_ids, positions), run_id=_RUN_ID))
    runtime.prepare(timeout=1.0)
    service = ApplicationKinematicsService(
        plan,
        runtime,
        run_id=_RUN_ID,
        entry_points=_entry_points(factory) if entry_points is None else entry_points,
    )
    try:
        yield service, runtime, plan
    finally:
        await service.close(time.monotonic() + 2.0)
        runtime.close(timeout=1.0)


def _values(*, request_id: str = "request-1", group: str | None = "arm", timeout_s: float = 1.0):
    shoulder = 0.65
    elbow = -0.9
    total = shoulder + elbow
    return KinematicsSolveValues(
        robot="arm",
        base_frame="base",
        tip_frame="tool",
        xyz_m=(math.cos(shoulder) + math.cos(total), math.sin(shoulder) + math.sin(total), 0.0),
        quat_xyzw=(0.0, 0.0, math.sin(total / 2.0), math.cos(total / 2.0)),
        reference_frame=None,
        request_id=request_id,
        group=group,
        start=None,
        locked_joints=(),
        position_tolerance_m=1e-6,
        orientation_tolerance_rad=1e-6,
        max_iterations=1000,
        timeout_s=timeout_s,
        collision_mode="none",
        seed=3,
        max_solutions=1,
    )


def test_descriptor_activation_is_lazy_and_does_not_create_worker_threads(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _service(tmp_path) as (service, _runtime, _plan_value):
            assert not service.activated
            assert service._executor is None
            descriptor = await service.descriptor()
            assert descriptor.solver_id == "kinematics-solver://fastsim/portable"
            assert service.activated
            assert service._executor is None

    asyncio.run(scenario())


def test_missing_optional_spi_is_one_stable_service_unavailable_error(tmp_path: Path, monkeypatch) -> None:
    def missing(name: str):
        assert name == "fastsim_kinematics_solver_spi"
        raise ModuleNotFoundError(name)

    monkeypatch.setattr(kinematics_implementation, "import_module", missing)

    async def scenario() -> None:
        async with _service(tmp_path) as (service, _runtime, _plan_value):
            with pytest.raises(KinematicsSolveError) as captured:
                await service.descriptor()
            assert captured.value.code is KinematicsSolveErrorCode.SERVICE_UNAVAILABLE
            assert not service.activated

    asyncio.run(scenario())


def test_beginner_solve_reads_current_state_and_returns_fk_verified_solution(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _service(tmp_path) as (service, _runtime, _plan_value):
            response = await service.solve_values(_values())
            assert response.status is spi.SolveStatus.SUCCESS, response
            assert response.request_id == "request-1"
            assert response.run_id == _RUN_ID
            assert response.generation == 1
            assert response.robot_entity_id == "robots.arm"
            solution = response.solutions[0]
            assert solution.joints.joint_ids == ("shoulder", "elbow")
            assert solution.joints.units == ("rad", "rad")
            assert solution.position_residual_m <= 1e-6
            assert solution.orientation_residual_rad <= 1e-6

    asyncio.run(scenario())


def test_explicit_group_selects_one_chain_from_multi_resource_robot_state(tmp_path: Path) -> None:
    async def scenario() -> None:
        groups = {"arm": ("shoulder", "elbow"), "gripper": ("finger",)}
        async with _service(
            tmp_path,
            groups=groups,
            joint_ids=("shoulder", "elbow", "finger"),
            positions=(0.4, -0.6, 0.02),
        ) as (service, _runtime, _plan_value):
            response = await service.solve_values(_values(group="arm"))
            assert response.status is spi.SolveStatus.SUCCESS, response
            assert response.solutions[0].joints.joint_ids == ("shoulder", "elbow")

    asyncio.run(scenario())


def test_provider_runs_off_owner_loop_and_completed_request_is_idempotent(tmp_path: Path) -> None:
    class RecordingSolver:
        def __init__(self, model, config) -> None:
            self.inner = portable.PortableKinematicsSolver(model, config)
            self.solve_threads: list[int] = []
            self.solve_calls = 0

        @property
        def descriptor(self):
            return self.inner.descriptor

        @property
        def model_digest(self):
            return self.inner.model_digest

        def forward(self, **values):
            return self.inner.forward(**values)

        def solve(self, request, cancellation=None):
            self.solve_threads.append(threading.get_ident())
            self.solve_calls += 1
            return self.inner.solve(request, cancellation)

        def close(self) -> None:
            self.inner.close()

    class Factory:
        descriptor = portable.portable_solver_descriptor()

        def __init__(self) -> None:
            self.solver: RecordingSolver | None = None

        def create(self, model, config):
            self.solver = RecordingSolver(model, config)
            return self.solver

    factory = Factory()

    async def scenario() -> None:
        owner = threading.get_ident()
        async with _service(tmp_path, factory=lambda: factory) as (service, _runtime, _plan_value):
            first = await service.solve_values(_values())
            request = spi.IKRequest(
                request_id=first.request_id,
                run_id=first.run_id,
                generation=first.generation,
                robot_entity_id=first.robot_entity_id,
                base_frame_id=first.base_frame_id,
                tip_frame_id=first.tip_frame_id,
                target=spi.Pose("base", _values().xyz_m, _values().quat_xyzw),
                start=spi.JointState(("shoulder", "elbow"), (0.4, -0.6), ("rad", "rad")),
                position_tolerance_m=1e-6,
                orientation_tolerance_rad=1e-6,
                max_iterations=1000,
                timeout_s=1.0,
                collision_mode=spi.CollisionMode.NONE,
                seed=3,
            )
            second = await service.solve(request)
            assert second is first
            assert factory.solver is not None
            assert factory.solver.solve_calls == 1
            assert factory.solver.solve_threads == [factory.solver.solve_threads[0]]
            assert factory.solver.solve_threads[0] != owner

            conflicting = replace(request, target=spi.Pose("base", (3.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)))
            with pytest.raises(KinematicsSolveError) as captured:
                await service.solve(conflicting)
            assert captured.value.code is KinematicsSolveErrorCode.REQUEST_CONFLICT

    asyncio.run(scenario())


def test_compiled_model_read_and_provider_creation_run_off_owner_loop(tmp_path: Path, monkeypatch) -> None:
    read_threads: list[int] = []
    create_threads: list[int] = []
    original_read = kinematics_implementation._read_compiled_urdf

    def recording_read(resource):
        read_threads.append(threading.get_ident())
        return original_read(resource)

    class RecordingFactory:
        descriptor = portable.portable_solver_descriptor()

        def create(self, model, config):
            create_threads.append(threading.get_ident())
            return portable.PortableKinematicsSolver(model, config)

    monkeypatch.setattr(kinematics_implementation, "_read_compiled_urdf", recording_read)

    async def scenario() -> None:
        owner = threading.get_ident()
        async with _service(tmp_path, factory=RecordingFactory) as (service, _runtime, _plan_value):
            response = await service.solve_values(_values())
            assert response.status is spi.SolveStatus.SUCCESS
            assert read_threads and all(thread_id != owner for thread_id in read_threads)
            assert create_threads and all(thread_id != owner for thread_id in create_threads)

    asyncio.run(scenario())


def test_reset_mid_solve_discards_old_generation_result(tmp_path: Path) -> None:
    entered = threading.Event()
    release = threading.Event()

    class BlockingSolver:
        def __init__(self, model, config) -> None:
            self.inner = portable.PortableKinematicsSolver(model, config)

        @property
        def descriptor(self):
            return self.inner.descriptor

        @property
        def model_digest(self):
            return self.inner.model_digest

        def forward(self, **values):
            return self.inner.forward(**values)

        def solve(self, request, cancellation=None):
            entered.set()
            assert release.wait(2.0)
            return self.inner.solve(request, cancellation)

        def close(self) -> None:
            self.inner.close()

    class Factory:
        descriptor = portable.portable_solver_descriptor()

        def create(self, model, config):
            return BlockingSolver(model, config)

    async def scenario() -> None:
        async with _service(tmp_path, factory=Factory) as (service, runtime, _plan_value):
            task = asyncio.create_task(service.solve_values(_values()))
            assert await asyncio.to_thread(entered.wait, 1.0)
            reset = runtime.reset(timeout=1.0)
            service.fence_generation(reset.generation)
            release.set()
            with pytest.raises(KinematicsSolveError) as captured:
                await task
            assert captured.value.code is KinematicsSolveErrorCode.STALE_GENERATION
            assert captured.value.generation == 1

    asyncio.run(scenario())


def test_core_timeout_is_bounded_and_propagates_provider_cancellation(tmp_path: Path) -> None:
    observed_cancel = threading.Event()

    class SlowSolver:
        def __init__(self, model, config) -> None:
            self.inner = portable.PortableKinematicsSolver(model, config)
            self.calls = 0

        @property
        def descriptor(self):
            return self.inner.descriptor

        @property
        def model_digest(self):
            return self.inner.model_digest

        def forward(self, **values):
            return self.inner.forward(**values)

        def solve(self, request, cancellation=None):
            self.calls += 1
            if self.calls == 1:
                return self.inner.solve(request, cancellation)
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if cancellation is not None and cancellation.is_cancelled():
                    observed_cancel.set()
                    return self.inner.solve(request, cancellation)
                time.sleep(0.001)
            return self.inner.solve(request, cancellation)

        def close(self) -> None:
            self.inner.close()

    class Factory:
        descriptor = portable.portable_solver_descriptor()

        def create(self, model, config):
            return SlowSolver(model, config)

    async def scenario() -> None:
        async with _service(tmp_path, factory=Factory) as (service, _runtime, _plan_value):
            warm = await service.solve_values(_values(request_id="warmup"))
            assert warm.status is spi.SolveStatus.SUCCESS
            with pytest.raises(KinematicsSolveError) as captured:
                await service.solve_values(_values(timeout_s=0.01))
            assert captured.value.code is KinematicsSolveErrorCode.TIMEOUT
            assert await asyncio.to_thread(observed_cancel.wait, 1.0)

    asyncio.run(scenario())


def test_timed_out_factory_creation_closes_late_solver_without_publishing_it(tmp_path: Path) -> None:
    entered = threading.Event()
    release = threading.Event()
    closed = threading.Event()

    class ClosingSolver:
        def __init__(self, model, config) -> None:
            self.inner = portable.PortableKinematicsSolver(model, config)

        @property
        def descriptor(self):
            return self.inner.descriptor

        @property
        def model_digest(self):
            return self.inner.model_digest

        def forward(self, **values):
            return self.inner.forward(**values)

        def solve(self, request, cancellation=None):
            return self.inner.solve(request, cancellation)

        def close(self) -> None:
            self.inner.close()
            closed.set()

    class SlowFactory:
        descriptor = portable.portable_solver_descriptor()

        def create(self, model, config):
            entered.set()
            assert release.wait(2.0)
            return ClosingSolver(model, config)

    async def scenario() -> None:
        async with _service(tmp_path, factory=SlowFactory) as (service, _runtime, _plan_value):
            task = asyncio.create_task(service.solve_values(_values(timeout_s=0.01)))
            assert await asyncio.to_thread(entered.wait, 1.0)
            with pytest.raises(KinematicsSolveError) as captured:
                await task
            assert captured.value.code is KinematicsSolveErrorCode.TIMEOUT
            release.set()
            assert await asyncio.to_thread(closed.wait, 1.0)
            assert not service._solvers

    asyncio.run(scenario())


def test_caller_cancellation_reaches_provider_and_does_not_publish_a_response(tmp_path: Path) -> None:
    entered = threading.Event()
    observed_cancel = threading.Event()

    class CancellableSolver:
        def __init__(self, model, config) -> None:
            self.inner = portable.PortableKinematicsSolver(model, config)

        @property
        def descriptor(self):
            return self.inner.descriptor

        @property
        def model_digest(self):
            return self.inner.model_digest

        def forward(self, **values):
            return self.inner.forward(**values)

        def solve(self, request, cancellation=None):
            entered.set()
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if cancellation is not None and cancellation.is_cancelled():
                    observed_cancel.set()
                    return self.inner.solve(request, cancellation)
                time.sleep(0.001)
            return self.inner.solve(request, cancellation)

        def close(self) -> None:
            self.inner.close()

    class Factory:
        descriptor = portable.portable_solver_descriptor()

        def create(self, model, config):
            return CancellableSolver(model, config)

    async def scenario() -> None:
        async with _service(tmp_path, factory=Factory) as (service, _runtime, _plan_value):
            task = asyncio.create_task(service.solve_values(_values(timeout_s=1.0)))
            assert await asyncio.to_thread(entered.wait, 1.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await asyncio.to_thread(observed_cancel.wait, 1.0)
            assert not service._completed

    asyncio.run(scenario())


def test_solve_capacity_is_bounded_while_provider_work_is_in_flight(tmp_path: Path) -> None:
    entered = threading.Event()
    release = threading.Event()

    class GatedSolver:
        def __init__(self, model, config) -> None:
            self.inner = portable.PortableKinematicsSolver(model, config)

        @property
        def descriptor(self):
            return self.inner.descriptor

        @property
        def model_digest(self):
            return self.inner.model_digest

        def forward(self, **values):
            return self.inner.forward(**values)

        def solve(self, request, cancellation=None):
            entered.set()
            assert release.wait(2.0)
            return self.inner.solve(request, cancellation)

        def close(self) -> None:
            self.inner.close()

    class Factory:
        descriptor = portable.portable_solver_descriptor()

        def create(self, model, config):
            return GatedSolver(model, config)

    async def scenario() -> None:
        async with _service(tmp_path, factory=Factory) as (service, _runtime, _plan_value):
            tasks = tuple(
                asyncio.create_task(service.solve_values(_values(request_id=f"request-{index}", timeout_s=2.0)))
                for index in range(8)
            )
            assert await asyncio.to_thread(entered.wait, 1.0)
            for _ in range(100):
                if len(service._active) == 8:
                    break
                await asyncio.sleep(0)
            assert len(service._active) == 8
            with pytest.raises(KinematicsSolveError) as captured:
                await service.solve_values(_values(request_id="request-over-capacity", timeout_s=2.0))
            assert captured.value.code is KinematicsSolveErrorCode.CAPACITY_EXHAUSTED
            release.set()
            responses = await asyncio.gather(*tasks)
            assert all(response.status is spi.SolveStatus.SUCCESS for response in responses)

    asyncio.run(scenario())


def test_missing_provider_bad_provenance_and_tampered_model_are_rejected(tmp_path: Path) -> None:
    async def scenario() -> None:
        plan = _plan(tmp_path)
        runtime = RuntimeService(RuntimeKernel(plan, _Backend(("shoulder", "elbow"), (0.0, 0.0)), run_id=_RUN_ID))
        runtime.prepare(timeout=1.0)
        missing = ApplicationKinematicsService(plan, runtime, run_id=_RUN_ID, entry_points=lambda: ())
        try:
            with pytest.raises(KinematicsSolveError) as captured:
                await missing.descriptor()
            assert captured.value.code is KinematicsSolveErrorCode.SOLVER_NOT_FOUND
        finally:
            await missing.close(time.monotonic() + 1.0)

        bad = ApplicationKinematicsService(
            plan,
            runtime,
            run_id=_RUN_ID,
            entry_points=_entry_points(portable.solver_factory, version="9.9.9"),
        )
        try:
            with pytest.raises(KinematicsSolveError) as captured:
                await bad.descriptor()
            assert captured.value.code is KinematicsSolveErrorCode.SERVICE_UNAVAILABLE
        finally:
            await bad.close(time.monotonic() + 1.0)

        resource = next(item for item in plan.components[0].resources if item.role == "kinematics")
        Path(resource.local_path).write_text(_URDF + "<!-- changed -->", encoding="utf-8")
        tampered = ApplicationKinematicsService(
            plan,
            runtime,
            run_id=_RUN_ID,
            entry_points=_entry_points(),
        )
        try:
            with pytest.raises(KinematicsSolveError) as captured:
                await tampered.solve_values(_values())
            assert captured.value.code is KinematicsSolveErrorCode.MODEL_UNAVAILABLE
        finally:
            await tampered.close(time.monotonic() + 1.0)
            runtime.close(timeout=1.0)

    asyncio.run(scenario())


def test_symlink_model_source_is_rejected_even_when_content_digest_matches(tmp_path: Path) -> None:
    async def scenario() -> None:
        plan = _plan(tmp_path)
        component = plan.components[0]
        original = next(item for item in component.resources if item.role == "kinematics")
        link = tmp_path / "linked-arm.urdf"
        link.symlink_to(original.local_path)
        linked = replace(original, local_path=str(link))
        resources = tuple(linked if item is original else item for item in component.resources)
        plan = replace(plan, components=(replace(component, resources=resources),))
        runtime = RuntimeService(RuntimeKernel(plan, _Backend(("shoulder", "elbow"), (0.0, 0.0)), run_id=_RUN_ID))
        runtime.prepare(timeout=1.0)
        service = ApplicationKinematicsService(plan, runtime, run_id=_RUN_ID, entry_points=_entry_points())
        try:
            with pytest.raises(KinematicsSolveError) as captured:
                await service.solve_values(_values())
            assert captured.value.code is KinematicsSolveErrorCode.MODEL_UNAVAILABLE
        finally:
            await service.close(time.monotonic() + 1.0)
            runtime.close(timeout=1.0)

    asyncio.run(scenario())


def test_provider_cannot_publish_success_with_false_identity_or_residuals(tmp_path: Path) -> None:
    class InvalidResponseSolver:
        def __init__(self, model, config) -> None:
            self.inner = portable.PortableKinematicsSolver(model, config)

        @property
        def descriptor(self):
            return self.inner.descriptor

        @property
        def model_digest(self):
            return self.inner.model_digest

        def forward(self, **values):
            return self.inner.forward(**values)

        def solve(self, request, cancellation=None):
            response = self.inner.solve(request, cancellation)
            solution = replace(response.solutions[0], position_residual_m=request.position_tolerance_m * 2.0)
            return replace(response, algorithm="unpublished-algorithm", solutions=(solution,))

        def close(self) -> None:
            self.inner.close()

    class Factory:
        descriptor = portable.portable_solver_descriptor()

        def create(self, model, config):
            return InvalidResponseSolver(model, config)

    async def scenario() -> None:
        async with _service(tmp_path, factory=Factory) as (service, _runtime, _plan_value):
            with pytest.raises(KinematicsSolveError) as captured:
                await service.solve_values(_values())
            assert captured.value.code is KinematicsSolveErrorCode.PROVIDER_FAILURE
            assert not service._completed

    asyncio.run(scenario())


def test_non_robot_entity_is_never_inferred_as_a_kinematics_robot(tmp_path: Path) -> None:
    async def scenario() -> None:
        plan = _plan(tmp_path, entity_kind="articulation")
        runtime = RuntimeService(RuntimeKernel(plan, _Backend(("shoulder", "elbow"), (0.0, 0.0)), run_id=_RUN_ID))
        runtime.prepare(timeout=1.0)
        service = ApplicationKinematicsService(plan, runtime, run_id=_RUN_ID, entry_points=_entry_points())
        try:
            with pytest.raises(KinematicsSolveError) as captured:
                await service.solve_values(_values())
            assert captured.value.code is KinematicsSolveErrorCode.ENTITY_NOT_ROBOT
        finally:
            await service.close(time.monotonic() + 1.0)
            runtime.close(timeout=1.0)

    asyncio.run(scenario())
