"""Lazy application-owned execution for ``kinematics.solve@1``."""

from __future__ import annotations

import asyncio
import hashlib
import math
import os
import re
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, replace
from importlib import import_module, metadata
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Any, cast

import numpy as np

from fastsim.api.kinematics import (
    DEFAULT_KINEMATICS_SOLVER_ID,
    KINEMATICS_SOLVE_SERVICE_ID,
    KinematicsSolveError,
    KinematicsSolveErrorCode,
)
from fastsim.plan import ExecutionPlan, FrozenDict, ResolvedComponent, ResourceRecord
from fastsim.runtime import Freshness, RuntimeService, WorldStateSnapshot

_ENTRY_POINT_GROUP = "fastsim.kinematics_solvers"
_SPI_API_VERSION = "fastsim-kinematics-solver/1"
_URDF_MEDIA_TYPE = "model/vnd.urdf+xml"
_MAX_MODEL_BYTES = 32 * 1024 * 1024
_MAX_ACTIVE_SOLVES = 8
_MAX_COMPLETED_SOLVES = 128
_EXECUTOR_WORKERS = 4
_SOLVER_ID = re.compile(r"^kinematics-solver://[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,223}$")


@dataclass(frozen=True, slots=True)
class KinematicsSolveValues:
    """Validated beginner input waiting for an authoritative Run envelope."""

    robot: str
    base_frame: str
    tip_frame: str
    xyz_m: tuple[float, float, float]
    quat_xyzw: tuple[float, float, float, float]
    reference_frame: str | None
    request_id: str
    group: str | None
    start: Any | None
    locked_joints: tuple[Any, ...]
    position_tolerance_m: float
    orientation_tolerance_rad: float
    max_iterations: int
    timeout_s: float
    collision_mode: Any
    seed: int | None
    max_solutions: int


@dataclass(slots=True)
class _SolveRecord:
    intent: Any
    effective: Any
    cancellation: Any
    task: asyncio.Task[Any]


@dataclass(frozen=True, slots=True)
class _CompletedSolve:
    intent: Any
    response: Any


@dataclass(frozen=True, slots=True)
class _RobotModelSource:
    entity_id: str
    component: ResolvedComponent
    resource: ResourceRecord


@dataclass(slots=True)
class _SolverRecord:
    solver: Any
    lock: threading.Lock
    descriptor: Any
    model_digest: str


class _SolverCreationGate:
    """Transfer one newly created solver without a timeout race leak."""

    __slots__ = ("_abandoned", "_lock", "_published")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._abandoned = False
        self._published: Any | None = None

    def publish(self, solver: Any) -> Any:
        with self._lock:
            if not self._abandoned:
                self._published = solver
                return solver
        _close_solver(solver)
        raise RuntimeError("kinematics solver creation was abandoned")

    def claim(self, solver: Any) -> None:
        with self._lock:
            if self._abandoned or self._published is not solver:
                raise RuntimeError("kinematics solver creation ownership was lost")
            self._published = None

    def abandon(self) -> Any | None:
        with self._lock:
            self._abandoned = True
            solver, self._published = self._published, None
            return solver


