"""Asynchronous, backend-neutral facade for directly developed simulation apps."""

from __future__ import annotations

import asyncio
import concurrent.futures
import math
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, cast

from fastsim.api.authority import ApplicationAuthority, normalize_application_authority
from fastsim.api.frames import FrameQuery, FrameQueryError
from fastsim.api.geometry import GeometryQuery, GeometryRepresentation, SceneGeometryError
from fastsim.api.kinematics import DEFAULT_KINEMATICS_SOLVER_ID, KinematicsSolveError
from fastsim.api.output import RunOutputPolicy
from fastsim.api.recording import ScopedControlAuditSubscription
from fastsim.api.scene import SceneQuery, SceneQueryError
from fastsim.api.scene_command import (
    SceneCommandError,
    SceneCommandErrorCode,
    SceneCommandResult,
)
from fastsim.api.services import (
    ControlCommandSpaceDescriptor,
    ControlTargetDescriptor,
    PublishedPluginEvent,
    RunInfoSnapshot,
)
from fastsim.api.simulation import (
    CameraRgbFrame,
    DeformableSnapshot,
    ParticleFluidSnapshot,
    SimulationPerformanceSnapshot,
    SimulationQueryError,
    SimulationQueryErrorCode,
)
from fastsim.api.snapshots import ApplicationSnapshot
from fastsim.api.visualization import (
    VisualizationClearResult,
    VisualizationError,
    VisualizationErrorCode,
    VisualizationEventRecord,
    VisualizationMeshResource,
    VisualizationMetricRecord,
    VisualizationPrimitive,
    VisualizationPublishResult,
    VisualizationSeverity,
    VisualizationSnapshot,
)
from fastsim.application.camera_stream import (
    _CameraRgbRegistration,
    _CameraRgbStreamEnd,
)
from fastsim.application.composition import CompositionRoot, RuntimeBundleFactory
from fastsim.application.event_loop import ApplicationEventLoop
from fastsim.application.kinematics import KinematicsSolveValues
from fastsim.application.performance import _performance_lease_seconds, _performance_observer_id
from fastsim.application.services import ApplicationServiceGrant
from fastsim.config import load_project
from fastsim.control import (
    ActuatorResource,
    ChunkExecutionPolicy,
    ChunkProgress,
    ChunkResult,
    ChunkStatus,
    CommandSpaceId,
    ControlAuditOverloadPolicy,
    ControlChunk,
    ControlContext,
    ControlFrame,
    ControllerId,
    ControlProvenance,
    ControlTrack,
    InterpolationMode,
    PreemptionPolicy,
)
from fastsim.plan import ExecutionPlan, FrozenDict, ScenarioPlan
from fastsim.plugins.errors import PluginServiceRevokedError
from fastsim.plugins.events import PluginHostSnapshot
from fastsim.runtime import (
    FluidEmitterRequest,
    FluidEmitterStatus,
    FluidReservoirSpec,
    FluidReservoirStatus,
    ObservationSnapshot,
    WorldStateSnapshot,
)
from fastsim.runtime._validation import normalize_timeout
from fastsim.runtime.articulation_diagnostics import SimulationArticulationDiagnosticsRequest
from fastsim.runtime.contact_diagnostics import SimulationContactDiagnosticsRequest

from ._path_compilation import reject_locked_launch_profile_override

if TYPE_CHECKING:
    from fastsim_kinematics_solver_spi import IKRequest, IKSolveResponse, KinematicsSolverDescriptor

_MAX_PATH_FRAMES = 4096
_MAX_TRACKS = 64
_MAX_TOTAL_FRAMES = 16384
_HEARTBEAT_PERIOD_SECONDS = 0.25
_CLEANUP_TIMEOUT_SECONDS = 5.0
_MAX_RETAINED_OPERATIONS = 1024
_KINEMATICS_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,255}$")
_KINEMATICS_COLLISION_MODES = frozenset({"none", "self", "world", "self_and_world"})


class _OpenCancellationState:
    """Coordinate caller cancellation with root publication on the owner loop."""

    __slots__ = ("_cancel_requested", "_lock", "_root")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancel_requested = False
        self._root: CompositionRoot | None = None

    def publish(self, root: CompositionRoot) -> bool:
        with self._lock:
            self._root = root
            return self._cancel_requested

    def request_cancel(self) -> CompositionRoot | None:
        with self._lock:
            self._cancel_requested = True
            return self._root


@dataclass(frozen=True, slots=True)
class ApplicationStateSnapshot:
    """One coherent committed world/observation envelope."""

    world: WorldStateSnapshot
    observation: ObservationSnapshot

    def __post_init__(self) -> None:
        if type(self.world) is not WorldStateSnapshot or type(self.observation) is not ObservationSnapshot:
            raise TypeError("application state requires exact portable snapshots")
        world_envelope = (
            self.world.run_id,
            self.world.generation,
            self.world.sim_tick,
            self.world.sim_time_s,
        )
        observation_envelope = (
            self.observation.run_id,
            self.observation.generation,
            self.observation.sim_tick,
            self.observation.sim_time_s,
        )
        if world_envelope != observation_envelope:
            raise ValueError("application world and observation snapshots must share one committed envelope")

    @property
    def run_id(self) -> str:
        return self.world.run_id

    @property
    def generation(self) -> int:
        return self.world.generation

    @property
    def sim_tick(self) -> int:
        return self.world.sim_tick

    @property
    def sim_time_s(self) -> float:
        return self.world.sim_time_s


@dataclass(frozen=True, slots=True)
class ApplicationControlStatus:
    """Portable progress for one application-owned control operation."""

    operation_id: str
    chunk_id: str
    status: ChunkStatus
    done: bool
    progress: ChunkProgress

    def __post_init__(self) -> None:
        if type(self.operation_id) is not str or not self.operation_id:
            raise TypeError("application operation_id must be an exact non-empty string")
        if type(self.chunk_id) is not str or not self.chunk_id:
            raise TypeError("application chunk_id must be an exact non-empty string")
        if type(self.status) is not ChunkStatus or type(self.done) is not bool:
            raise TypeError("application control status is invalid")
        if type(self.progress) is not ChunkProgress:
            raise TypeError("application control progress must be exact")


class ApplicationControlError(RuntimeError):
    """Stable direct-application input or capability error."""

    __slots__ = ("choices", "code", "message")

    def __init__(self, code: str, message: str, *, choices: Sequence[str] = ()) -> None:
        if type(code) is not str or not code or type(message) is not str or not message:
            raise TypeError("application control errors require non-empty code and message")
        canonical = tuple(sorted(set(choices), key=str.encode))
        if len(canonical) > 64 or any(type(choice) is not str for choice in canonical):
            raise TypeError("application control error choices are invalid")
        self.code = code
        self.message = message[:4096]
        self.choices = canonical
        super().__init__(self.message)
        self.__cause__ = None
        self.__context__ = None


@dataclass(frozen=True, slots=True)
class _PublicQueryFailure:
    kind: str
    code: str
    message: str
    run_id: str | None
    generation: int | None
    entity_id: str | None = None


@dataclass(frozen=True, slots=True)
class _PublicQueryOutcome:
    value: object | None = None
    failure: _PublicQueryFailure | None = None


@dataclass(frozen=True, slots=True)
class _PublicControlFailure:
    code: str
    message: str
    choices: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _PublicControlOutcome:
    value: object | None = None
    failure: _PublicControlFailure | None = None
    timed_out: bool = False


@dataclass(frozen=True, slots=True)
class _PublicSceneCommandFailure:
    code: SceneCommandErrorCode
    message: str
    command_id: str | None
    entity_id: str | None
    generation: int | None


@dataclass(frozen=True, slots=True)
class _PublicSceneCommandOutcome:
    value: SceneCommandResult | None = None
    failure: _PublicSceneCommandFailure | None = None


@dataclass(frozen=True, slots=True)
class _PublicVisualizationFailure:
    code: VisualizationErrorCode
    message: str
    run_id: str | None
    generation: int | None


@dataclass(frozen=True, slots=True)
class _PublicVisualizationOutcome:
    value: object | None = None
    failure: _PublicVisualizationFailure | None = None


@dataclass(frozen=True, slots=True)
class _PublicKinematicsFailure:
    code: str
    message: str
    request_id: str | None
    run_id: str | None
    generation: int | None
    entity_id: str | None


@dataclass(frozen=True, slots=True)
class _PublicKinematicsOutcome:
    value: object | None = None
    failure: _PublicKinematicsFailure | None = None


@dataclass(slots=True)
class _OwnedOperation:
    operation_id: str
    chunk: ControlChunk
    session: object
    submission: object
    watcher: asyncio.Task[None]
    terminal: asyncio.Future[ChunkResult]