class ApplicationKinematicsService:
    """One owner-loop-confined, pay-for-play solve service.

    Construction does not import the optional SPI, enumerate entry points, read a
    model, create an executor, or register a Runtime tick hook.  Those costs begin
    only at the first explicit descriptor or solve request.
    """

    __slots__ = (
        "_active",
        "_cleanup_complete",
        "_cleanup_lock",
        "_closed",
        "_closing_solvers",
        "_completed",
        "_config",
        "_entry_points",
        "_executor",
        "_factory",
        "_loop",
        "_model_sources",
        "_orphans",
        "_owner_thread_id",
        "_plan",
        "_run_id",
        "_runtime",
        "_solver_descriptor",
        "_solver_id",
        "_solver_load_lock",
        "_solvers",
        "_spi",
    )

    def __init__(
        self,
        plan: ExecutionPlan,
        runtime: RuntimeService,
        *,
        run_id: str,
        solver_id: str = DEFAULT_KINEMATICS_SOLVER_ID,
        solver_config: Mapping[str, object] | None = None,
        entry_points: Callable[[], Iterable[Any]] | None = None,
    ) -> None:
        if type(plan) is not ExecutionPlan:
            raise TypeError("kinematics service requires an exact ExecutionPlan")
        if not isinstance(runtime, RuntimeService):
            raise TypeError("kinematics service requires RuntimeService")
        if type(run_id) is not str or not run_id:
            raise TypeError("kinematics service run_id must be a non-empty exact string")
        if type(solver_id) is not str or _SOLVER_ID.fullmatch(solver_id) is None:
            raise ValueError("kinematics solver_id must be a canonical kinematics-solver:// identifier")
        self._plan = plan
        self._runtime = runtime
        self._run_id = run_id
        self._solver_id = solver_id
        self._config = _freeze_config({} if solver_config is None else solver_config)
        self._entry_points = _installed_solver_entry_points if entry_points is None else entry_points
        if not callable(self._entry_points):
            raise TypeError("kinematics entry point source must be callable")
        self._owner_thread_id = threading.get_ident()
        self._loop = asyncio.get_running_loop()
        self._spi: ModuleType | None = None
        self._factory: Any | None = None
        self._solver_descriptor: Any | None = None
        self._solver_load_lock = asyncio.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._solvers: dict[tuple[str, str], _SolverRecord] = {}
        self._model_sources: dict[str, _RobotModelSource] = {}
        self._active: dict[tuple[int, str], _SolveRecord] = {}
        self._completed: OrderedDict[tuple[int, str], _CompletedSolve] = OrderedDict()
        self._orphans: set[asyncio.Future[Any]] = set()
        self._closed = False
        self._cleanup_complete = False
        self._cleanup_lock = asyncio.Lock()
        self._closing_solvers: dict[tuple[str, str], asyncio.Future[Any]] = {}

    @property
    def service_id(self) -> str:
        return KINEMATICS_SOLVE_SERVICE_ID

    @property
    def activated(self) -> bool:
        """Whether optional solver discovery has actually run."""

        return self._spi is not None

    async def descriptor(self) -> Any:
        """Return the selected provider descriptor, activating discovery."""

        self._require_owner()
        self._require_open()
        self._activate()
        assert self._solver_descriptor is not None
        return self._solver_descriptor

    async def solve_values(self, values: KinematicsSolveValues) -> Any:
        """Build the canonical SPI request from one committed state envelope."""

        self._require_owner()
        self._require_open()
        if type(values) is not KinematicsSolveValues:
            raise TypeError("kinematics beginner solve requires exact validated values")
        spi = self._load_spi()
        world = self._committed_world()
        entity_id = self._resolve_robot(values.robot)
        start = values.start
        if start is None:
            start = self._current_joint_state(world, entity_id, values.group, spi)
        try:
            target = spi.Pose(
                reference_frame_id=values.base_frame if values.reference_frame is None else values.reference_frame,
                xyz_m=values.xyz_m,
                quat_xyzw=values.quat_xyzw,
            )
            request = spi.IKRequest(
                request_id=values.request_id,
                run_id=self._run_id,
                generation=world.generation,
                robot_entity_id=entity_id,
                base_frame_id=values.base_frame,
                tip_frame_id=values.tip_frame,
                target=target,
                start=start,
                locked_joints=values.locked_joints,
                position_tolerance_m=values.position_tolerance_m,
                orientation_tolerance_rad=values.orientation_tolerance_rad,
                max_iterations=values.max_iterations,
                timeout_s=values.timeout_s,
                collision_mode=values.collision_mode,
                seed=values.seed,
                max_solutions=values.max_solutions,
            )
        except (TypeError, ValueError) as error:
            raise self._error(
                KinematicsSolveErrorCode.SERVICE_UNAVAILABLE,
                f"installed kinematics SPI rejected Core-validated input: {type(error).__name__}",
                request_id=values.request_id,
                generation=world.generation,
                entity_id=entity_id,
            ) from None
        return await self.solve(request)

    async def solve(self, request: Any) -> Any:
        """Solve one canonical request without executing its joint solution."""

        self._require_owner()
        self._require_open()
        spi = self._load_spi()
        if type(request) is not spi.IKRequest:
            raise TypeError("kinematics solve requires an exact IKRequest")
        request_id = cast(str, request.request_id)
        generation = cast(int, request.generation)
        entity_id = cast(str, request.robot_entity_id)
        self._require_current_request(request)
        key = (generation, request_id)
        completed = self._completed.get(key)
        if completed is not None:
            if completed.intent != request:
                raise self._error(
                    KinematicsSolveErrorCode.REQUEST_CONFLICT,
                    "request_id was already completed with different solve input",
                    request_id=request_id,
                    generation=generation,
                    entity_id=entity_id,
                )
            self._completed.move_to_end(key)
            return completed.response
        current = self._active.get(key)
        if current is not None:
            if current.intent != request:
                raise self._error(
                    KinematicsSolveErrorCode.REQUEST_CONFLICT,
                    "request_id is active with different solve input",
                    request_id=request_id,
                    generation=generation,
                    entity_id=entity_id,
                )
            try:
                return await asyncio.shield(current.task)
            except asyncio.CancelledError:
                current.cancellation.cancel()
                raise
        if len(self._active) + len(self._orphans) >= _MAX_ACTIVE_SOLVES:
            raise self._error(
                KinematicsSolveErrorCode.CAPACITY_EXHAUSTED,
                "kinematics solve capacity is exhausted by active or cancelling work",
                request_id=request_id,
                generation=generation,
                entity_id=entity_id,
            )
        effective = request
        if request.start is None:
            world = self._committed_world()
            if world.generation != generation:
                raise self._stale(request, "current state generation changed before solve admission")
            start = self._current_joint_state(world, entity_id, None, spi)
            effective = replace(request, start=start)
        source = self._model_source(entity_id)
        cancellation = spi.CancellationFlag()
        task = asyncio.create_task(
            self._run_solve(request, effective, source, cancellation, spi),
            name=f"fastsim-kinematics:{request_id}",
        )
        record = _SolveRecord(request, effective, cancellation, task)
        self._active[key] = record
        def complete(completed_task: asyncio.Future[Any]) -> None:
            self._complete(key, completed_task)

        task.add_done_callback(complete)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            cancellation.cancel()
            raise

    def fence_generation(self, generation: int) -> None:
        """Cancel every request admitted by an older Runtime generation."""

        self._require_owner()
        if type(generation) is not int or generation <= 0:
            raise ValueError("kinematics generation fence must be a positive exact integer")
        for (request_generation, _), record in tuple(self._active.items()):
            if request_generation != generation:
                record.cancellation.cancel()
        for key in tuple(self._completed):
            if key[0] != generation:
                self._completed.pop(key, None)

    async def close(self, deadline: float | None = None) -> None:
        """Cancel, drain and close every solver under the ownership deadline."""

        self._require_owner()
        _remaining(deadline)
        if self._cleanup_complete:
            return
        self._closed = True
        try:
            await asyncio.wait_for(self._cleanup_lock.acquire(), timeout=_remaining(deadline))
        except TimeoutError:
            raise TimeoutError("kinematics cleanup lock exceeded the application cleanup deadline") from None
        try:
            if not self._cleanup_complete:
                await self._close_owned_solvers(deadline)
        finally:
            self._cleanup_lock.release()

    async def _close_owned_solvers(self, deadline: float | None) -> None:
        for active_record in self._active.values():
            active_record.cancellation.cancel()
        timeout = _remaining(deadline)
        pending = tuple(active_record.task for active_record in self._active.values()) + tuple(self._orphans)
        if pending:
            done, still_pending = await asyncio.wait(pending, timeout=timeout)
            for item in done:
                _consume_future(item)
            if still_pending:
                # Retain both workers and solver ownership until a later close
                # can finish draining. Admission remains permanently closed.
                raise TimeoutError("kinematics work did not stop before the application cleanup deadline")
        failures: list[BaseException] = []
        executor = self._executor
        if executor is not None:
            for key, solver_record in tuple(self._solvers.items()):
                future = self._closing_solvers.get(key)
                if future is None:
                    if _remaining(deadline) == 0.0:
                        failures.append(TimeoutError("kinematics cleanup deadline expired before solver close"))
                        continue
                    future = self._loop.run_in_executor(executor, _close_solver, solver_record.solver)
                    future.add_done_callback(_consume_future)
                    self._closing_solvers[key] = future
                try:
                    await asyncio.wait_for(asyncio.shield(future), timeout=_remaining(deadline))
                except asyncio.CancelledError:
                    raise
                except BaseException as error:
                    failures.append(error)
                    if future.done() and (future.cancelled() or future.exception() is not None):
                        # A completed failure may be retried; an in-flight
                        # closer must be awaited, never invoked a second time.
                        self._closing_solvers.pop(key, None)
                else:
                    self._closing_solvers.pop(key, None)
                    self._solvers.pop(key, None)
        if failures:
            raise RuntimeError(f"kinematics provider close failed: {type(failures[0]).__name__}") from None
        self._solvers.clear()
        self._active.clear()
        self._completed.clear()
        self._model_sources.clear()
        self._factory = None
        self._solver_descriptor = None
        self._shutdown_executor()
        self._cleanup_complete = True

    async def _run_solve(
        self,
        intent: Any,
        effective: Any,
        source: _RobotModelSource,
        cancellation: Any,
        spi: ModuleType,
    ) -> Any:
        self._require_current_request(intent)
        timeout_s = cast(float, intent.timeout_s)
        deadline = time.monotonic() + timeout_s
        worker: asyncio.Future[Any] | None = None
        try:
            solver_record = await asyncio.wait_for(
                self._solver_for(source, spi, deadline=deadline),
                timeout=_remaining(deadline),
            )
            self._require_current_request(intent)
            executor = self._executor_required()
            worker = self._loop.run_in_executor(
                executor,
                _invoke_solver,
                solver_record.solver,
                solver_record.lock,
                effective,
                cancellation,
            )
            response = await asyncio.wait_for(asyncio.shield(worker), timeout=_remaining(deadline))
        except TimeoutError:
            cancellation.cancel()
            if worker is not None:
                self._retain_orphan(worker)
            raise self._error(
                KinematicsSolveErrorCode.TIMEOUT,
                "kinematics provider exceeded the request wall-clock timeout",
                request_id=intent.request_id,
                generation=intent.generation,
                entity_id=intent.robot_entity_id,
            ) from None
        except asyncio.CancelledError:
            cancellation.cancel()
            if worker is not None:
                self._retain_orphan(worker)
            raise
        except KinematicsSolveError:
            raise
        except BaseException as error:
            raise self._error(
                KinematicsSolveErrorCode.PROVIDER_FAILURE,
                f"kinematics provider failed: {type(error).__name__}",
                request_id=intent.request_id,
                generation=intent.generation,
                entity_id=intent.robot_entity_id,
            ) from None
        self._validate_response(effective, response, source, solver_record, spi)
        self._require_current_request(intent, after=True)
        return response

    async def _solver_for(
        self,
        source: _RobotModelSource,
        spi: ModuleType,
        *,
        deadline: float,
    ) -> _SolverRecord:
        key = (source.component.identity, source.resource.sha256)
        existing = self._solvers.get(key)
        if existing is not None:
            return existing
        async with self._solver_load_lock:
            existing = self._solvers.get(key)
            if existing is not None:
                return existing
            self._activate()
            assert self._factory is not None and self._solver_descriptor is not None
            if "urdf" not in self._solver_descriptor.model_formats:
                raise self._error(
                    KinematicsSolveErrorCode.MODEL_UNSUPPORTED,
                    "selected kinematics provider does not support compiled URDF models",
                    entity_id=source.entity_id,
                )
            content = await self._read_model(source.resource, deadline=deadline)
            try:
                model = spi.KinematicsModel(
                    model_id=source.entity_id,
                    format="urdf",
                    content=content,
                    source_uri=source.resource.requested_uri if len(source.resource.requested_uri) <= 4096 else None,
                )
            except (TypeError, ValueError) as error:
                raise self._error(
                    KinematicsSolveErrorCode.MODEL_UNSUPPORTED,
                    f"compiled URDF cannot be represented by the solver SPI: {type(error).__name__}",
                    entity_id=source.entity_id,
                ) from None
            executor = self._executor_required()
            gate = _SolverCreationGate()
            creation = self._loop.run_in_executor(
                executor,
                _create_solver,
                self._factory,
                model,
                self._config,
                gate,
            )
            try:
                solver = await asyncio.wait_for(asyncio.shield(creation), timeout=_remaining(deadline))
            except (TimeoutError, asyncio.CancelledError):
                published = gate.abandon()
                self._retain_orphan(creation)
                if published is not None:
                    closing = self._loop.run_in_executor(executor, _close_solver, published)
                    self._retain_orphan(closing)
                raise
            except BaseException as error:
                raise self._error(
                    KinematicsSolveErrorCode.MODEL_UNSUPPORTED,
                    f"kinematics provider rejected the compiled robot model: {type(error).__name__}",
                    entity_id=source.entity_id,
                ) from None
            try:
                gate.claim(solver)
            except RuntimeError as error:
                with suppress(BaseException):
                    _close_solver(solver)
                raise self._error(
                    KinematicsSolveErrorCode.PROVIDER_FAILURE,
                    f"kinematics solver ownership transfer failed: {type(error).__name__}",
                    entity_id=source.entity_id,
                ) from None
            if not isinstance(solver, spi.KinematicsSolver):
                with suppress(BaseException):
                    _close_solver(solver)
                raise self._error(
                    KinematicsSolveErrorCode.PROVIDER_FAILURE,
                    "kinematics factory returned an object outside the solver SPI",
                    entity_id=source.entity_id,
                )
            try:
                descriptor = solver.descriptor
                model_digest = solver.model_digest
            except BaseException as error:
                with suppress(BaseException):
                    solver.close()
                raise self._error(
                    KinematicsSolveErrorCode.PROVIDER_FAILURE,
                    f"kinematics solver identity could not be read: {type(error).__name__}",
                    entity_id=source.entity_id,
                ) from None
            if descriptor != self._solver_descriptor or type(model_digest) is not str or not model_digest:
                with suppress(BaseException):
                    solver.close()
                raise self._error(
                    KinematicsSolveErrorCode.PROVIDER_FAILURE,
                    "kinematics solver identity differs from its selected factory",
                    entity_id=source.entity_id,
                )
            record = _SolverRecord(solver, threading.Lock(), descriptor, model_digest)
            self._solvers[key] = record
            return record

    async def _read_model(self, resource: ResourceRecord, *, deadline: float) -> str:
        executor = self._executor_required()
        read = self._loop.run_in_executor(executor, _read_compiled_urdf, resource)
        try:
            return await asyncio.wait_for(asyncio.shield(read), timeout=_remaining(deadline))
        except (TimeoutError, asyncio.CancelledError):
            self._retain_orphan(read)
            raise
        except BaseException as error:
            raise self._error(
                KinematicsSolveErrorCode.MODEL_UNAVAILABLE,
                f"compiled URDF resource could not be read: {type(error).__name__}",
            ) from None

    def _activate(self) -> None:
        if self._factory is not None:
            return
        spi = self._load_spi()
        try:
            entries = tuple(self._entry_points())
        except BaseException as error:
            raise self._error(
                KinematicsSolveErrorCode.SERVICE_UNAVAILABLE,
                f"kinematics entry point discovery failed: {type(error).__name__}",
            ) from None
        matches = tuple(
            entry
            for entry in entries
            if getattr(entry, "group", _ENTRY_POINT_GROUP) == _ENTRY_POINT_GROUP
            and getattr(entry, "name", None) == self._solver_id
        )
        if not matches:
            raise self._error(
                KinematicsSolveErrorCode.SOLVER_NOT_FOUND,
                f"selected kinematics solver {self._solver_id!r} is not installed",
            )
        if len(matches) != 1:
            raise self._error(
                KinematicsSolveErrorCode.SERVICE_UNAVAILABLE,
                f"selected kinematics solver {self._solver_id!r} has multiple installed entry points",
            )
        entry = matches[0]
        try:
            loaded = entry.load()
            if isinstance(loaded, type) or (
                callable(loaded) and not isinstance(loaded, spi.KinematicsSolverFactory)
            ):
                factory = loaded()
            else:
                factory = loaded
        except BaseException as error:
            raise self._error(
                KinematicsSolveErrorCode.SERVICE_UNAVAILABLE,
                f"selected kinematics solver failed to load: {type(error).__name__}",
            ) from None
        if not isinstance(factory, spi.KinematicsSolverFactory):
            raise self._error(
                KinematicsSolveErrorCode.SERVICE_UNAVAILABLE,
                "selected entry point did not publish a kinematics solver factory",
            )
        try:
            descriptor = factory.descriptor
        except BaseException as error:
            raise self._error(
                KinematicsSolveErrorCode.SERVICE_UNAVAILABLE,
                f"kinematics factory descriptor could not be read: {type(error).__name__}",
            ) from None
        if type(descriptor) is not spi.KinematicsSolverDescriptor:
            raise self._error(
                KinematicsSolveErrorCode.SERVICE_UNAVAILABLE,
                "kinematics factory descriptor is outside the selected SPI",
            )
        if descriptor.api_version != _SPI_API_VERSION or descriptor.solver_id != self._solver_id:
            raise self._error(
                KinematicsSolveErrorCode.SERVICE_UNAVAILABLE,
                "kinematics factory descriptor does not match the selected service contract",
            )
        _validate_entry_point_provenance(entry, descriptor, self)
        self._factory = factory
        self._solver_descriptor = descriptor

    def _load_spi(self) -> ModuleType:
        if self._spi is not None:
            return self._spi
        try:
            spi = import_module("fastsim_kinematics_solver_spi")
        except ModuleNotFoundError:
            raise self._error(
                KinematicsSolveErrorCode.SERVICE_UNAVAILABLE,
                "kinematics solving requires the optional FastSim kinematics packages",
            ) from None
        if getattr(spi, "KINEMATICS_SOLVER_API_VERSION", None) != _SPI_API_VERSION:
            raise self._error(
                KinematicsSolveErrorCode.SERVICE_UNAVAILABLE,
                "installed kinematics solver SPI version is incompatible",
            )
        self._spi = spi
        return spi

    def _model_source(self, entity_id: str) -> _RobotModelSource:
        cached = self._model_sources.get(entity_id)
        if cached is not None:
            return cached
        entity = self._plan.entities.get(entity_id)
        if not isinstance(entity, FrozenDict):
            raise self._error(KinematicsSolveErrorCode.ENTITY_NOT_FOUND, "robot entity is absent", entity_id=entity_id)
        if entity.get("kind") != "robot":
            raise self._error(
                KinematicsSolveErrorCode.ENTITY_NOT_ROBOT,
                "kinematics solving requires an explicit robot entity",
                entity_id=entity_id,
            )
        if entity.get("enabled") is not True:
            raise self._error(
                KinematicsSolveErrorCode.MODEL_UNAVAILABLE,
                "disabled robot entities do not have an active kinematics model",
                entity_id=entity_id,
            )
        component_ref = entity.get("component")
        if not isinstance(component_ref, FrozenDict):
            raise self._error(
                KinematicsSolveErrorCode.MODEL_UNAVAILABLE,
                "robot entity has no compiled component identity",
                entity_id=entity_id,
            )
        matches = tuple(
            component
            for component in self._plan.components
            if component.kind == "robot"
            and component.identity == component_ref.get("identity")
            and component.version == component_ref.get("version")
            and component.variant == component_ref.get("variant")
            and component.manifest_sha256 == component_ref.get("manifest_sha256")
        )
        if len(matches) != 1:
            raise self._error(
                KinematicsSolveErrorCode.MODEL_UNAVAILABLE,
                "robot entity does not join exactly one compiled component",
                entity_id=entity_id,
            )
        component = matches[0]
        urdfs = tuple(resource for resource in component.resources if resource.format == _URDF_MEDIA_TYPE)
        preferred = tuple(resource for resource in urdfs if resource.role == "kinematics")
        candidates = preferred if preferred else urdfs
        if len(candidates) != 1:
            detail = "no" if not candidates else "multiple"
            raise self._error(
                KinematicsSolveErrorCode.MODEL_UNAVAILABLE,
                f"compiled robot component has {detail} unambiguous URDF kinematics resource",
                entity_id=entity_id,
            )
        source = _RobotModelSource(entity_id, component, candidates[0])
        self._model_sources[entity_id] = source
        return source

    def _resolve_robot(self, value: str) -> str:
        if type(value) is not str or not value:
            raise self._error(KinematicsSolveErrorCode.ENTITY_NOT_FOUND, "robot must be a non-empty entity or alias")
        if value in self._plan.entities:
            entity_id = value
        else:
            matches: list[str] = []
            robots = self._plan.scenario.scene.get("robots")
            if isinstance(robots, FrozenDict):
                record = robots.get(value)
                if isinstance(record, FrozenDict) and type(record.get("id")) is str:
                    matches.append(cast(str, record["id"]))
            if len(matches) != 1:
                raise self._error(
                    KinematicsSolveErrorCode.ENTITY_NOT_FOUND,
                    f"robot alias {value!r} does not resolve to one compiled entity",
                )
            entity_id = matches[0]
        self._model_source(entity_id)
        return entity_id

    def _current_joint_state(
        self,
        world: WorldStateSnapshot,
        entity_id: str,
        group: str | None,
        spi: ModuleType,
    ) -> object:
        source = self._model_source(entity_id)
        semantics = source.component.semantics
        joint_values = semantics.get("joints")
        unit_values = semantics.get("joint_units")
        if not isinstance(joint_values, tuple) or not isinstance(unit_values, FrozenDict):
            raise self._error(
                KinematicsSolveErrorCode.STATE_UNAVAILABLE,
                "compiled robot semantics do not declare ordered joints and units",
                generation=world.generation,
                entity_id=entity_id,
            )
        all_joints = tuple(value for value in joint_values if type(value) is str)
        if len(all_joints) != len(joint_values) or len(set(all_joints)) != len(all_joints):
            raise self._error(
                KinematicsSolveErrorCode.STATE_UNAVAILABLE,
                "compiled robot joint semantics are invalid",
                generation=world.generation,
                entity_id=entity_id,
            )
        joint_ids = _selected_group_joints(semantics, all_joints, group, self, world.generation, entity_id)
        units = tuple(unit_values.get(joint_id) for joint_id in joint_ids)
        if any(unit not in {"rad", "m"} for unit in units):
            raise self._error(
                KinematicsSolveErrorCode.STATE_UNAVAILABLE,
                "compiled robot joint units are unavailable",
                generation=world.generation,
                entity_id=entity_id,
            )
        combined = world.values.get(f"{entity_id}.joint_position")
        by_joint: dict[str, float] = {}
        if combined is not None:
            if (
                combined.freshness is not Freshness.FRESH
                or combined.age_ticks != 0
                or combined.schema.shape != (len(all_joints),)
                or any(unit != combined.schema.unit for unit in tuple(unit_values.get(item) for item in all_joints))
            ):
                raise self._error(
                    KinematicsSolveErrorCode.STATE_UNAVAILABLE,
                    "authoritative robot joint state is stale or differs from compiled semantics",
                    generation=world.generation,
                    entity_id=entity_id,
                )
            try:
                array = np.asarray(combined.value, dtype=np.float64)
            except (TypeError, ValueError, OverflowError):
                raise self._error(
                    KinematicsSolveErrorCode.STATE_UNAVAILABLE,
                    "authoritative robot joint positions cannot be represented as float64",
                    generation=world.generation,
                    entity_id=entity_id,
                ) from None
            if array.shape != (len(all_joints),) or not np.isfinite(array).all():
                raise self._error(
                    KinematicsSolveErrorCode.STATE_UNAVAILABLE,
                    "authoritative robot joint positions are invalid",
                    generation=world.generation,
                    entity_id=entity_id,
                )
            by_joint.update(zip(all_joints, (float(value) for value in array), strict=True))
        else:
            for joint_id in all_joints:
                item = world.values.get(f"{entity_id}.joint_position.{joint_id}")
                if (
                    item is None
                    or item.freshness is not Freshness.FRESH
                    or item.age_ticks != 0
                    or item.schema.shape != (1,)
                    or item.schema.unit != unit_values.get(joint_id)
                ):
                    raise self._error(
                        KinematicsSolveErrorCode.STATE_UNAVAILABLE,
                        f"authoritative state for joint {joint_id!r} is unavailable",
                        generation=world.generation,
                        entity_id=entity_id,
                    )
                try:
                    array = np.asarray(item.value, dtype=np.float64)
                except (TypeError, ValueError, OverflowError):
                    raise self._error(
                        KinematicsSolveErrorCode.STATE_UNAVAILABLE,
                        f"authoritative state for joint {joint_id!r} cannot be represented as float64",
                        generation=world.generation,
                        entity_id=entity_id,
                    ) from None
                if array.shape != (1,) or not np.isfinite(array).all():
                    raise self._error(
                        KinematicsSolveErrorCode.STATE_UNAVAILABLE,
                        f"authoritative state for joint {joint_id!r} is invalid",
                        generation=world.generation,
                        entity_id=entity_id,
                    )
                by_joint[joint_id] = float(array[0])
        try:
            return spi.JointState(
                joint_ids=joint_ids,
                positions=tuple(by_joint[joint_id] for joint_id in joint_ids),
                units=cast(tuple[str, ...], units),
            )
        except (TypeError, ValueError) as error:
            raise self._error(
                KinematicsSolveErrorCode.STATE_UNAVAILABLE,
                f"authoritative joint state violates the solver contract: {type(error).__name__}",
                generation=world.generation,
                entity_id=entity_id,
            ) from None

    def _committed_world(self) -> WorldStateSnapshot:
        committed = self._runtime.committed_state
        if committed is None:
            raise self._error(
                KinematicsSolveErrorCode.STATE_UNAVAILABLE,
                "kinematics solving requires one prepared committed state",
            )
        world, observation = committed
        if (
            type(world) is not WorldStateSnapshot
            or world.run_id != self._run_id
            or observation.run_id != self._run_id
            or (world.generation, world.sim_tick, world.sim_time_s)
            != (observation.generation, observation.sim_tick, observation.sim_time_s)
        ):
            raise self._error(
                KinematicsSolveErrorCode.STATE_UNAVAILABLE,
                "Runtime did not expose one atomic committed state envelope",
            )
        return world

    def _require_current_request(self, request: Any, *, after: bool = False) -> None:
        snapshot = self._runtime.snapshot
        if request.run_id != self._run_id or request.generation != snapshot.generation:
            phase = "after provider completion" if after else "before provider admission"
            raise self._stale(request, f"kinematics request is stale {phase}")

    def _validate_response(
        self,
        request: Any,
        response: Any,
        source: _RobotModelSource,
        solver_record: _SolverRecord,
        spi: ModuleType,
    ) -> None:
        if type(response) is not spi.IKSolveResponse:
            raise self._error(
                KinematicsSolveErrorCode.PROVIDER_FAILURE,
                "kinematics provider returned a response outside the selected SPI",
                request_id=request.request_id,
                generation=request.generation,
                entity_id=request.robot_entity_id,
            )
        identity = (
            response.request_id,
            response.run_id,
            response.generation,
            response.robot_entity_id,
            response.base_frame_id,
            response.tip_frame_id,
        )
        expected = (
            request.request_id,
            request.run_id,
            request.generation,
            request.robot_entity_id,
            request.base_frame_id,
            request.tip_frame_id,
        )
        solver = solver_record.solver
        try:
            descriptor = solver.descriptor
            model_digest = solver.model_digest
        except BaseException as error:
            raise self._error(
                KinematicsSolveErrorCode.PROVIDER_FAILURE,
                f"kinematics solver identity became unreadable: {type(error).__name__}",
                request_id=request.request_id,
                generation=request.generation,
                entity_id=request.robot_entity_id,
            ) from None
        if (
            identity != expected
            or descriptor != solver_record.descriptor
            or model_digest != solver_record.model_digest
            or response.solver_id != solver_record.descriptor.solver_id
            or response.solver_version != solver_record.descriptor.solver_version
            or response.solver_distribution != solver_record.descriptor.distribution
            or response.algorithm not in solver_record.descriptor.algorithms
            or response.model_digest != solver_record.model_digest
            or response.collision_mode is not request.collision_mode
            or (request.world_revision is not None and response.world_revision != request.world_revision)
            or (
                request.geometry_transform_revision is not None
                and response.geometry_transform_revision != request.geometry_transform_revision
            )
            or source.entity_id != request.robot_entity_id
        ):
            raise self._error(
                KinematicsSolveErrorCode.PROVIDER_FAILURE,
                "kinematics provider response identity differs from the admitted request",
                request_id=request.request_id,
                generation=request.generation,
                entity_id=request.robot_entity_id,
            )
        if response.status is spi.SolveStatus.SUCCESS and (
            len(response.solutions) > request.max_solutions
            or any(
                solution.achieved_pose.reference_frame_id != request.target.reference_frame_id
                or solution.position_residual_m > request.position_tolerance_m
                or solution.orientation_residual_rad > request.orientation_tolerance_rad
                for solution in response.solutions
            )
        ):
            raise self._error(
                KinematicsSolveErrorCode.PROVIDER_FAILURE,
                "kinematics provider published a success outside the admitted solve bounds",
                request_id=request.request_id,
                generation=request.generation,
                entity_id=request.robot_entity_id,
            )

    def _complete(self, key: tuple[int, str], task: asyncio.Future[Any]) -> None:
        record = self._active.pop(key, None)
        if record is None or task.cancelled() or record.cancellation.is_cancelled():
            return
        try:
            response = task.result()
        except BaseException:
            return
        self._completed[key] = _CompletedSolve(record.intent, response)
        self._completed.move_to_end(key)
        while len(self._completed) > _MAX_COMPLETED_SOLVES:
            self._completed.popitem(last=False)

    def _retain_orphan(self, future: asyncio.Future[Any]) -> None:
        self._orphans.add(future)
        future.add_done_callback(self._orphan_done)

    def _orphan_done(self, future: asyncio.Future[Any]) -> None:
        self._orphans.discard(future)
        _consume_future(future)

    def _executor_required(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=_EXECUTOR_WORKERS,
                thread_name_prefix=f"fastsim-kinematics-{self._run_id[:12]}",
            )
        return self._executor

    def _shutdown_executor(self) -> None:
        executor = self._executor
        self._executor = None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def _require_owner(self) -> None:
        if threading.get_ident() != self._owner_thread_id or asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("kinematics service left the FastSim application owner loop")

    def _require_open(self) -> None:
        if self._closed:
            raise self._error(KinematicsSolveErrorCode.CLOSED, "kinematics solve service is closed")

    def _stale(self, request: Any, message: str) -> KinematicsSolveError:
        return self._error(
            KinematicsSolveErrorCode.STALE_GENERATION,
            message,
            request_id=getattr(request, "request_id", None),
            generation=getattr(request, "generation", None),
            entity_id=getattr(request, "robot_entity_id", None),
        )

    def _error(
        self,
        code: KinematicsSolveErrorCode,
        message: str,
        *,
        request_id: str | None = None,
        generation: int | None = None,
        entity_id: str | None = None,
    ) -> KinematicsSolveError:
        return KinematicsSolveError(
            code,
            message,
            request_id=request_id,
            run_id=self._run_id,
            generation=generation,
            entity_id=entity_id,
        )