class _ApplicationControlManager:
    """Application-loop-confined control transaction owner."""

    def __init__(
        self,
        grant: ApplicationServiceGrant,
        *,
        run_id: str,
        aliases: Mapping[str, str],
    ) -> None:
        self._grant = grant
        self._run_id = run_id
        self._aliases = MappingProxyType(dict(aliases))
        self._session = None
        self._session_lock = asyncio.Lock()
        self._heartbeat: asyncio.Task[None] | None = None
        self._heartbeat_failure: ApplicationControlError | None = None
        self._operations: dict[str, _OwnedOperation] = {}
        self._counter = 0
        self._closed = False

    @property
    def descriptors(self) -> tuple[ControlTargetDescriptor, ...]:
        return self._grant.descriptors

    async def context(self, timeout: float | None = None) -> ControlContext:
        session = await self._ensure_session(timeout)
        return await session.observe(timeout)

    def subscribe_applied_frames(
        self,
        *,
        capacity: int,
        max_item_bytes: int,
        overload: ControlAuditOverloadPolicy | str,
    ) -> ScopedControlAuditSubscription:
        """Open the application's filtered view of authoritative applied frames."""

        if self._closed:
            raise ApplicationControlError("CLOSED", "application control is closed") from None
        grant = self._grant.applied_frames
        if grant is None:
            raise ApplicationControlError(
                "APPLIED_FRAME_STREAM_UNAVAILABLE",
                "applied control frame streaming is unavailable",
            ) from None
        return grant.subscribe(capacity, max_item_bytes, overload)

    async def submit_joints(
        self,
        *,
        actor: str,
        group: str,
        path: Sequence[Sequence[float]],
        dt: float,
        preempt: bool,
        timeout: float | None,
    ) -> str:
        descriptor = self._select_target(actor, group)
        space = _joint_position_space(descriptor)
        rows = _joint_path(path, len(space.axes))
        interval = _positive_seconds(dt, "dt")
        units = tuple(_single_axis_unit(axis.units, axis.name) for axis in space.axes)
        frames = tuple(
            ControlFrame(
                time_from_start_s=index * interval,
                axes=tuple(axis.name for axis in space.axes),
                values=row,
                units=units,
            )
            for index, row in enumerate(rows)
        )
        controller = _joint_controller(space)
        track = ControlTrack(
            track_id="application-track-placeholder",
            resource=ActuatorResource(descriptor.entity_id, descriptor.resource_group),
            controller=ControllerId(controller),
            command_space=CommandSpaceId(space.command_space_id),
            frames=frames,
            interpolation=InterpolationMode.LINEAR,
        )
        return await self.submit_tracks((track,), preempt=preempt, timeout=timeout)

    async def submit_tracks(
        self,
        tracks: Sequence[ControlTrack],
        *,
        preempt: bool,
        timeout: float | None,
    ) -> str:
        if self._closed:
            raise ApplicationControlError("CLOSED", "application control is closed") from None
        if type(preempt) is not bool:
            raise ApplicationControlError("INVALID_PREEMPT", "preempt must be boolean") from None
        self._make_operation_room()
        values = _tracks(tracks)
        allowed = {ActuatorResource(descriptor.entity_id, descriptor.resource_group) for descriptor in self.descriptors}
        unexpected = tuple(str(track.resource) for track in values if track.resource not in allowed)
        if unexpected:
            raise ApplicationControlError(
                "TARGET_OUT_OF_SCOPE",
                "one or more tracks address resources outside this Run",
                choices=unexpected,
            ) from None
        for track in values:
            _validate_track_required_semantics(track, self.descriptors)
        session = await self._ensure_session(timeout)
        context = await session.observe(timeout)
        self._counter += 1
        ordinal = self._counter
        canonical_tracks = tuple(
            replace(track, track_id=f"application-track-{ordinal:08d}-{index:02d}")
            for index, track in enumerate(values)
        )
        chunk_id = f"application-chunk-{ordinal:08d}"
        operation_id = f"application-operation-{ordinal:08d}"
        chunk = ControlChunk(
            run_id=context.run_id,
            chunk_id=chunk_id,
            session_id=session.session_id,
            generation=context.generation,
            dependency=context.dependency,
            observation=context.observation_ref,
            tracks=canonical_tracks,
            execution=ChunkExecutionPolicy(
                preemption=PreemptionPolicy.ALLOW if preempt else PreemptionPolicy.DENY,
            ),
            provenance=ControlProvenance(
                producer="fastsim.application",
                producer_version="1",
                trace_id=f"application-trace-{ordinal:08d}",
                details={"schema_version": "fastsim-application-control/1"},
            ),
        )
        submission = await session.submit(chunk)
        terminal: asyncio.Future[ChunkResult] = asyncio.get_running_loop().create_future()
        watcher = asyncio.create_task(
            self._watch_submission(submission, terminal),
            name=f"fastsim-application-operation:{operation_id}",
        )
        operation = _OwnedOperation(operation_id, chunk, session, submission, watcher, terminal)
        self._operations[operation_id] = operation
        return operation_id

    def release(self, operation_id: str) -> bool:
        operation = self._operation(operation_id)
        if not operation.submission.execution.done:
            raise ApplicationControlError(
                "OPERATION_RUNNING",
                "a running operation cannot be released",
            ) from None
        self._operations.pop(operation_id, None)
        return True

    def status(self, operation_id: str) -> ApplicationControlStatus:
        operation = self._operation(operation_id)
        ticket = operation.submission.execution
        progress = ticket.progress
        return ApplicationControlStatus(
            operation_id=operation.operation_id,
            chunk_id=operation.chunk.chunk_id,
            status=progress.status,
            done=ticket.done,
            progress=progress,
        )

    async def result(self, operation_id: str, timeout: float | None = None) -> ChunkResult:
        operation = self._operation(operation_id)
        normalized = _optional_timeout(timeout)
        if normalized is None:
            return await asyncio.shield(operation.terminal)
        return await asyncio.wait_for(asyncio.shield(operation.terminal), normalized)

    async def cancel(self, operation_id: str, timeout: float | None = None) -> bool:
        operation = self._operation(operation_id)
        if operation.submission.execution.done:
            return False
        normalized = _optional_timeout(timeout)
        deadline = None if normalized is None else time.monotonic() + normalized
        cancelled = False
        with suppress(Exception):
            ticket = await operation.session.cancel(operation.chunk.chunk_id, _remaining(deadline))
            cancelled = await ticket.async_result(_remaining(deadline))
        if not cancelled and not operation.submission.execution.done:
            with suppress(Exception):
                await operation.submission.wait_admitted_async(_remaining(deadline))
            if not operation.submission.execution.done:
                with suppress(Exception):
                    ticket = await operation.session.cancel(operation.chunk.chunk_id, _remaining(deadline))
                    cancelled = await ticket.async_result(_remaining(deadline)) or cancelled
        if not operation.submission.execution.done:
            with suppress(Exception):
                await self.result(operation_id, _remaining(deadline))
        return cancelled

    async def close(self, timeout: float | None = None) -> None:
        if self._closed:
            return
        self._closed = True
        normalized = _optional_timeout(timeout)
        budget = _CLEANUP_TIMEOUT_SECONDS if normalized is None else normalized
        deadline = time.monotonic() + budget
        heartbeat, self._heartbeat = self._heartbeat, None
        if heartbeat is not None:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await heartbeat
        for operation_id in tuple(self._operations):
            with suppress(Exception):
                await self.cancel(operation_id, _remaining(deadline))
        for operation in self._operations.values():
            if not operation.watcher.done():
                operation.watcher.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await operation.watcher
        session, self._session = self._session, None
        if session is not None:
            with suppress(Exception):
                await session.close(_remaining(deadline))

    def _require_active(self) -> None:
        if self._closed:
            raise ApplicationControlError("CLOSED", "application control is closed") from None
        if self._heartbeat_failure is not None:
            failure = self._heartbeat_failure
            raise ApplicationControlError(failure.code, failure.message) from None

    async def _ensure_session(self, timeout: float | None) -> Any:
        self._require_active()
        if self._grant.control is None:
            raise ApplicationControlError("NO_CONTROL_TARGETS", "this Run has no actuator resources") from None
        async with self._session_lock:
            self._require_active()
            if self._session is not None and self._session.closed:
                self._heartbeat_failure = ApplicationControlError("HEARTBEAT_FAILED", "owned control session is closed")
                self._require_active()
            if self._session is None:
                opened = await self._grant.control.open_session(timeout)
                try:
                    self._require_active()
                except ApplicationControlError:
                    with suppress(Exception):
                        await opened.close(_CLEANUP_TIMEOUT_SECONDS)
                    raise
                self._session = opened
                self._heartbeat = asyncio.create_task(
                    self._heartbeat_loop(),
                    name=f"fastsim-application-heartbeat:{self._run_id}",
                )
            return self._session

    async def _heartbeat_loop(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(_HEARTBEAT_PERIOD_SECONDS)
                session = self._session
                if session is not None:
                    if session.closed:
                        raise ApplicationControlError("HEARTBEAT_FAILED", "owned control session is closed")
                    # Authority liveness/termination owns maintenance waits;
                    # close() independently cancels them before bounded cleanup.
                    ticket = await session.heartbeat()
                    await ticket.async_result()
        except asyncio.CancelledError:
            raise
        except PluginServiceRevokedError:
            self._heartbeat_failure = ApplicationControlError("SERVICE_REVOKED", "control service was revoked")
        except Exception as error:
            self._heartbeat_failure = ApplicationControlError(
                "HEARTBEAT_FAILED",
                f"control session heartbeat failed: {type(error).__name__}",
            )

    async def _watch_submission(self, submission: Any, terminal: asyncio.Future[ChunkResult]) -> None:
        try:
            with suppress(Exception):
                await submission.wait_admitted_async()
            # Admission rejection still completes the long-lived execution
            # ticket with its portable terminal result.
            result = await submission.wait_result_async()
            if not terminal.done():
                terminal.set_result(result)
        except asyncio.CancelledError:
            if not terminal.done():
                terminal.cancel()
            raise
        except BaseException as error:
            if not terminal.done():
                terminal.set_exception(error)

    def _select_target(self, actor: str, group: str) -> ControlTargetDescriptor:
        if type(actor) is not str or not actor or type(group) is not str or not group:
            raise ApplicationControlError("INVALID_TARGET", "actor and group must be non-empty strings") from None
        entity_id = self._aliases.get(actor, actor)
        matches = tuple(
            descriptor
            for descriptor in self.descriptors
            if descriptor.entity_id == entity_id and descriptor.resource_group == group
        )
        if len(matches) == 1:
            return matches[0]
        choices = tuple(f"{item.entity_id}:{item.resource_group}" for item in self.descriptors)
        raise ApplicationControlError(
            "TARGET_NOT_FOUND",
            f"no unique control target matches actor={actor!r}, group={group!r}",
            choices=choices,
        ) from None

    def _operation(self, operation_id: str) -> _OwnedOperation:
        if type(operation_id) is not str or not operation_id:
            raise ApplicationControlError("INVALID_OPERATION_ID", "operation_id must be non-empty") from None
        try:
            return self._operations[operation_id]
        except KeyError:
            raise ApplicationControlError("OPERATION_NOT_FOUND", "control operation does not exist") from None

    def _make_operation_room(self) -> None:
        if len(self._operations) < _MAX_RETAINED_OPERATIONS:
            return
        for operation_id, operation in tuple(self._operations.items()):
            if operation.submission.execution.done:
                self._operations.pop(operation_id, None)
                if len(self._operations) < _MAX_RETAINED_OPERATIONS:
                    return
        raise ApplicationControlError(
            "OPERATION_CAPACITY",
            "too many live application control operations",
        ) from None


class ApplicationControlOperation:
    """Stable non-blocking handle; cancellation linearizes through ControlService."""

    __slots__ = ("_application", "operation_id")

    def __init__(self, application: FastSimApplication, operation_id: str) -> None:
        self._application = application
        self.operation_id = operation_id

    async def status(self) -> ApplicationControlStatus:
        return await self._application._control_status(self.operation_id)

    async def result(self, timeout: float | None = None) -> ChunkResult:
        effective_timeout = self._application._effective_timeout(timeout)
        try:
            if effective_timeout is None:
                return await self._application._control_result(self.operation_id, None)
            async with asyncio.timeout(effective_timeout):
                return await self._application._control_result(self.operation_id, None)
        except TimeoutError:
            # A timed-out wait must not leave an unseen Chunk driving the
            # simulator after the application caller has moved on.
            with suppress(Exception):
                await asyncio.shield(self.cancel(_CLEANUP_TIMEOUT_SECONDS))
            raise
        except asyncio.CancelledError:
            # ApplicationEventLoop waits are deliberately detached. Explicitly
            # issue and drain authority cancellation before propagating caller
            # cancellation so no hidden Chunk keeps driving the simulator.
            with suppress(Exception):
                await asyncio.shield(self.cancel(_CLEANUP_TIMEOUT_SECONDS))
            raise

    async def cancel(self, timeout: float | None = None) -> bool:
        return await self._application._control_cancel(self.operation_id, timeout)

    async def release(self) -> bool:
        return await self._application._control_release(self.operation_id)


class ApplicationControlClient:
    """Physical direct-control surface for joint paths and generic tracks."""

    __slots__ = ("_application",)

    def __init__(self, application: FastSimApplication) -> None:
        self._application = application

    async def targets(self) -> tuple[ControlTargetDescriptor, ...]:
        manager = await self._application._manager()
        return manager.descriptors

    async def state(self, timeout: float | None = None) -> ControlContext:
        manager = await self._application._manager()
        effective_timeout = self._application._effective_timeout(timeout)
        return cast(ControlContext, await self._application._invoke_control(manager.context(effective_timeout)))

    async def subscribe_applied_frames(
        self,
        *,
        capacity: int = 64,
        max_item_bytes: int = 1_048_576,
        overload: ControlAuditOverloadPolicy | str = ControlAuditOverloadPolicy.DROP_OLDEST,
    ) -> ScopedControlAuditSubscription:
        """Subscribe to bounded, history-free ``APPLIED_FRAME`` audit envelopes.

        Every non-gap item is a :class:`ControlAuditEnvelope` whose kind is
        ``APPLIED_FRAME`` and whose payload is an :class:`AppliedControlFrame`.
        The payload is directly serializable with ``applied_frame_to_dict`` or
        ``encode_applied_frame``. Closing this revocable subscription removes
        its audit demand immediately.
        """

        manager = await self._application._manager()

        async def subscribe() -> ScopedControlAuditSubscription:
            return manager.subscribe_applied_frames(
                capacity=capacity,
                max_item_bytes=max_item_bytes,
                overload=overload,
            )

        return cast(ScopedControlAuditSubscription, await self._application._invoke_control(subscribe()))

    async def submit_joints(
        self,
        *,
        actor: str,
        group: str,
        path: Sequence[Sequence[float]],
        dt: float,
        preempt: bool = False,
        timeout: float | None = None,
    ) -> ApplicationControlOperation:
        manager = await self._application._manager()
        effective_timeout = self._application._effective_timeout(timeout)
        operation_id = await self._application._submit_control(
            manager.submit_joints(
                actor=actor,
                group=group,
                path=path,
                dt=dt,
                preempt=preempt,
                timeout=effective_timeout,
            )
        )
        return ApplicationControlOperation(self._application, operation_id)

    async def joints(self, **kwargs: Any) -> ChunkResult:
        operation = await self.submit_joints(**kwargs)
        try:
            return await operation.result(kwargs.get("timeout"))
        finally:
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(operation.release())

    async def submit_tracks(
        self,
        tracks: Sequence[ControlTrack],
        *,
        preempt: bool = False,
        timeout: float | None = None,
    ) -> ApplicationControlOperation:
        manager = await self._application._manager()
        effective_timeout = self._application._effective_timeout(timeout)
        operation_id = await self._application._submit_control(
            manager.submit_tracks(tracks, preempt=preempt, timeout=effective_timeout)
        )
        return ApplicationControlOperation(self._application, operation_id)

    async def tracks(
        self,
        tracks: Sequence[ControlTrack],
        *,
        preempt: bool = False,
        timeout: float | None = None,
    ) -> ChunkResult:
        operation = await self.submit_tracks(tracks, preempt=preempt, timeout=timeout)
        try:
            return await operation.result(timeout)
        finally:
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(operation.release())


class _ApplicationReadClient:
    __slots__ = ("_application", "_service")

    def __init__(self, application: FastSimApplication, service: str) -> None:
        self._application = application
        self._service = service

    async def _call(self, method: str, *args: object, **kwargs: object) -> Any:
        await self._application._ensure_prepared()

        async def invoke() -> Any:
            grant = await self._application._root_required().application_services_async()
            service = getattr(grant, self._service)
            result = getattr(service, method)(*args, **kwargs)
            return await result if asyncio.iscoroutine(result) else result

        return await self._application._invoke_query(invoke())


class ApplicationSceneClient(_ApplicationReadClient):
    def __init__(self, application: FastSimApplication) -> None:
        super().__init__(application, "scene")

    async def catalog(self, query: SceneQuery | None = None):
        return await self._call("catalog", query)

    async def state(self, query: SceneQuery | None = None):
        return await self._call("state", query)

    async def set_pose(
        self,
        entity_id: str,
        *,
        xyz_m: Sequence[float],
        quat_xyzw: Sequence[float] = (0.0, 0.0, 0.0, 1.0),
        generation: int | None = None,
        command_id: str | None = None,
        deadline_s: float | None = None,
    ) -> SceneCommandResult:
        """Set a rigid or articulated entity asset-root pose in world coordinates.

        On USD backends the target is the spawned entity Prim, never an inferred
        articulation root link. Query root-link state explicitly when it is
        required.
        """

        return await self._command(
            "set_pose",
            entity_id,
            xyz_m=xyz_m,
            quat_xyzw=quat_xyzw,
            generation=generation,
            command_id=command_id,
            deadline_s=deadline_s,
        )

    async def begin_drag(
        self,
        entity_id: str,
        *,
        grab_point_world_m: Sequence[float],
        generation: int | None = None,
        command_id: str | None = None,
        drag_id: str | None = None,
        deadline_s: float | None = None,
    ) -> SceneCommandResult:
        """Begin one explicit backend-neutral kinematic drag transaction."""

        return await self._command(
            "begin_drag",
            entity_id,
            grab_point_world_m=grab_point_world_m,
            generation=generation,
            command_id=command_id,
            drag_id=drag_id,
            deadline_s=deadline_s,
        )

    async def attach(
        self,
        child_entity_id: str,
        *,
        parent_entity_id: str,
        parent_link_name: str | None = None,
        child_link_name: str | None = None,
        parent_T_child_xyz_m: Sequence[float] | None = None,
        parent_T_child_quat_xyzw: Sequence[float] = (0.0, 0.0, 0.0, 1.0),
        generation: int | None = None,
        command_id: str | None = None,
        attachment_id: str | None = None,
        deadline_s: float | None = None,
    ) -> SceneCommandResult:
        """Fix a rigid body or articulation link to another physical endpoint."""

        return await self._command(
            "attach",
            child_entity_id,
            parent_entity_id=parent_entity_id,
            parent_link_name=parent_link_name,
            child_link_name=child_link_name,
            parent_T_child_xyz_m=parent_T_child_xyz_m,
            parent_T_child_quat_xyzw=parent_T_child_quat_xyzw,
            generation=generation,
            command_id=command_id,
            attachment_id=attachment_id,
            deadline_s=deadline_s,
        )

    async def detach(
        self,
        child_entity_id: str,
        attachment_id: str,
        *,
        generation: int | None = None,
        command_id: str | None = None,
        deadline_s: float | None = None,
    ) -> SceneCommandResult:
        """Remove one active attachment and leave the child at its committed pose."""

        return await self._command(
            "detach",
            child_entity_id,
            attachment_id,
            generation=generation,
            command_id=command_id,
            deadline_s=deadline_s,
        )

    async def update_drag(
        self,
        entity_id: str,
        drag_id: str,
        *,
        xyz_m: Sequence[float],
        quat_xyzw: Sequence[float] = (0.0, 0.0, 0.0, 1.0),
        generation: int | None = None,
        command_id: str | None = None,
        deadline_s: float | None = None,
    ) -> SceneCommandResult:
        return await self._command(
            "update_drag",
            entity_id,
            drag_id,
            xyz_m=xyz_m,
            quat_xyzw=quat_xyzw,
            generation=generation,
            command_id=command_id,
            deadline_s=deadline_s,
        )

    async def end_drag(
        self,
        entity_id: str,
        drag_id: str,
        *,
        generation: int | None = None,
        command_id: str | None = None,
        deadline_s: float | None = None,
    ) -> SceneCommandResult:
        return await self._command(
            "end_drag",
            entity_id,
            drag_id,
            generation=generation,
            command_id=command_id,
            deadline_s=deadline_s,
        )

    async def cancel_drag(
        self,
        entity_id: str,
        drag_id: str,
        *,
        generation: int | None = None,
        command_id: str | None = None,
        deadline_s: float | None = None,
    ) -> SceneCommandResult:
        return await self._command(
            "cancel_drag",
            entity_id,
            drag_id,
            generation=generation,
            command_id=command_id,
            deadline_s=deadline_s,
        )

    async def _command(self, method: str, *args: object, **kwargs: object) -> SceneCommandResult:
        await self._application._ensure_prepared()
        supplied_deadline = kwargs.get("deadline_s")
        if supplied_deadline is None:
            kwargs["deadline_s"] = self._application._effective_timeout(None)

        async def invoke() -> SceneCommandResult:
            service = await self._application._root_required().scene_command_async()
            return getattr(service, method)(*args, **kwargs)

        return cast(SceneCommandResult, await self._application._invoke_scene_command(invoke()))


class ApplicationVisualizationClient:
    """Asynchronous application facade for native and portable debug overlays."""

    __slots__ = ("_application",)

    def __init__(self, application: FastSimApplication) -> None:
        self._application = application

    async def publish(
        self,
        primitives: Sequence[VisualizationPrimitive],
        *,
        mesh_resources: Sequence[VisualizationMeshResource] = (),
        event_id: str | None = None,
        generation: int | None = None,
        timeout: float | None = None,
    ) -> VisualizationPublishResult:
        await self._application._ensure_prepared()
        effective_timeout = self._application._effective_timeout(timeout)

        async def invoke() -> VisualizationPublishResult:
            service = await self._application._root_required().visualization_async()
            return service.publish(
                tuple(primitives),
                mesh_resources=tuple(mesh_resources),
                event_id=event_id,
                expected_generation=generation,
                deadline_s=effective_timeout,
            )

        return cast(VisualizationPublishResult, await self._application._invoke_visualization(invoke()))

    async def clear(
        self,
        *,
        layer: str | None = None,
        group: str | None = None,
        primitive_id: str | None = None,
        generation: int | None = None,
        timeout: float | None = None,
    ) -> VisualizationClearResult:
        await self._application._ensure_prepared()
        effective_timeout = self._application._effective_timeout(timeout)

        async def invoke() -> VisualizationClearResult:
            service = await self._application._root_required().visualization_async()
            return service.clear(
                layer=layer,
                group=group,
                primitive_id=primitive_id,
                expected_generation=generation,
                deadline_s=effective_timeout,
            )

        return cast(VisualizationClearResult, await self._application._invoke_visualization(invoke()))

    async def metric(
        self,
        series_id: str,
        value: float | Mapping[str, float],
        *,
        unit: str = "1",
        units: Mapping[str, str] | None = None,
        metadata: Mapping[str, object] | None = None,
    ) -> VisualizationMetricRecord:
        await self._application._ensure_prepared()

        async def invoke() -> VisualizationMetricRecord:
            service = await self._application._root_required().visualization_async()
            return service.metric(series_id, value, unit=unit, units=units, metadata=metadata)

        return cast(VisualizationMetricRecord, await self._application._invoke_visualization(invoke()))

    async def event(
        self,
        event_id: str,
        message: str,
        *,
        category: str = "application",
        severity: VisualizationSeverity | str = VisualizationSeverity.INFO,
        metadata: Mapping[str, object] | None = None,
    ) -> VisualizationEventRecord:
        await self._application._ensure_prepared()

        async def invoke() -> VisualizationEventRecord:
            service = await self._application._root_required().visualization_async()
            return service.event(
                event_id,
                message,
                category=category,
                severity=severity,
                metadata=metadata,
            )

        return cast(VisualizationEventRecord, await self._application._invoke_visualization(invoke()))

    async def snapshot(self) -> VisualizationSnapshot:
        await self._application._ensure_prepared()

        async def invoke() -> VisualizationSnapshot:
            service = await self._application._root_required().visualization_async()
            return service.snapshot()

        return cast(VisualizationSnapshot, await self._application._invoke_visualization(invoke()))


class ApplicationFrameClient(_ApplicationReadClient):
    def __init__(self, application: FastSimApplication) -> None:
        super().__init__(application, "frames")

    async def catalog(self, query: FrameQuery | None = None):
        return await self._call("catalog", query)

    async def lookup(
        self,
        target_frame: str,
        source_frame: str,
        *,
        generation: int | None = None,
    ):
        return await self._call("lookup", target_frame, source_frame, generation=generation)

    async def transform(
        self,
        source_frame: str,
        target_frame: str,
        *,
        generation: int | None = None,
    ):
        """Return ``target_frame_T_source_frame`` for explicit source/target order."""

        return await self.lookup(target_frame, source_frame, generation=generation)


class ApplicationGeometryResource:
    """Async owner-loop proxy for one provider-owned geometry resource lease."""

    __slots__ = ("_application", "_closed", "_resource")

    def __init__(self, application: FastSimApplication, resource: object) -> None:
        self._application = application
        self._resource = resource
        self._closed = False

    async def descriptor(self):
        async def read():
            if self._closed:
                raise RuntimeError("application geometry resource is closed")
            return self._resource.descriptor

        return await self._application._invoke_query(read())

    async def read(self, offset: int = 0, length: int | None = None) -> bytes:
        async def read_bytes() -> bytes:
            if self._closed:
                raise RuntimeError("application geometry resource is closed")
            return self._resource.read(offset, length)

        return cast(bytes, await self._application._invoke_query(read_bytes()))

    async def close(self) -> None:
        if self._closed:
            return

        async def close_owned() -> None:
            self._resource.close()

        try:
            await self._application._invoke_query(close_owned())
        finally:
            self._closed = True

    async def __aenter__(self) -> ApplicationGeometryResource:
        if self._closed:
            raise RuntimeError("application geometry resource is closed")
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()


class ApplicationGeometryClient(_ApplicationReadClient):
    def __init__(self, application: FastSimApplication) -> None:
        super().__init__(application, "geometry")

    async def capabilities(self):
        await self._application._ensure_prepared()

        async def read():
            grant = await self._application._root_required().application_services_async()
            return grant.geometry.capabilities

        return await self._application._invoke_query(read())

    async def catalog(self, query: GeometryQuery | None = None):
        return await self._call("catalog", query)

    async def transforms(self, query: GeometryQuery | None = None):
        return await self._call("transforms", query)

    async def resolve(
        self,
        geometry_id: str,
        representation: GeometryRepresentation | str | None = None,
    ):
        resource = await self._call("resolve", geometry_id, representation)
        return ApplicationGeometryResource(self._application, resource)


@dataclass(frozen=True, slots=True)
class ApplicationScenarioView:
    """Immutable Scenario data exactly as frozen into the Run."""

    source: FrozenDict[str, object]
    scene: FrozenDict[str, object]
    behavior: FrozenDict[str, object] | None
    evaluation: FrozenDict[str, object] | None
    digest: str


class CameraRgbSubscription:
    """One generation-fenced, capacity-one asynchronous camera RGB stream."""

    __slots__ = (
        "_application",
        "_caller_loop",
        "_close_lock",
        "_dropped_frames",
        "_end",
        "_entity_id",
        "_event",
        "_frames",
        "_generation",
        "_last_published_tick",
        "_last_received_tick",
        "_owner_closed",
        "_run_id",
        "_token",
    )

    def __init__(
        self,
        application: FastSimApplication,
        *,
        caller_loop: asyncio.AbstractEventLoop,
        token: str,
        entity_id: str,
    ) -> None:
        self._application = application
        self._caller_loop = caller_loop
        self._token = token
        self._entity_id = entity_id
        self._run_id: str | None = None
        self._generation: int | None = None
        self._frames: deque[CameraRgbFrame] = deque(maxlen=1)
        self._event = asyncio.Event()
        self._end: _CameraRgbStreamEnd | None = None
        self._last_published_tick = -1
        self._last_received_tick = -1
        self._dropped_frames = 0
        self._owner_closed = False
        self._close_lock = asyncio.Lock()

    @property
    def entity_id(self) -> str:
        return self._entity_id

    @property
    def run_id(self) -> str:
        value = self._run_id
        if value is None:
            raise RuntimeError("camera RGB subscription admission is incomplete")
        return value

    @property
    def generation(self) -> int:
        value = self._generation
        if value is None:
            raise RuntimeError("camera RGB subscription admission is incomplete")
        return value

    @property
    def capacity(self) -> int:
        return 1

    @property
    def dropped_frames(self) -> int:
        return self._dropped_frames

    @property
    def closed(self) -> bool:
        return self._end is not None

    async def receive(self, timeout: float | None = None) -> CameraRgbFrame:
        """Return the latest selected frame, always newer than the prior result."""

        self._require_caller_loop()
        wait_timeout = normalize_timeout(
            timeout,
            "camera RGB subscription receive timeout",
            positive=True,
        )
        while True:
            if self._end is not None:
                self._raise_end(self._end)
            if self._frames:
                frame = self._frames.popleft()
                if frame.sim_tick <= self._last_received_tick:
                    continue
                self._last_received_tick = frame.sim_tick
                if not self._frames:
                    self._event.clear()
                return frame
            self._event.clear()
            try:
                if wait_timeout is None:
                    await self._event.wait()
                else:
                    await asyncio.wait_for(self._event.wait(), timeout=wait_timeout)
            except TimeoutError:
                raise TimeoutError("camera RGB subscription receive timed out") from None

    async def close(self) -> None:
        """Remove capture demand promptly; repeated calls are harmless."""

        self._require_caller_loop()
        self._finish_local(
            _CameraRgbStreamEnd(
                code=SimulationQueryErrorCode.CLOSED,
                message="camera RGB subscription is closed",
                run_id=self._run_id or "unavailable",
                generation=self._generation or 1,
                entity_id=self._entity_id,
            )
        )
        async with self._close_lock:
            if self._owner_closed:
                return
            try:
                await self._application._close_camera_rgb_subscription(self._token)
            except RuntimeError:
                if not self._application._closed:
                    raise
            finally:
                self._owner_closed = True

    async def __aenter__(self) -> CameraRgbSubscription:
        if self.closed:
            raise RuntimeError("camera RGB subscription is closed")
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    def _bind(self, registration: _CameraRgbRegistration) -> None:
        if registration.token != self._token or registration.entity_id != self._entity_id:
            raise RuntimeError("camera RGB subscription admission identity changed")
        self._run_id = registration.run_id
        self._generation = registration.generation

    def _publish_from_owner(self, item: object) -> None:
        try:
            self._caller_loop.call_soon_threadsafe(self._publish_local, item)
        except RuntimeError:
            # A caller that destroys its event loop without closing the
            # subscription cannot accept more values.  Application teardown
            # still removes the broker-owned demand deterministically.
            return

    def _publish_local(self, item: object) -> None:
        if self._end is not None:
            return
        if type(item) is _CameraRgbStreamEnd:
            self._finish_local(item)
            return
        if type(item) is not CameraRgbFrame:
            self._finish_local(
                _CameraRgbStreamEnd(
                    SimulationQueryErrorCode.INTEGRITY,
                    "camera RGB subscription received an invalid payload",
                    self._run_id or "unavailable",
                    self._generation or 1,
                    self._entity_id,
                )
            )
            return
        if self._run_id is not None and (
            item.run_id != self._run_id
            or item.generation != self._generation
            or item.entity_id != self._entity_id
        ):
            self._finish_local(
                _CameraRgbStreamEnd(
                    SimulationQueryErrorCode.INTEGRITY,
                    "camera RGB frame metadata differs from its subscription fence",
                    self._run_id,
                    cast(int, self._generation),
                    self._entity_id,
                )
            )
            return
        if item.sim_tick <= self._last_published_tick:
            return
        self._last_published_tick = item.sim_tick
        if self._frames:
            self._frames.clear()
            self._dropped_frames += 1
        self._frames.append(item)
        self._event.set()

    def _finish_local(self, end: _CameraRgbStreamEnd) -> None:
        if self._end is not None:
            return
        self._frames.clear()
        self._end = end
        self._event.set()

    def _require_caller_loop(self) -> None:
        if asyncio.get_running_loop() is not self._caller_loop:
            raise RuntimeError("camera RGB subscription must be used on its creating event loop")

    @staticmethod
    def _raise_end(end: _CameraRgbStreamEnd) -> None:
        raise SimulationQueryError(
            end.code,
            end.message,
            run_id=end.run_id,
            generation=end.generation,
            entity_id=end.entity_id,
        ) from None


class ApplicationKinematicsClient:
    """Beginner-first, solve-only kinematics client for one Application."""

    __slots__ = ("_application",)

    def __init__(self, application: FastSimApplication) -> None:
        self._application = application

    async def descriptor(self) -> KinematicsSolverDescriptor:
        """Return the explicitly selected solver's validated descriptor."""

        await self._application._ensure_prepared()
        return cast(
            "KinematicsSolverDescriptor",
            await self._application._invoke_kinematics(
                self._application._root_required().kinematics_descriptor_async()
            ),
        )

    async def solve(
        self,
        robot: str,
        base_frame: str,
        tip_frame: str,
        *,
        xyz_m: Sequence[float],
        quat_xyzw: Sequence[float],
        reference_frame: str | None = None,
        request_id: str | None = None,
        group: str | None = None,
        start: object | None = None,
        locked_joints: Sequence[object] = (),
        position_tolerance_m: float = 1e-4,
        orientation_tolerance_rad: float = 1e-3,
        max_iterations: int = 256,
        timeout_s: float = 1.0,
        collision_mode: str = "none",
        seed: int | None = None,
        max_solutions: int = 1,
    ) -> IKSolveResponse:
        """Solve an EE pose without sending any control command.

        ``robot`` accepts either a canonical entity ID such as ``robots.arm``
        or its Scenario alias such as ``arm``.  Omitting ``start`` captures the
        current joint state atomically.  Multi-group robots may pass ``group``
        to select the exact ordered chain state.
        """

        target_quaternion = cast(
            tuple[float, float, float, float],
            _finite_vector(quat_xyzw, "quat_xyzw", 4),
        )
        if math.sqrt(sum(value * value for value in target_quaternion)) < 1.0e-12:
            raise ValueError("kinematics quat_xyzw must have non-zero norm")
        canonical_locks = _bounded_objects(locked_joints, "locked_joints", 512)
        _validate_optional_kinematics_values(start, canonical_locks)
        values = KinematicsSolveValues(
            robot=_non_empty_text(robot, "robot"),
            base_frame=_kinematics_identifier(base_frame, "base_frame"),
            tip_frame=_kinematics_identifier(tip_frame, "tip_frame"),
            xyz_m=cast(tuple[float, float, float], _finite_vector(xyz_m, "xyz_m", 3)),
            quat_xyzw=target_quaternion,
            reference_frame=(
                None if reference_frame is None else _kinematics_identifier(reference_frame, "reference_frame")
            ),
            request_id=uuid.uuid4().hex if request_id is None else _kinematics_identifier(request_id, "request_id"),
            group=None if group is None else _non_empty_text(group, "group"),
            start=start,
            locked_joints=canonical_locks,
            position_tolerance_m=_bounded_positive_number(
                position_tolerance_m,
                "position_tolerance_m",
                maximum=1_000.0,
            ),
            orientation_tolerance_rad=_bounded_positive_number(
                orientation_tolerance_rad,
                "orientation_tolerance_rad",
                maximum=math.pi,
            ),
            max_iterations=_bounded_integer(max_iterations, "max_iterations", minimum=1, maximum=100_000),
            timeout_s=_bounded_positive_number(timeout_s, "timeout_s", maximum=300.0),
            collision_mode=_kinematics_collision_mode(collision_mode),
            seed=_kinematics_seed(seed),
            max_solutions=_bounded_integer(max_solutions, "max_solutions", minimum=1, maximum=64),
        )
        await self._application._ensure_prepared()
        return cast(
            "IKSolveResponse",
            await self._application._invoke_kinematics(
                self._application._root_required().kinematics_solve_values_async(values)
            ),
        )

    async def solve_request(self, request: IKRequest) -> IKSolveResponse:
        """Solve one advanced canonical SPI request exactly as supplied."""

        await self._application._ensure_prepared()
        return cast(
            "IKSolveResponse",
            await self._application._invoke_kinematics(
                self._application._root_required().kinematics_solve_async(request)
            ),
        )


class FastSimApplication:
    """Asynchronous facade for one immutable direct-development Run."""

    __slots__ = (
        "_authority",
        "_closed",
        "_control",
        "_default_timeout",
        "_factory_options",
        "_frames",
        "_geometry",
        "_kinematics",
        "_loop",
        "_manager_init_lock",
        "_manager_value",
        "_open_lock",
        "_plan",
        "_planning_reads",
        "_root",
        "_scene",
        "_snapshot_cache",
        "_visualization",
    )

    def __init__(
        self,
        plan: ExecutionPlan,
        *,
        authority: ApplicationAuthority | str = ApplicationAuthority.EXCLUSIVE,
        timeout: float | None = None,
        planning_reads: bool = False,
        kinematics_solver: str = DEFAULT_KINEMATICS_SOLVER_ID,
        kinematics_config: Mapping[str, object] | None = None,
        output_policy: RunOutputPolicy | None = None,
        _factory_options: Mapping[str, object] | None = None,
    ) -> None:
        if type(plan) is not ExecutionPlan:
            raise TypeError("FastSimApplication requires an exact ExecutionPlan")
        if type(planning_reads) is not bool:
            raise TypeError("planning_reads must be boolean")
        if output_policy is not None and type(output_policy) is not RunOutputPolicy:
            raise TypeError("output_policy must be an exact RunOutputPolicy or None")
        self._plan = plan
        self._planning_reads = planning_reads
        self._authority = normalize_application_authority(authority)
        self._factory_options = dict(_factory_options or {})
        if "application_kinematics_solver" in self._factory_options:
            raise ValueError("kinematics_solver was supplied through two application factory seams")
        if "application_kinematics_config" in self._factory_options:
            raise ValueError("kinematics_config was supplied through two application factory seams")
        self._factory_options["application_kinematics_solver"] = kinematics_solver
        self._factory_options["application_kinematics_config"] = kinematics_config
        if output_policy is not None:
            if "output_policy" in self._factory_options:
                raise ValueError("output_policy was supplied through two application factory seams")
            self._factory_options["output_policy"] = output_policy
        self._default_timeout = _optional_timeout(timeout)
        self._loop: ApplicationEventLoop | None = None
        self._root: CompositionRoot | None = None
        self._snapshot_cache: ApplicationSnapshot | None = None
        self._manager_value: _ApplicationControlManager | None = None
        self._manager_init_lock: asyncio.Lock | None = None
        self._closed = False
        self._open_lock = asyncio.Lock()
        self._control = ApplicationControlClient(self)
        self._scene = ApplicationSceneClient(self)
        self._frames = ApplicationFrameClient(self)
        self._geometry = ApplicationGeometryClient(self)
        self._kinematics = ApplicationKinematicsClient(self)
        self._visualization = ApplicationVisualizationClient(self)

    @property
    def run_id(self) -> str:
        return self._root_required().run_id

    @property
    def plan_digest(self) -> str:
        return self._plan.digest

    @property
    def authority(self) -> ApplicationAuthority:
        return self._authority

    @property
    def control(self) -> ApplicationControlClient:
        return self._control

    @property
    def scene(self) -> ApplicationSceneClient:
        return self._scene

    @property
    def frames(self) -> ApplicationFrameClient:
        return self._frames

    @property
    def geometry(self) -> ApplicationGeometryClient:
        return self._geometry

    @property
    def kinematics(self) -> ApplicationKinematicsClient:
        """Access the lazy solve-only kinematics service."""

        return self._kinematics

    @property
    def visualization(self) -> ApplicationVisualizationClient:
        """Access portable debug drawing without a backend SDK."""

        return self._visualization

    @property
    def scenario(self) -> ApplicationScenarioView:
        scenario = self._plan.scenario
        return ApplicationScenarioView(
            source=cast(FrozenDict[str, object], scenario.source),
            scene=cast(FrozenDict[str, object], scenario.scene),
            behavior=cast(FrozenDict[str, object] | None, scenario.behavior),
            evaluation=cast(FrozenDict[str, object] | None, scenario.evaluation),
            digest=scenario.digest,
        )

    async def open(self, timeout: float | None = None) -> FastSimApplication:
        effective_timeout = self._effective_timeout(timeout)
        async with self._open_lock:
            if self._closed:
                raise RuntimeError("FastSimApplication is closed")
            if self._root is not None:
                return self
            run_id = uuid.uuid4().hex
            loop = ApplicationEventLoop(run_id)
            cancellation = _OpenCancellationState()

            async def open_plan_owned() -> CompositionRoot:
                root = await CompositionRoot.open_plan(
                    self._plan,
                    run_id=run_id,
                    application_enabled=True,
                    application_planning_reads=self._planning_reads,
                    application_authority=self._authority,
                    **self._factory_options,
                )
                if cancellation.publish(root):
                    # Cancellation may race with the final successful open turn.
                    # Close the newly published root while owner-loop affinity is
                    # still available; ApplicationEventLoop.close remains the
                    # bounded fallback if this cleanup itself is interrupted.
                    with suppress(BaseException):
                        await root.close(_CLEANUP_TIMEOUT_SECONDS)
                return root

            def open_owned() -> CompositionRoot:
                loop.start(effective_timeout)
                return loop.run(open_plan_owned(), effective_timeout)

            task = asyncio.create_task(asyncio.to_thread(open_owned))
            try:
                root = await asyncio.shield(task)
            except asyncio.CancelledError:
                published_root = cancellation.request_cancel()
                await _cleanup_open_attempt(task, loop, published_root)
                raise
            except BaseException:
                published_root = cancellation.request_cancel()
                await _cleanup_open_attempt(task, loop, published_root)
                raise
            self._loop = loop
            self._root = root
            self._snapshot_cache = root.snapshot
            return self

    async def prepare(self, timeout: float | None = None) -> ApplicationSnapshot:
        effective_timeout = self._effective_timeout(timeout)
        await self.open(effective_timeout)
        snapshot = await self._invoke(self._root_required().prepare(effective_timeout))
        self._snapshot_cache = snapshot
        await self._manager()
        return snapshot

    async def start(self, timeout: float | None = None) -> ApplicationSnapshot:
        effective_timeout = self._effective_timeout(timeout)
        await self.open(effective_timeout)
        snapshot = await self._invoke(self._root_required().start(effective_timeout))
        self._snapshot_cache = snapshot
        await self._manager()
        return snapshot

    async def pause(self, timeout: float | None = None) -> ApplicationSnapshot:
        return await self._lifecycle("pause", timeout)

    async def resume(self, timeout: float | None = None) -> ApplicationSnapshot:
        return await self._lifecycle("resume", timeout)

    async def single_step(self, timeout: float | None = None) -> ApplicationSnapshot:
        return await self._lifecycle("single_step", timeout)

    async def reset(self, timeout: float | None = None) -> ApplicationSnapshot:
        return await self._lifecycle("reset", timeout)

    async def stop(self, timeout: float | None = None) -> ApplicationSnapshot:
        effective_timeout = self._effective_timeout(timeout)
        if self._root is None:
            await self.open(effective_timeout)
        await self._close_manager(effective_timeout)
        snapshot = await self._invoke(self._root_required().stop(effective_timeout))
        self._snapshot_cache = snapshot
        return snapshot

    async def snapshot(self) -> ApplicationSnapshot:
        await self.open()
        snapshot = await self._invoke(self._root_required().snapshot_async())
        self._snapshot_cache = snapshot
        return snapshot

    async def plugin_status(self) -> PluginHostSnapshot | None:
        await self.open()
        return await self._invoke(self._root_required().plugin_status_async())

    async def plugin_events(self) -> tuple[PublishedPluginEvent, ...]:
        """Return the bounded immutable history of events published by plugins."""

        await self.open()
        return cast(
            tuple[PublishedPluginEvent, ...],
            await self._invoke(self._root_required().plugin_events_async()),
        )

    async def run_info(self) -> RunInfoSnapshot:
        """Return immutable public identity for this direct Run."""

        await self.open()
        return RunInfoSnapshot(
            run_id=self.run_id,
            plan_digest=self._plan.digest,
            name=self._plan.name,
            backend=self._plan.backend,
            physics_hz=cast(float | None, self._plan.runtime.get("physics_hz")),
            rate_policy=cast(Literal["exact", "accumulate"] | None, self._plan.runtime.get("rate_policy")),
        )

    async def state(self) -> ApplicationStateSnapshot:
        await self._ensure_prepared()
        world, observation = await self._invoke(self._root_required().committed_state_async())
        return ApplicationStateSnapshot(world, observation)

    async def camera_rgb(self, entity_id: str, timeout: float | None = None) -> CameraRgbFrame:
        await self._ensure_prepared()
        effective_timeout = self._effective_timeout(timeout)

        async def query() -> CameraRgbFrame:
            service = await self._root_required().simulation_query_async()
            return service.camera_rgb(entity_id, effective_timeout)

        return cast(CameraRgbFrame, await self._invoke_query(query()))

    async def articulation_diagnostics(
        self, request: SimulationArticulationDiagnosticsRequest, timeout: float | None = None,
    ) -> Mapping[str, object]:
        """Read effective native drive values on an already prepared Run without stepping."""
        effective_timeout = self._effective_timeout(timeout)
        if self._closed or self._root is None:
            raise SimulationQueryError(
                SimulationQueryErrorCode.UNAVAILABLE, "drive diagnostics requires a prepared Run",
            )

        async def query() -> Mapping[str, object]:
            service = await self._root_required().simulation_query_async()
            return service.articulation_diagnostics(request, effective_timeout)

        return cast(Mapping[str, object], await self._invoke_query(query()))

    async def start_contact_diagnostics(
        self, request: SimulationContactDiagnosticsRequest, timeout: float | None = None,
    ) -> int:
        """Enable bounded read-only evidence on an already prepared Run; never step physics."""
        effective_timeout = self._effective_timeout(timeout)
        if self._closed or self._root is None:
            raise SimulationQueryError(
                SimulationQueryErrorCode.UNAVAILABLE, "contact diagnostics requires a prepared Run",
            )

        async def query() -> int:
            service = await self._root_required().simulation_query_async()
            return service.start_contact_diagnostics(request, effective_timeout)

        return cast(int, await self._invoke_query(query()))

    async def contact_diagnostics(
        self, epoch: int, after_sequence: int = 0, timeout: float | None = None,
    ) -> Mapping[str, object]:
        """Read detached per-substep records after a cursor; gaps are explicit failures."""
        effective_timeout = self._effective_timeout(timeout)
        if self._closed or self._root is None:
            raise SimulationQueryError(
                SimulationQueryErrorCode.UNAVAILABLE, "contact diagnostics requires a prepared Run",
            )

        async def query() -> Mapping[str, object]:
            service = await self._root_required().simulation_query_async()
            return service.contact_diagnostics(epoch, after_sequence, effective_timeout)

        return cast(Mapping[str, object], await self._invoke_query(query()))

    async def stop_contact_diagnostics(self, timeout: float | None = None) -> None:
        """Release evidence buffers/views; world close/reset also disables collection."""
        effective_timeout = self._effective_timeout(timeout)
        if self._closed or self._root is None:
            return

        async def query() -> None:
            service = await self._root_required().simulation_query_async()
            service.stop_contact_diagnostics(effective_timeout)

        await self._invoke_query(query())

    async def performance(self, timeout: float | None = None) -> SimulationPerformanceSnapshot:
        """Read cumulative API-wall timings without stepping or extra camera capture.

        Shared capture/fanout counters cover all subscribers of this Run. Parent
        and child timings overlap; these values are not a summed CPU/GPU cost.
        """

        effective_timeout = self._effective_timeout(timeout)
        if self._closed or self._root is None:
            raise SimulationQueryError(
                SimulationQueryErrorCode.CLOSED if self._closed else SimulationQueryErrorCode.UNAVAILABLE,
                "simulation performance requires an already prepared Run",
                run_id=None if self._root is None else self._root.run_id,
            ) from None
        return cast(
            SimulationPerformanceSnapshot,
            await self._invoke_query(self._root_required().performance_async(effective_timeout)),
        )

    async def observe_performance(
        self, observer_id: str, lease_seconds: float = 5.0, timeout: float | None = None
    ) -> None:
        """Explicitly acquire/renew one bounded lease; never open or prepare a Run."""

        observer_id = _performance_observer_id(observer_id)
        lease_seconds = _performance_lease_seconds(lease_seconds)
        effective_timeout = self._effective_timeout(timeout)
        if self._closed or self._root is None:
            raise SimulationQueryError(
                SimulationQueryErrorCode.CLOSED if self._closed else SimulationQueryErrorCode.UNAVAILABLE,
                "performance observation requires an already prepared Run",
                run_id=None if self._root is None else self._root.run_id,
            ) from None
        await self._invoke_query(
            self._root_required().observe_performance_async(observer_id, lease_seconds, effective_timeout)
        )

    async def stop_performance_observation(self, observer_id: str, timeout: float | None = None) -> None:
        """Idempotently release an observer; the final release disables all timings."""

        observer_id = _performance_observer_id(observer_id)
        effective_timeout = self._effective_timeout(timeout)
        if self._closed or self._root is None:
            return
        await self._invoke_query(
            self._root_required().stop_performance_observation_async(observer_id, effective_timeout)
        )

    async def start_fluid_emitter(self, request: FluidEmitterRequest) -> FluidEmitterStatus:
        """Start one simulation-time particle emitter after prepare."""

        await self._ensure_prepared()

        async def start() -> FluidEmitterStatus:
            service = await self._root_required().fluid_emitter_async()
            return service.start(request)

        return cast(FluidEmitterStatus, await self._invoke(start()))

    async def fluid_emitter_status(self, emitter_id: str) -> FluidEmitterStatus:
        await self._ensure_prepared()

        async def status() -> FluidEmitterStatus:
            service = await self._root_required().fluid_emitter_async()
            return service.status(emitter_id)

        return cast(FluidEmitterStatus, await self._invoke(status()))

    async def stop_fluid_emitter(self, emitter_id: str) -> FluidEmitterStatus:
        """Permanently stop one liquid emitter."""

        await self._ensure_prepared()

        async def stop() -> FluidEmitterStatus:
            service = await self._root_required().fluid_emitter_async()
            return service.stop(emitter_id)

        return cast(FluidEmitterStatus, await self._invoke(stop()))

    async def set_fluid_emitter_enabled(self, emitter_id: str, enabled: bool) -> FluidEmitterStatus:
        """Pause or resume one non-terminal liquid emitter."""

        await self._ensure_prepared()

        async def update() -> FluidEmitterStatus:
            service = await self._root_required().fluid_emitter_async()
            return service.set_enabled(emitter_id, enabled)

        return cast(FluidEmitterStatus, await self._invoke(update()))

    async def create_fluid_reservoir(self, spec: FluidReservoirSpec) -> FluidReservoirStatus:
        """Create one conserved liquid reservoir for this Run."""

        await self._ensure_prepared()

        async def create() -> FluidReservoirStatus:
            service = await self._root_required().fluid_emitter_async()
            return service.create_reservoir(spec)

        return cast(FluidReservoirStatus, await self._invoke(create()))

    async def fluid_reservoir_status(self, reservoir_id: str) -> FluidReservoirStatus:
        await self._ensure_prepared()

        async def status() -> FluidReservoirStatus:
            service = await self._root_required().fluid_emitter_async()
            return service.reservoir_status(reservoir_id)

        return cast(FluidReservoirStatus, await self._invoke(status()))

    async def set_fluid_reservoir_volume(
        self,
        reservoir_id: str,
        volume_ml: float,
    ) -> FluidReservoirStatus:
        """Refill or drain a reservoir without recreating the scene."""

        await self._ensure_prepared()

        async def update() -> FluidReservoirStatus:
            service = await self._root_required().fluid_emitter_async()
            return service.set_reservoir_volume(reservoir_id, volume_ml)

        return cast(FluidReservoirStatus, await self._invoke(update()))

    async def subscribe_camera_rgb(
        self,
        entity_id: str,
        max_rate_hz: float = 30.0,
        capacity: int = 1,
        timeout: float | None = None,
    ) -> CameraRgbSubscription:
        """Open a latest-frame RGB subscription pinned to the active generation."""

        if type(max_rate_hz) not in {int, float}:
            raise TypeError("camera RGB subscription max_rate_hz must be a number")
        rate = float(max_rate_hz)
        if not math.isfinite(rate) or rate <= 0.0:
            raise ValueError("camera RGB subscription max_rate_hz must be finite and positive")
        if type(capacity) is not int:
            raise TypeError("camera RGB subscription capacity must be an exact integer")
        if capacity != 1:
            raise ValueError("camera RGB subscription capacity must be exactly one")
        if type(entity_id) is not str:
            raise SimulationQueryError(
                SimulationQueryErrorCode.INVALID_REQUEST,
                "entity_id must be a canonical sensors.* identifier",
            ) from None
        effective_timeout = (
            self._default_timeout
            if timeout is None
            else normalize_timeout(timeout, "camera RGB subscription timeout", positive=True)
        )
        if self._closed:
            raise SimulationQueryError(
                SimulationQueryErrorCode.CLOSED,
                "camera RGB subscription source is closed",
                entity_id=entity_id if type(entity_id) is str else None,
            ) from None
        await self._ensure_prepared()
        token = uuid.uuid4().hex
        subscription = CameraRgbSubscription(
            self,
            caller_loop=asyncio.get_running_loop(),
            token=token,
            entity_id=entity_id,
        )

        async def subscribe_owned() -> _CameraRgbRegistration:
            return await self._root_required().subscribe_camera_rgb_async(
                token=token,
                entity_id=entity_id,
                max_rate_hz=rate,
                timeout=effective_timeout,
                publish=subscription._publish_from_owner,
            )

        try:
            registration = cast(
                _CameraRgbRegistration,
                await self._invoke_query(subscribe_owned()),
            )
            subscription._bind(registration)
            return subscription
        except asyncio.CancelledError:
            subscription._finish_local(
                _CameraRgbStreamEnd(
                    SimulationQueryErrorCode.CLOSED,
                    "camera RGB subscription admission was cancelled",
                    "unavailable",
                    1,
                    entity_id,
                )
            )
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(self._close_camera_rgb_subscription(token))
            raise

    async def _close_camera_rgb_subscription(self, token: str) -> None:
        loop = self._loop
        root = self._root
        if loop is None or root is None:
            return

        async def close_owned() -> None:
            await root.unsubscribe_camera_rgb_async(token)

        await self._invoke(close_owned())

    async def particle_fluid(
        self,
        entity_id: str,
        timeout: float | None = None,
    ) -> ParticleFluidSnapshot:
        await self._ensure_prepared()
        effective_timeout = self._effective_timeout(timeout)

        async def query() -> ParticleFluidSnapshot:
            service = await self._root_required().simulation_query_async()
            return service.particle_fluid(entity_id, effective_timeout)

        return cast(ParticleFluidSnapshot, await self._invoke_query(query()))

    async def deformable(
        self,
        entity_id: str,
        timeout: float | None = None,
    ) -> DeformableSnapshot:
        """Read one deformable's current world-frame node state."""

        await self._ensure_prepared()
        effective_timeout = self._effective_timeout(timeout)

        async def query() -> DeformableSnapshot:
            service = await self._root_required().simulation_query_async()
            return service.deformable(entity_id, effective_timeout)

        return cast(DeformableSnapshot, await self._invoke_query(query()))

    async def close(self, timeout: float | None = None) -> ApplicationSnapshot | None:
        effective_timeout = self._effective_timeout(timeout)
        async with self._open_lock:
            if self._closed:
                return self._snapshot_cache
            self._closed = True
            root, loop = self._root, self._loop
            if root is None or loop is None:
                return self._snapshot_cache
            primary: BaseException | None = None
            with suppress(Exception):
                await self._close_manager(effective_timeout)
            try:
                self._snapshot_cache = await self._invoke(root.close(effective_timeout))
            except BaseException as error:
                primary = error
                self._snapshot_cache = root.snapshot
            try:
                await asyncio.to_thread(loop.close, effective_timeout)
            except BaseException as error:
                if primary is None:
                    primary = error
                else:
                    with suppress(Exception):
                        primary.add_note(f"additional application-loop cleanup failure: {type(error).__name__}")
            self._root = None
            self._loop = None
            if primary is not None:
                raise primary
            return self._snapshot_cache

    async def __aenter__(self) -> FastSimApplication:
        return await self.open()

    async def __aexit__(
        self,
        _exception_type: type[BaseException] | None,
        exception: BaseException | None,
        _traceback: object,
    ) -> None:
        if exception is None:
            await self.close()
            return
        try:
            await self.close()
        except BaseException as cleanup_error:
            with suppress(Exception):
                exception.add_note(f"FastSimApplication cleanup failed: {type(cleanup_error).__name__}")

    async def _lifecycle(self, operation: str, timeout: float | None) -> ApplicationSnapshot:
        effective_timeout = self._effective_timeout(timeout)
        await self.open(effective_timeout)
        snapshot = await self._invoke(getattr(self._root_required(), operation)(effective_timeout))
        self._snapshot_cache = snapshot
        return snapshot

    async def _ensure_prepared(self) -> None:
        snapshot = await self.snapshot()
        if snapshot.runtime.generation <= 0:
            await self.prepare()

    async def _manager(self) -> _ApplicationControlManager:
        await self._ensure_prepared()
        manager = self._manager_value
        if manager is not None:
            return manager

        async def get_or_create() -> _ApplicationControlManager:
            lock = self._manager_init_lock
            if lock is None:
                lock = asyncio.Lock()
                self._manager_init_lock = lock
            async with lock:
                current = self._manager_value
                if current is None:
                    grant = await self._root_required().application_services_async()
                    current = _ApplicationControlManager(
                        grant,
                        run_id=self._root_required().run_id,
                        aliases=_scenario_aliases(self._plan.scenario, grant.descriptors),
                    )
                    self._manager_value = current
                return current

        return await self._invoke(get_or_create())

    async def _close_manager(self, timeout: float | None) -> None:
        if self._loop is None:
            return

        async def close_owned() -> None:
            lock = self._manager_init_lock
            if lock is None:
                lock = asyncio.Lock()
                self._manager_init_lock = lock
            async with lock:
                manager = self._manager_value
                if manager is not None:
                    await manager.close(timeout)
                    self._manager_value = None

        await self._invoke(close_owned())

    async def _submit_control(self, operation) -> str:
        """Submit with cancellation recovery so an unseen Chunk cannot survive."""

        loop = self._loop
        if loop is None:
            operation.close()
            raise RuntimeError("FastSimApplication is not open")
        registered: concurrent.futures.Future[tuple[str | None, tuple[str, str, tuple[str, ...]] | None]] = (
            concurrent.futures.Future()
        )
        cancel_requested: concurrent.futures.Future[None] = concurrent.futures.Future()

        async def submit_owned() -> str:
            try:
                operation_id = await operation
            except ApplicationControlError as error:
                if not registered.done():
                    registered.set_result((None, (error.code, error.message, error.choices)))
                raise
            except BaseException:
                if not registered.done():
                    registered.set_result((None, None))
                raise
            if not registered.done():
                registered.set_result((operation_id, None))
            if cancel_requested.done():
                manager = self._manager_value
                if manager is not None:
                    with suppress(Exception):
                        await manager.cancel(operation_id, _CLEANUP_TIMEOUT_SECONDS)
            return operation_id

        bridge = loop.submit(submit_owned())
        try:
            operation_id, control_error = await asyncio.wrap_future(registered)
            if control_error is not None:
                code, message, choices = control_error
                raise ApplicationControlError(code, message, choices=choices) from None
            if operation_id is None:
                return await asyncio.wrap_future(bridge)
            return operation_id
        except asyncio.CancelledError:
            if not cancel_requested.done():
                cancel_requested.set_result(None)
            operation_id: str | None = None
            with suppress(asyncio.CancelledError, Exception):
                operation_id, _ = await asyncio.wait_for(
                    asyncio.shield(asyncio.wrap_future(registered)),
                    timeout=_CLEANUP_TIMEOUT_SECONDS,
                )
            if operation_id is not None:
                with suppress(Exception):
                    await asyncio.shield(self._control_cancel(operation_id, _CLEANUP_TIMEOUT_SECONDS))
            raise
        except BaseException:
            if not registered.done():
                operation.close()
            raise

    async def _control_status(self, operation_id: str) -> ApplicationControlStatus:
        manager = await self._manager()

        async def read() -> ApplicationControlStatus:
            return manager.status(operation_id)

        return cast(ApplicationControlStatus, await self._invoke_control(read()))

    async def _control_result(self, operation_id: str, timeout: float | None) -> ChunkResult:
        manager = await self._manager()
        return cast(ChunkResult, await self._invoke_control(manager.result(operation_id, _optional_timeout(timeout))))

    async def _control_cancel(self, operation_id: str, timeout: float | None) -> bool:
        manager = await self._manager()
        return cast(bool, await self._invoke_control(manager.cancel(operation_id, self._effective_timeout(timeout))))

    async def _control_release(self, operation_id: str) -> bool:
        manager = await self._manager()

        async def release() -> bool:
            return manager.release(operation_id)

        return cast(bool, await self._invoke_control(release()))

    async def _invoke_control(self, coroutine) -> object:
        """Preserve stable control failures across the owner-loop boundary."""

        if self._loop is None:
            coroutine.close()
            raise RuntimeError("FastSimApplication is not open")

        async def capture() -> _PublicControlOutcome:
            try:
                return _PublicControlOutcome(value=await coroutine)
            except ApplicationControlError as error:
                return _PublicControlOutcome(failure=_PublicControlFailure(error.code, error.message, error.choices))
            except TimeoutError:
                return _PublicControlOutcome(timed_out=True)

        outcome = cast(_PublicControlOutcome, await self._invoke(capture()))
        if outcome.failure is not None:
            failure = outcome.failure
            raise ApplicationControlError(
                failure.code,
                failure.message,
                choices=failure.choices,
            ) from None
        if outcome.timed_out:
            raise TimeoutError("application control operation timed out") from None
        return outcome.value

    async def _invoke_query(self, coroutine) -> object:
        """Detach and reconstruct typed query failures outside the owner loop."""

        if self._loop is None:
            coroutine.close()
            raise RuntimeError("FastSimApplication is not open")

        async def capture() -> _PublicQueryOutcome:
            try:
                return _PublicQueryOutcome(value=await coroutine)
            except SceneQueryError as error:
                return _PublicQueryOutcome(failure=_planning_query_failure("scene", error))
            except FrameQueryError as error:
                return _PublicQueryOutcome(failure=_planning_query_failure("frame", error))
            except SceneGeometryError as error:
                return _PublicQueryOutcome(failure=_planning_query_failure("geometry", error))
            except SimulationQueryError as error:
                return _PublicQueryOutcome(
                    failure=_PublicQueryFailure(
                        kind="simulation",
                        code=error.code.value,
                        message=error.message,
                        run_id=error.run_id,
                        generation=error.generation,
                        entity_id=error.entity_id,
                    )
                )

        outcome = cast(_PublicQueryOutcome, await self._invoke(capture()))
        if outcome.failure is None:
            return outcome.value
        failure = outcome.failure
        if failure.kind == "scene":
            raise SceneQueryError(
                failure.code,
                failure.message,
                run_id=failure.run_id,
                generation=failure.generation,
            ) from None
        if failure.kind == "frame":
            raise FrameQueryError(
                failure.code,
                failure.message,
                run_id=failure.run_id,
                generation=failure.generation,
            ) from None
        if failure.kind == "geometry":
            raise SceneGeometryError(
                failure.code,
                failure.message,
                run_id=failure.run_id,
                generation=failure.generation,
            ) from None
        if failure.kind == "simulation":
            raise SimulationQueryError(
                SimulationQueryErrorCode(failure.code),
                failure.message,
                run_id=failure.run_id,
                generation=failure.generation,
                entity_id=failure.entity_id,
            ) from None
        raise RuntimeError("application query returned an invalid failure envelope") from None

    async def _invoke_scene_command(self, coroutine) -> object:
        """Detach typed scene-command failures from the owner event loop."""

        if self._loop is None:
            coroutine.close()
            raise RuntimeError("FastSimApplication is not open")

        async def capture() -> _PublicSceneCommandOutcome:
            try:
                return _PublicSceneCommandOutcome(value=await coroutine)
            except SceneCommandError as error:
                return _PublicSceneCommandOutcome(
                    failure=_PublicSceneCommandFailure(
                        error.code,
                        error.message,
                        error.command_id,
                        error.entity_id,
                        error.generation,
                    )
                )

        outcome = cast(_PublicSceneCommandOutcome, await self._invoke(capture()))
        if outcome.failure is None:
            return outcome.value
        failure = outcome.failure
        raise SceneCommandError(
            failure.code,
            failure.message,
            command_id=failure.command_id,
            entity_id=failure.entity_id,
            generation=failure.generation,
        ) from None

    async def _invoke_visualization(self, coroutine) -> object:
        """Detach typed visualization failures from the owner event loop."""

        if self._loop is None:
            coroutine.close()
            raise RuntimeError("FastSimApplication is not open")

        async def capture() -> _PublicVisualizationOutcome:
            try:
                return _PublicVisualizationOutcome(value=await coroutine)
            except VisualizationError as error:
                return _PublicVisualizationOutcome(
                    failure=_PublicVisualizationFailure(
                        error.code,
                        error.message,
                        error.run_id,
                        error.generation,
                    )
                )

        outcome = cast(_PublicVisualizationOutcome, await self._invoke(capture()))
        if outcome.failure is None:
            return outcome.value
        failure = outcome.failure
        raise VisualizationError(
            failure.code,
            failure.message,
            run_id=failure.run_id,
            generation=failure.generation,
        ) from None

    async def _invoke_kinematics(self, coroutine) -> object:
        """Detach stable solve failures from the private owner loop."""

        if self._loop is None:
            coroutine.close()
            raise RuntimeError("FastSimApplication is not open")

        async def capture() -> _PublicKinematicsOutcome:
            try:
                return _PublicKinematicsOutcome(value=await coroutine)
            except KinematicsSolveError as error:
                return _PublicKinematicsOutcome(
                    failure=_PublicKinematicsFailure(
                        error.code.value,
                        error.message,
                        error.request_id,
                        error.run_id,
                        error.generation,
                        error.entity_id,
                    )
                )

        outcome = cast(_PublicKinematicsOutcome, await self._invoke(capture()))
        if outcome.failure is None:
            return outcome.value
        failure = outcome.failure
        raise KinematicsSolveError(
            failure.code,
            failure.message,
            request_id=failure.request_id,
            run_id=failure.run_id,
            generation=failure.generation,
            entity_id=failure.entity_id,
        ) from None

    async def _invoke(self, coroutine):
        loop = self._loop
        if loop is None:
            coroutine.close()
            raise RuntimeError("FastSimApplication is not open")
        future = loop.submit(coroutine)
        return await asyncio.wrap_future(future)

    def _root_required(self) -> CompositionRoot:
        root = self._root
        if root is None:
            raise RuntimeError("FastSimApplication is not open")
        return root

    def _effective_timeout(self, timeout: float | None) -> float | None:
        return self._default_timeout if timeout is None else _optional_timeout(timeout)


async def _cleanup_open_attempt(
    open_task: asyncio.Task[CompositionRoot],
    loop: ApplicationEventLoop,
    published_root: CompositionRoot | None,
) -> None:
    """Bound failed or cancelled open cleanup without blocking the caller loop.

    ``asyncio.to_thread`` cannot forcibly terminate arbitrary native work.  The
    application loop can, however, reject new work, cancel its residual bridge,
    and force-stop within its own bounded close contract.  Detached task results
    are always consumed so a late native return cannot emit an unobserved-task
    warning.
    """

    budget = _CLEANUP_TIMEOUT_SECONDS
    deadline = time.monotonic() + budget

    def cleanup_owned() -> None:
        if published_root is not None and not loop.closed:
            remaining = max(0.0, deadline - time.monotonic())
            close_reserve = min(0.05, budget * 0.25)
            root_budget = max(0.0, remaining - close_reserve)
            if root_budget > 0.0:
                with suppress(BaseException):
                    loop.run(published_root.close(root_budget), root_budget)
        remaining = max(0.0, deadline - time.monotonic())
        # Even if executor scheduling consumed the caller-side budget, still
        # initiate ApplicationEventLoop's force-stop path in this detached
        # cleanup worker instead of leaving an owner thread running forever.
        loop.close(max(remaining, min(0.01, budget)))

    cleanup_completion: concurrent.futures.Future[None] = concurrent.futures.Future()

    def cleanup_thread_main() -> None:
        with suppress(BaseException):
            cleanup_owned()
        with suppress(concurrent.futures.InvalidStateError):
            cleanup_completion.set_result(None)

    cleanup_thread = threading.Thread(
        target=cleanup_thread_main,
        name=f"fastsim-open-cleanup-{loop.run_id[:48]}",
        daemon=True,
    )
    try:
        cleanup_thread.start()
    except BaseException:
        with suppress(concurrent.futures.InvalidStateError):
            cleanup_completion.set_result(None)
    cleanup_future = asyncio.wrap_future(cleanup_completion)
    open_task.add_done_callback(_consume_background_task)
    remaining = max(0.0, deadline - time.monotonic())
    if remaining > 0.0:
        await asyncio.wait((open_task, cleanup_future), timeout=remaining)


def _consume_background_task(task: asyncio.Task[Any]) -> None:
    with suppress(BaseException):
        task.result()


def application_plan(
    plan: ExecutionPlan,
    *,
    authority: ApplicationAuthority | str = ApplicationAuthority.EXCLUSIVE,
    timeout: float | None = None,
    planning_reads: bool = False,
    kinematics_solver: str = DEFAULT_KINEMATICS_SOLVER_ID,
    kinematics_config: Mapping[str, object] | None = None,
) -> FastSimApplication:
    """Create a lazy asynchronous application from one compiled Plan.

    Planning scene/frame/geometry publication is pay-for-play.  Set
    ``planning_reads=True`` only when those APIs are required; the default
    avoids locking ``planning.scene@2`` into ordinary control or sensor runs.
    Disabled planning calls fail with their typed ``SERVICE_ACCESS_DENIED``
    error and never return a partial collision scene.
    """

    return FastSimApplication(
        plan,
        authority=authority,
        timeout=timeout,
        planning_reads=planning_reads,
        kinematics_solver=kinematics_solver,
        kinematics_config=kinematics_config,
    )


def _application_plan(
    plan: ExecutionPlan,
    *,
    authority: ApplicationAuthority | str = ApplicationAuthority.EXCLUSIVE,
    timeout: float | None = None,
    planning_reads: bool = False,
    kinematics_solver: str = DEFAULT_KINEMATICS_SOLVER_ID,
    kinematics_config: Mapping[str, object] | None = None,
    runtime_bundle_factory: RuntimeBundleFactory | None = None,
    registry_factory=None,
    broker_factory=None,
    host_factory=None,
    host_options=None,
    kinematics_entry_points=None,
) -> FastSimApplication:
    """Private factory-injection seam for isolated application tests."""

    options: dict[str, object] = {}
    if runtime_bundle_factory is not None:
        options["runtime_bundle_factory"] = runtime_bundle_factory
    if registry_factory is not None:
        options["registry_factory"] = registry_factory
    if broker_factory is not None:
        options["broker_factory"] = broker_factory
    if host_factory is not None:
        options["host_factory"] = host_factory
    if host_options is not None:
        options["host_options"] = host_options
    if kinematics_entry_points is not None:
        options["application_kinematics_entry_points"] = kinematics_entry_points
    return FastSimApplication(
        plan,
        authority=authority,
        timeout=timeout,
        planning_reads=planning_reads,
        kinematics_solver=kinematics_solver,
        kinematics_config=kinematics_config,
        _factory_options=options,
    )


def application(
    path: str | Path,
    lock: str | Path | None = None,
    *,
    authority: ApplicationAuthority | str = ApplicationAuthority.EXCLUSIVE,
    launch_profile: str | None = None,
    timeout: float | None = None,
    planning_reads: bool = False,
    kinematics_solver: str = DEFAULT_KINEMATICS_SOLVER_ID,
    kinematics_config: Mapping[str, object] | None = None,
) -> FastSimApplication:
    """Compile a project Run and return its lazy asynchronous application.

    ``planning_reads`` has the same opt-in semantics as
    :func:`application_plan`. ``launch_profile`` is an unlocked compilation
    override and cannot modify an existing lock.
    """

    if type(planning_reads) is not bool:
        raise TypeError("planning_reads must be boolean")

    reject_locked_launch_profile_override(lock, launch_profile)
    context = load_project(path)
    compiler = context.compiler()
    compiled = (
        compiler.compile_file(path, launch_profile_override=launch_profile)
        if lock is None
        else compiler.compile_locked(path, lock)
    )
    return application_plan(
        compiled.execution_plan,
        authority=authority,
        timeout=timeout,
        planning_reads=planning_reads,
        kinematics_solver=kinematics_solver,
        kinematics_config=kinematics_config,
    )


def _scenario_aliases(
    scenario: ScenarioPlan,
    descriptors: tuple[ControlTargetDescriptor, ...],
) -> Mapping[str, str]:
    canonical = {descriptor.entity_id for descriptor in descriptors}
    candidates: dict[str, set[str]] = {}
    for group in scenario.scene.values():
        if not isinstance(group, FrozenDict):
            continue
        for alias, record in group.items():
            if type(alias) is not str or not isinstance(record, FrozenDict):
                continue
            entity_id = record.get("id")
            if type(entity_id) is str and entity_id in canonical:
                candidates.setdefault(alias, set()).add(entity_id)
    return MappingProxyType({alias: next(iter(values)) for alias, values in candidates.items() if len(values) == 1})


def _planning_query_failure(kind: str, error: BaseException) -> _PublicQueryFailure:
    """Copy only bounded public fields; never transfer an owner traceback."""

    values = BaseException.__getattribute__(error, "__dict__")
    code = values.get("code") if type(values) is dict else None
    message = values.get("message") if type(values) is dict else None
    run_id = values.get("run_id") if type(values) is dict else None
    generation = values.get("generation") if type(values) is dict else None
    if type(code) is not str or type(message) is not str:
        code = "SERVICE_ACCESS_DENIED"
        message = "application query returned an invalid public error"
        run_id = None
        generation = None
    if run_id is not None and type(run_id) is not str:
        run_id = None
    if generation is not None and type(generation) is not int:
        generation = None
    return _PublicQueryFailure(kind, code, message, run_id, generation)


def _joint_position_space(descriptor: ControlTargetDescriptor) -> ControlCommandSpaceDescriptor:
    matches = tuple(space for space in descriptor.command_spaces if space.command_space_id == "joint.position@1")
    if len(matches) != 1 or not matches[0].axes:
        raise ApplicationControlError(
            "NO_JOINT_POSITION_SPACE",
            "target has no unique joint.position@1 command space",
        ) from None
    return matches[0]


def _validate_track_required_semantics(
    track: ControlTrack,
    descriptors: tuple[ControlTargetDescriptor, ...],
) -> None:
    """Admit only the exact semantic contract advertised for this target space."""

    targets = tuple(
        descriptor
        for descriptor in descriptors
        if (descriptor.entity_id, descriptor.resource_group)
        == (track.resource.entity_id.value, track.resource.group.value)
    )
    if len(targets) != 1:
        raise ApplicationControlError(
            "TARGET_OUT_OF_SCOPE",
            "physical track resource does not map to one application control target",
        ) from None
    target = targets[0]
    spaces = tuple(space for space in target.command_spaces if space.command_space_id == track.command_space.value)
    if len(spaces) != 1:
        raise ApplicationControlError(
            "COMMAND_SPACE_NOT_AUTHORIZED",
            "physical track command space is not authorized for its target",
            choices=target.command_space_ids,
        ) from None
    required = spaces[0].required_semantics
    required_keys = frozenset(required)
    actual_keys = frozenset(track.semantics)
    if actual_keys != required_keys:
        raise ApplicationControlError(
            "SEMANTICS_MISMATCH",
            "physical track semantics keys must exactly match the target contract",
            choices=tuple(required),
        ) from None
    for key, choices in required.items():
        value = track.semantics[key]
        if type(value) is not str or value not in choices:
            raise ApplicationControlError(
                "SEMANTICS_MISMATCH",
                f"physical track semantics.{key} is not authorized",
                choices=choices,
            ) from None


def _joint_controller(space: ControlCommandSpaceDescriptor) -> str:
    if len(space.controller_ids) != 1:
        raise ApplicationControlError(
            "AMBIGUOUS_CONTROLLER",
            "joint position target does not have one unambiguous controller",
            choices=space.controller_ids,
        ) from None
    return space.controller_ids[0]


def _single_axis_unit(units: tuple[str, ...], axis: str) -> str:
    if len(units) != 1:
        raise ApplicationControlError(
            "AMBIGUOUS_UNITS",
            f"joint axis {axis!r} does not have one unambiguous physical unit",
            choices=units,
        ) from None
    return units[0]


def _joint_path(value: Sequence[Sequence[float]], width: int) -> tuple[tuple[float, ...], ...]:
    if isinstance(value, (str, bytes, bytearray)):
        raise ApplicationControlError("INVALID_PATH", "joint path must be a sequence") from None
    try:
        rows = tuple(value)
    except TypeError:
        raise ApplicationControlError("INVALID_PATH", "joint path must be a sequence") from None
    if not 1 <= len(rows) <= _MAX_PATH_FRAMES:
        raise ApplicationControlError("INVALID_PATH", "joint path must contain 1..4096 waypoints") from None
    result: list[tuple[float, ...]] = []
    for row in rows:
        if isinstance(row, (str, bytes, bytearray)):
            raise ApplicationControlError("INVALID_PATH", "joint waypoint must be a numeric sequence") from None
        try:
            values = tuple(row)
        except TypeError:
            raise ApplicationControlError("INVALID_PATH", "joint waypoint must be a numeric sequence") from None
        if len(values) != width:
            raise ApplicationControlError(
                "PATH_SHAPE_MISMATCH",
                f"joint waypoint must contain exactly {width} values",
            ) from None
        converted: list[float] = []
        for item in values:
            if type(item) not in {int, float} or not math.isfinite(float(item)):
                raise ApplicationControlError("INVALID_PATH", "joint waypoint values must be finite") from None
            converted.append(float(item))
        result.append(tuple(converted))
    return tuple(result)


def _tracks(value: Sequence[ControlTrack]) -> tuple[ControlTrack, ...]:
    if isinstance(value, (str, bytes, bytearray)):
        raise ApplicationControlError("INVALID_TRACKS", "tracks must be a sequence") from None
    try:
        tracks = tuple(value)
    except TypeError:
        raise ApplicationControlError("INVALID_TRACKS", "tracks must be a sequence") from None
    if not 1 <= len(tracks) <= _MAX_TRACKS or any(type(track) is not ControlTrack for track in tracks):
        raise ApplicationControlError("INVALID_TRACKS", "tracks must contain 1..64 ControlTrack values") from None
    if len({track.resource for track in tracks}) != len(tracks):
        raise ApplicationControlError("DUPLICATE_TRACK_TARGET", "tracks cannot overlap one actuator resource") from None
    if sum(len(track.frames) for track in tracks) > _MAX_TOTAL_FRAMES:
        raise ApplicationControlError("TOO_MANY_FRAMES", "tracks exceed the 16384-frame request limit") from None
    return tracks


def _non_empty_text(value: object, label: str) -> str:
    if type(value) is not str or not value:
        raise TypeError(f"kinematics {label} must be a bounded non-empty exact string")
    try:
        encoded = value.encode("utf-8", "strict")
    except UnicodeError:
        raise TypeError(f"kinematics {label} must be valid UTF-8 text") from None
    if len(encoded) > 256:
        raise TypeError(f"kinematics {label} must be a bounded non-empty exact string")
    return value


def _kinematics_identifier(value: object, label: str) -> str:
    if type(value) is not str or _KINEMATICS_IDENTIFIER.fullmatch(value) is None:
        raise TypeError(f"kinematics {label} must be a stable bounded identifier")
    return value


def _finite_vector(value: Sequence[float], label: str, length: int) -> tuple[float, ...]:
    if isinstance(value, (str, bytes, bytearray)):
        raise TypeError(f"kinematics {label} must be a numeric sequence")
    try:
        items = tuple(value)
    except TypeError:
        raise TypeError(f"kinematics {label} must be a numeric sequence") from None
    if len(items) != length:
        raise ValueError(f"kinematics {label} must contain exactly {length} values")
    return tuple(_finite_number(item, label) for item in items)


def _finite_number(value: object, label: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(float(value)):
        raise TypeError(f"kinematics {label} must be finite numeric")
    return float(value)


def _exact_integer(value: object, label: str) -> int:
    if type(value) is not int:
        raise TypeError(f"kinematics {label} must be an exact integer")
    return value


def _bounded_integer(value: object, label: str, *, minimum: int, maximum: int) -> int:
    result = _exact_integer(value, label)
    if not minimum <= result <= maximum:
        raise ValueError(f"kinematics {label} must be in [{minimum}, {maximum}]")
    return result


def _bounded_positive_number(value: object, label: str, *, maximum: float) -> float:
    result = _finite_number(value, label)
    if result <= 0.0 or result > maximum:
        raise ValueError(f"kinematics {label} must be positive and at most {maximum}")
    return result


def _kinematics_seed(value: object | None) -> int | None:
    if value is None:
        return None
    return _bounded_integer(value, "seed", minimum=0, maximum=2**63 - 1)


def _kinematics_collision_mode(value: object) -> str:
    if type(value) is not str or value not in _KINEMATICS_COLLISION_MODES:
        raise ValueError("kinematics collision_mode must be none, self, world, or self_and_world")
    return value


def _validate_optional_kinematics_values(start: object | None, locks: tuple[object, ...]) -> None:
    if start is None and not locks:
        return
    try:
        from fastsim_kinematics_solver_spi import JointLock, JointState
    except ModuleNotFoundError as error:
        raise ModuleNotFoundError(
            "custom kinematics start/locked_joints require the optional 'kinematics' extra"
        ) from error
    if start is not None and not isinstance(start, JointState):
        raise TypeError("kinematics start must be a canonical JointState or None")
    if any(not isinstance(lock, JointLock) for lock in locks):
        raise TypeError("kinematics locked_joints must contain canonical JointLock values")
    if len({lock.joint_id for lock in locks}) != len(locks):
        raise ValueError("kinematics locked_joints contains duplicate joint IDs")


def _bounded_objects(value: Sequence[object], label: str, maximum: int) -> tuple[object, ...]:
    if isinstance(value, (str, bytes, bytearray)):
        raise TypeError(f"kinematics {label} must be a sequence")
    try:
        items = tuple(value)
    except TypeError:
        raise TypeError(f"kinematics {label} must be a sequence") from None
    if len(items) > maximum:
        raise ValueError(f"kinematics {label} must contain at most {maximum} items")
    return items


def _positive_seconds(value: object, label: str) -> float:
    if type(value) not in {int, float} or not math.isfinite(float(value)) or float(value) <= 0.0:
        raise ApplicationControlError("INVALID_TIMING", f"{label} must be finite and positive") from None
    return float(value)


def _optional_timeout(value: object | None) -> float | None:
    return None if value is None else _positive_seconds(value, "timeout")


def _remaining(deadline: float | None) -> float | None:
    return None if deadline is None else max(1.0e-9, deadline - time.monotonic())


__all__ = (
    "ApplicationAuthority",
    "ApplicationControlClient",
    "ApplicationControlError",
    "ApplicationControlOperation",
    "ApplicationControlStatus",
    "ApplicationFrameClient",
    "ApplicationGeometryClient",
    "ApplicationGeometryResource",
    "ApplicationKinematicsClient",
    "ApplicationScenarioView",
    "ApplicationSceneClient",
    "ApplicationStateSnapshot",
    "ApplicationVisualizationClient",
    "CameraRgbSubscription",
    "FastSimApplication",
    "application",
    "application_plan",
)