def _selected_group_joints(
    semantics: FrozenDict[str, object],
    all_joints: tuple[str, ...],
    group: str | None,
    service: ApplicationKinematicsService,
    generation: int,
    entity_id: str,
) -> tuple[str, ...]:
    groups = semantics.get("groups")
    if group is not None:
        if type(group) is not str or not group or not isinstance(groups, FrozenDict):
            raise service._error(
                KinematicsSolveErrorCode.STATE_UNAVAILABLE,
                "requested kinematics joint group is unavailable",
                generation=generation,
                entity_id=entity_id,
            )
        selected = groups.get(group)
        if not isinstance(selected, tuple) or not selected:
            raise service._error(
                KinematicsSolveErrorCode.STATE_UNAVAILABLE,
                f"requested kinematics joint group {group!r} is unavailable",
                generation=generation,
                entity_id=entity_id,
            )
        joints = tuple(value for value in selected if type(value) is str)
        if len(joints) != len(selected) or not set(joints).issubset(all_joints):
            raise service._error(
                KinematicsSolveErrorCode.STATE_UNAVAILABLE,
                f"requested kinematics joint group {group!r} is invalid",
                generation=generation,
                entity_id=entity_id,
            )
        return joints
    if isinstance(groups, FrozenDict):
        candidates = tuple(
            tuple(cast(str, value) for value in selected)
            for selected in groups.values()
            if isinstance(selected, tuple)
            and selected
            and all(type(value) is str for value in selected)
            and set(selected).issubset(all_joints)
        )
        unique = tuple(dict.fromkeys(candidates))
        if len(unique) == 1:
            return unique[0]
    return all_joints


def _read_compiled_urdf(resource: ResourceRecord) -> str:
    if type(resource) is not ResourceRecord or resource.format != _URDF_MEDIA_TYPE:
        raise ValueError("kinematics model source is not a compiled URDF resource")
    path = Path(resource.local_path)
    flags = os.O_RDONLY | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or not 0 < opened.st_size <= _MAX_MODEL_BYTES:
            raise ValueError("compiled URDF must be a bounded regular file")
        digest = hashlib.sha256()
        chunks: list[bytes] = []
        remaining = opened.st_size
        while remaining:
            chunk = os.read(descriptor, min(1 << 20, remaining))
            if not chunk:
                raise ValueError("compiled URDF ended before its locked size")
            chunks.append(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
        if os.read(descriptor, 1):
            raise ValueError("compiled URDF grew while it was read")
        closed = os.fstat(descriptor)
        if (closed.st_dev, closed.st_ino, closed.st_size) != (opened.st_dev, opened.st_ino, opened.st_size):
            raise ValueError("compiled URDF identity changed while it was read")
        if digest.hexdigest() != resource.sha256:
            raise ValueError("compiled URDF digest differs from the ExecutionPlan")
        return b"".join(chunks).decode("utf-8", "strict")
    finally:
        os.close(descriptor)


def _invoke_solver(solver: Any, lock: threading.Lock, request: Any, cancellation: Any) -> Any:
    with lock:
        return solver.solve(request, cancellation)


def _create_solver(
    factory: Any,
    model: Any,
    config: Mapping[str, object],
    gate: _SolverCreationGate,
) -> Any:
    solver = factory.create(model, config)
    return gate.publish(solver)


def _close_solver(solver: Any) -> None:
    solver.close()


def _installed_solver_entry_points() -> tuple[object, ...]:
    return tuple(metadata.entry_points(group=_ENTRY_POINT_GROUP))


def _validate_entry_point_provenance(
    entry: Any,
    descriptor: Any,
    service: ApplicationKinematicsService,
) -> None:
    try:
        entry_value = entry.value
        entry_name = entry.name
        distribution = entry.dist
        distribution_name = distribution.name
        distribution_version = distribution.version
    except BaseException as error:
        raise service._error(
            KinematicsSolveErrorCode.SERVICE_UNAVAILABLE,
            f"kinematics entry point provenance is unavailable: {type(error).__name__}",
        ) from None
    expected_distribution = descriptor.distribution
    expected_version = descriptor.distribution_version
    expected_name = descriptor.entry_point_name
    expected_value = descriptor.entry_point_value
    if (
        type(expected_distribution) is not str
        or type(expected_version) is not str
        or type(expected_name) is not str
        or type(expected_value) is not str
        or _normalize_distribution(distribution_name) != _normalize_distribution(expected_distribution)
        or distribution_version != expected_version
        or entry_name != expected_name
        or entry_value != expected_value
    ):
        raise service._error(
            KinematicsSolveErrorCode.SERVICE_UNAVAILABLE,
            "kinematics entry point provenance differs from its factory descriptor",
        )


def _normalize_distribution(value: object) -> str:
    if type(value) is not str:
        return ""
    return re.sub(r"[-_.]+", "-", value).lower()


def _freeze_config(value: Mapping[str, object]) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise TypeError("kinematics solver_config must be a mapping or None")
    if len(value) > 256:
        raise ValueError("kinematics solver_config contains too many fields")
    return MappingProxyType({_config_key(key): _freeze_config_value(item, 0) for key, item in value.items()})


def _config_key(value: object) -> str:
    if type(value) is not str or not value or len(value) > 256:
        raise TypeError("kinematics solver_config keys must be bounded non-empty exact strings")
    return value


def _freeze_config_value(value: object, depth: int) -> object:
    if depth > 16:
        raise ValueError("kinematics solver_config nesting is too deep")
    if value is None or type(value) in {bool, int, str}:
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("kinematics solver_config contains non-finite numeric data")
        return value
    if isinstance(value, Mapping):
        return MappingProxyType(
            {_config_key(key): _freeze_config_value(item, depth + 1) for key, item in value.items()}
        )
    if isinstance(value, (tuple, list)):
        return tuple(_freeze_config_value(item, depth + 1) for item in value)
    raise TypeError("kinematics solver_config contains a non-portable value")


def _remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    if type(deadline) not in {int, float} or not math.isfinite(float(deadline)):
        raise TypeError("kinematics cleanup deadline must be finite numeric or None")
    return max(0.0, float(deadline) - time.monotonic())


def _consume_future(future: asyncio.Future[Any]) -> None:
    if future.cancelled():
        return
    with suppress(BaseException):
        future.exception()


__all__ = ("ApplicationKinematicsService", "KinematicsSolveValues")
