"""Beginner plugin client built entirely on scoped public FastSim services."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from itertools import pairwise
from types import TracebackType
from typing import cast

from fastsim.api.frames import FrameKind
from fastsim.api.geometry import ResolvedGeometryResource, ResolvedGeometryResourceBatch
from fastsim.api.planning import (
    PLANNING_CAPTURE_SERVICE_KEY,
    PlanningCaptureError,
    PlanningCaptureLease,
    PlanningCaptureService,
    PlanningGeometryResourceRef,
    PlanningMotionContract,
    PlanningRevalidationLease,
    _motion_contract,
)
from fastsim.api.services import (
    ControlTargetDescriptor,
    ScopedControlService,
    ScopedControlSession,
    ScopedControlTargetService,
)
from fastsim.control import (
    ActuatorResource,
    BaseKinematicModel,
    ChunkAdmission,
    ChunkExecutionPolicy,
    ChunkResult,
    ChunkStatus,
    CommandSpaceId,
    CompletionPolicy,
    ControlChunk,
    ControlFrame,
    ControllerId,
    ControlProvenance,
    ControlSubmission,
    ControlTicketTimeoutError,
    ControlTrack,
    EmbeddedBaseJointBinding,
    InterpolationMode,
    PreemptionPolicy,
    ProjectionCapability,
    ProjectionCapabilityProvider,
    ResourceGroupId,
    UnsupportedControlError,
)
from fastsim.control._joint_limits import CAPTURED_START_LIMIT_TOLERANCE
from fastsim.plugins.errors import PluginServiceRevokedError
from fastsim.plugins.spi import PluginRuntimeContext
from fastsim.runtime import EntityId

from .values import (
    CaptureTarget,
    ControlResult,
    JointPath,
    PluginCapture,
    PluginCaptureView,
    PluginClientError,
    PluginControlStatus,
    PluginTargetView,
    RawControlResult,
    TrackResult,
)

_MAX_TARGETS = 16
_MAX_FRAMES_PER_TRACK = 4096
_MAX_TOTAL_FRAMES = 16384
_MAX_DURATION_S = 300.0
_MAX_EXPECTED_MOTION = 4096
_HEARTBEAT_PERIOD_S = 0.25
_CLEANUP_TIMEOUT_S = 5.0


def _timeout(value: float | None) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(float(value)) or float(value) <= 0.0:
        raise PluginClientError("INVALID_TIMEOUT", "timeout must be finite and positive") from None
    return float(value)


def _deadline(timeout: float | None) -> float | None:
    return None if timeout is None else time.monotonic() + timeout


def _remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    return max(1.0e-9, deadline - time.monotonic())


def _snapshot_sequence(value: object, label: str) -> tuple[object, ...]:
    if isinstance(value, (str, bytes, bytearray)):
        raise PluginClientError("INVALID_INPUT", f"{label} must be a sequence") from None
    try:
        return tuple(value)  # type: ignore[arg-type]
    except TypeError:
        raise PluginClientError("INVALID_INPUT", f"{label} must be a sequence") from None


def _choices(values: Sequence[str]) -> tuple[str, ...]:
    return tuple(sorted(set(values), key=str.encode))[:32]


class _CaptureProjectionCapabilities:
    """Projection capabilities resolved only from one immutable capture."""

    __slots__ = ("_capture",)

    def __init__(self, capture: _PluginCapture) -> None:
        self._capture = capture

    def resolve_projection(self, resource: ActuatorResource) -> ProjectionCapability:
        if not isinstance(resource, ActuatorResource):
            raise UnsupportedControlError("projection resource must be an ActuatorResource")
        descriptors = tuple(
            descriptor
            for descriptor in self._capture.view.planning.targets
            if (descriptor.entity_id, descriptor.resource_group) == (resource.entity_id.value, resource.group.value)
        )
        if len(descriptors) != 1:
            raise UnsupportedControlError("capture has no unique projection capability for this resource")
        descriptor = descriptors[0]
        embedded = descriptor.embedded_base_joints
        pose_spaces = tuple(
            space for space in descriptor.command_spaces if space.command_space_id == "base.path_point@1"
        )
        model_names: set[str] = set()
        for space in pose_spaces:
            model_names.update(space.required_semantics.get("projection_model", ()))
        bindings: tuple[EmbeddedBaseJointBinding, ...] = ()
        if embedded is not None:
            model_names.update(embedded.supported_models)
            bindings = (
                EmbeddedBaseJointBinding(
                    declaration_id=embedded.declaration_id,
                    physical_joint_names=embedded.physical_joint_names,
                    units=embedded.units,
                    controller=ControllerId(embedded.controller_id),
                ),
            )
        try:
            models = frozenset(BaseKinematicModel(name) for name in model_names)
        except ValueError as error:
            raise UnsupportedControlError("capture advertises an unknown base kinematic model") from error
        if not models:
            raise UnsupportedControlError("capture target does not advertise projection support")
        return ProjectionCapability(
            base_resource=resource,
            supported_models=models,
            supports_pose_path=bool(pose_spaces),
            embedded_base_joints=bindings,
        )


class _PluginCapture:
    __slots__ = ("_client", "_lease", "_lock", "_projection_capabilities", "_state", "_view")

    def __init__(self, client: PluginClient, lease: PlanningCaptureLease, view: PluginCaptureView) -> None:
        self._client = client
        self._lease = lease
        self._view = view
        self._state = "OPEN"
        self._lock = threading.Lock()
        self._projection_capabilities = _CaptureProjectionCapabilities(self)

    @property
    def view(self) -> PluginCaptureView:
        return self._view

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._state == "CLOSED"

    @property
    def expires_at_monotonic_ns(self) -> int:
        return self._lease.expires_at_monotonic_ns

    @property
    def projection_capabilities(self) -> ProjectionCapabilityProvider:
        return self._projection_capabilities

    async def resolve(
        self,
        ref: PlanningGeometryResourceRef,
        *,
        timeout: float | None = None,
    ) -> ResolvedGeometryResource:
        normalized = _timeout(timeout)
        with self._lock:
            if self._state == "CLOSED":
                raise PluginClientError("CAPTURE_CLOSED", "capture is closed") from None
            if self._state == "IN_USE":
                raise PluginClientError("CAPTURE_IN_USE", "capture is being consumed by control") from None
        try:
            return await self._lease.resolve_resource(ref, timeout=normalized)
        except PlanningCaptureError as error:
            code = "RESOLVE_TIMEOUT" if error.code == "CAPTURE_TIMEOUT" else error.code
            raise PluginClientError(code, error.message) from None

    async def resolve_many(
        self,
        refs: tuple[PlanningGeometryResourceRef, ...] | None = None,
        *,
        timeout: float | None = None,
    ) -> ResolvedGeometryResourceBatch:
        normalized = _timeout(timeout)
        with self._lock:
            if self._state == "CLOSED":
                raise PluginClientError("CAPTURE_CLOSED", "capture is closed") from None
            if self._state == "IN_USE":
                raise PluginClientError("CAPTURE_IN_USE", "capture is being consumed by control") from None
        try:
            return await self._lease.resolve_many(refs, timeout=normalized)
        except PlanningCaptureError as error:
            code = "RESOLVE_TIMEOUT" if error.code == "CAPTURE_TIMEOUT" else error.code
            raise PluginClientError(code, error.message) from None

    def _begin_control(self, client: PluginClient) -> PlanningCaptureLease:
        with self._lock:
            if client is not self._client:
                raise PluginClientError(
                    "FOREIGN_CAPTURE_SOURCE",
                    "capture source is not owned by this client session",
                ) from None
            if self._state == "CLOSED":
                raise PluginClientError("CAPTURE_CLOSED", "capture is closed") from None
            if self._state == "IN_USE":
                raise PluginClientError("CAPTURE_IN_USE", "capture is already in use") from None
            self._state = "IN_USE"
            return self._lease

    async def _finish_control(self) -> None:
        with self._lock:
            if self._state == "CLOSED":
                return
            self._state = "CLOSED"
        try:
            await self._lease.close()
        finally:
            self._client._discard_capture(self)

    async def _heartbeat(self) -> None:
        with self._lock:
            if self._state == "CLOSED":
                return
        await self._lease.heartbeat()

    async def close(self) -> None:
        with self._lock:
            if self._state == "IN_USE":
                raise PluginClientError("CAPTURE_IN_USE", "capture is being consumed by control") from None
            if self._state == "CLOSED":
                return
            self._state = "CLOSED"
        try:
            await self._lease.close()
        finally:
            self._client._discard_capture(self)

    async def __aenter__(self) -> _PluginCapture:
        if self.closed:
            raise PluginClientError("CAPTURE_CLOSED", "capture is closed") from None
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()


class PluginControlClient:
    """Physical-control facade; planners and task semantics remain in the plugin."""

    __slots__ = ("_client", "_physical_lock")

    def __init__(self, client: PluginClient) -> None:
        self._client = client
        self._physical_lock = asyncio.Lock()

    async def joints(
        self,
        path: Sequence[Sequence[float]],
        *,
        source: PluginCapture,
        dt: float,
        expected_motion_entities: Sequence[str] = (),
        motion_contract: PlanningMotionContract = "tree-planned",
        wait_until_settled: bool = False,
        timeout: float | None = None,
    ) -> ControlResult:
        if not isinstance(source, _PluginCapture):
            raise PluginClientError(
                "FOREIGN_CAPTURE_SOURCE",
                "capture source is not owned by this client session",
            ) from None
        target = source.view.single
        rows = _snapshot_sequence(path, "joint path")
        positions: list[tuple[float, ...]] = []
        for row in rows:
            values = _snapshot_sequence(row, "joint waypoint")
            positions.append(tuple(_number(item, "joint waypoint") for item in values))
        canonical = JointPath(target.actor, target.group, tuple(positions))
        return await self.joints_many(
            (canonical,),
            source=source,
            dt=dt,
            expected_motion_entities=expected_motion_entities,
            motion_contract=motion_contract,
            wait_until_settled=wait_until_settled,
            timeout=timeout,
        )

    async def joints_many(
        self,
        paths: Sequence[JointPath],
        *,
        source: PluginCapture,
        dt: float | None = None,
        expected_motion_entities: Sequence[str] = (),
        motion_contract: PlanningMotionContract = "tree-planned",
        wait_until_settled: bool = False,
        timeout: float | None = None,
    ) -> ControlResult:
        if type(wait_until_settled) is not bool:
            raise PluginClientError("INVALID_INPUT", "wait_until_settled must be boolean") from None
        normalized_timeout = _timeout(timeout)
        deadline = _deadline(normalized_timeout)
        if not isinstance(source, _PluginCapture):
            raise PluginClientError(
                "FOREIGN_CAPTURE_SOURCE",
                "capture source is not owned by this client session",
            ) from None
        canonical_paths = _normalize_paths(paths, source.view, dt)
        expected = _expected_motion(expected_motion_entities)
        # All pure local checks complete before the one-shot source is consumed.
        _validate_paths(canonical_paths, source.view)
        result_targets = {
            ActuatorResource(EntityId(target.entity_id), ResourceGroupId(target.group)): (
                target.actor,
                target.group,
            )
            for path in canonical_paths
            for target in (source.view.target(path.actor, path.group),)
        }
        return await self._execute(
            source,
            expected=expected,
            motion_contract=motion_contract,
            deadline=deadline,
            encode=lambda revalidation: self._client._encode_joint_chunk(
                canonical_paths,
                source.view,
                revalidation,
                wait_until_settled=wait_until_settled,
            ),
            result_targets=result_targets,
        )

    async def physical_tracks(
        self,
        tracks: Sequence[ControlTrack],
        *,
        source: PluginCapture,
        expected_motion_entities: Sequence[str] = (),
        motion_contract: PlanningMotionContract = "tree-planned",
        timeout: float | None = None,
    ) -> ControlResult:
        """Submit validated physical tracks while FastSim owns the Chunk envelope."""

        normalized_timeout = _timeout(timeout)
        deadline = _deadline(normalized_timeout)
        if not isinstance(source, _PluginCapture):
            raise PluginClientError(
                "FOREIGN_CAPTURE_SOURCE",
                "capture source is not owned by this client session",
            ) from None
        canonical_tracks = _normalize_physical_tracks(tracks)
        expected = _expected_motion(expected_motion_entities)
        # Authorization and every bounded pure validation happen before the
        # capture enters its one-shot IN_USE state.
        result_targets = _validate_physical_tracks(canonical_tracks, source.view)
        return await self._execute(
            source,
            expected=expected,
            motion_contract=motion_contract,
            deadline=deadline,
            encode=lambda revalidation: self._client._encode_physical_chunk(
                canonical_tracks,
                source.view,
                revalidation,
            ),
            result_targets=result_targets,
            admission_lock=self._physical_lock,
        )

    async def _execute(
        self,
        source: _PluginCapture,
        *,
        expected: tuple[str, ...],
        motion_contract: PlanningMotionContract,
        deadline: float | None,
        encode: Callable[[PlanningRevalidationLease], ControlChunk],
        result_targets: Mapping[ActuatorResource, tuple[str, str]],
        admission_lock: asyncio.Lock | None = None,
    ) -> ControlResult:
        """Run the shared revalidate/submit/wait/reconcile transaction."""

        self._client._require_active()
        try:
            _motion_contract(motion_contract)
        except ValueError as error:
            raise PluginClientError("INVALID_INPUT", str(error)) from None
        lock_acquired = False
        if admission_lock is not None:
            try:
                if deadline is None:
                    await admission_lock.acquire()
                else:
                    await asyncio.wait_for(admission_lock.acquire(), _remaining(deadline))
                lock_acquired = True
            except TimeoutError:
                # The source remains OPEN because no planning or authority
                # operation began while this call waited for admission order.
                return _control_timeout(None, None)
        try:
            lease = source._begin_control(self._client)
        except BaseException:
            if lock_acquired:
                assert admission_lock is not None
                admission_lock.release()
            raise
        revalidation: PlanningRevalidationLease | None = None
        session: ScopedControlSession | None = None
        submission: ControlSubmission | None = None
        admission: ChunkAdmission | None = None
        terminal: ChunkResult | None = None
        chunk: ControlChunk | None = None
        cleanup_delegated = False
        try:
            try:
                # Keep the legacy call shape for the strict default. Explicit
                # physical execution never falls back to an older service.
                contract_options = (
                    {} if motion_contract == "tree-planned"
                    else {"motion_contract": motion_contract}
                )
                revalidation = await lease.revalidate(
                    expected_motion_entities=expected,
                    timeout=_remaining(deadline),
                    **contract_options,
                )
            except PlanningCaptureError as error:
                if error.code == "CAPTURE_TIMEOUT":
                    return _control_timeout(None, None)
                return self._planning_failure(error)
            try:
                chunk = encode(revalidation)
            except Exception:
                return _empty_result(
                    PluginControlStatus.CONTROL_REJECTED,
                    "control chunk construction was rejected",
                    None,
                )
            try:
                session, submission = await self._client._session_submit(
                    chunk,
                    revalidation.submission,
                    timeout=_remaining(deadline),
                )
                admission = await submission.wait_admitted_async(_remaining(deadline))
                if lock_acquired:
                    assert admission_lock is not None
                    admission_lock.release()
                    lock_acquired = False
                terminal = await submission.wait_result_async(_remaining(deadline))
            except (TimeoutError, ControlTicketTimeoutError):
                if submission is not None:
                    assert session is not None
                    cleanup = self._client._retain_cleanup(
                        self._reconcile(
                            session,
                            submission,
                            source,
                            revalidation,
                            admission=admission,
                        )
                    )
                    cleanup_delegated = True
                    # Cancellation is a safety barrier, not merely eventual
                    # housekeeping.  Await the bounded reconciler so a timed
                    # out call cannot return while its Chunk is still able to
                    # reach a later authority tick.
                    with suppress(Exception):
                        await asyncio.shield(cleanup)
                return _control_timeout(chunk, admission)
            except PluginServiceRevokedError:
                return _empty_result(PluginControlStatus.SERVICE_REVOKED, "control service was revoked", chunk)
            except PluginClientError:
                # A failed session maintainer must remain an explicit client
                # failure, including when it fails during revalidation.
                raise
            except Exception:
                terminal = await _terminal_if_ready(submission)
                if submission is not None and terminal is None:
                    assert session is not None
                    cleanup = self._client._retain_cleanup(
                        self._reconcile(
                            session,
                            submission,
                            source,
                            revalidation,
                            admission=admission,
                        )
                    )
                    cleanup_delegated = True
                    with suppress(Exception):
                        await asyncio.shield(cleanup)
                    terminal = await _terminal_if_ready(submission)
                return _result_from_terminal(
                    chunk,
                    result_targets,
                    admission,
                    terminal,
                    fallback=PluginControlStatus.CONTROL_REJECTED,
                    message="control submission was rejected",
                )
            return _result_from_terminal(
                chunk,
                result_targets,
                admission,
                terminal,
                fallback=PluginControlStatus.CONTROL_FAILED,
                message="control execution finished",
            )
        except asyncio.CancelledError:
            if submission is not None:
                assert session is not None and revalidation is not None
                cleanup = self._client._retain_cleanup(
                    self._reconcile(
                        session,
                        submission,
                        source,
                        revalidation,
                        admission=admission,
                    )
                )
                cleanup_delegated = True
                with suppress(asyncio.CancelledError, Exception):
                    await asyncio.shield(cleanup)
            raise
        finally:
            if lock_acquired:
                assert admission_lock is not None
                admission_lock.release()
            if not cleanup_delegated:
                try:
                    if revalidation is not None:
                        await revalidation.close()
                finally:
                    await source._finish_control()

    def _planning_failure(self, error: PlanningCaptureError) -> ControlResult:
        status = {
            "CAPTURE_STALE": PluginControlStatus.CAPTURE_STALE,
            "CAPTURE_RESET": PluginControlStatus.RESET_DURING_PLAN,
            "CAPTURE_REVOKED": PluginControlStatus.SERVICE_REVOKED,
        }.get(error.code, PluginControlStatus.CONTROL_REJECTED)
        return _empty_result(status, error.message, None)

    async def _reconcile(
        self,
        session: ScopedControlSession,
        submission: ControlSubmission,
        source: _PluginCapture,
        revalidation: PlanningRevalidationLease,
        *,
        admission: ChunkAdmission | None,
    ) -> None:
        try:
            # The Chunk identity exists before admission completes.  Cancel by
            # that identity first: waiting for an admission result is neither
            # necessary nor safe because the wait itself may be the failure.
            cancelled = False
            if not submission.execution.done:
                with suppress(Exception):
                    cancellation = await session.cancel(submission.execution.chunk_id, _CLEANUP_TIMEOUT_S)
                    cancelled = await cancellation.async_result(_CLEANUP_TIMEOUT_S)
            if admission is None:
                with suppress(Exception):
                    admission = await submission.wait_admitted_async(_CLEANUP_TIMEOUT_S)
            # A cancellation request can legitimately race ahead of admission
            # and report that the Chunk is not present yet.  Once the admission
            # barrier has been observed (or its wait has returned an error),
            # retry by the same immutable Chunk identity before draining.
            if not cancelled and not submission.execution.done:
                with suppress(Exception):
                    cancellation = await session.cancel(submission.execution.chunk_id, _CLEANUP_TIMEOUT_S)
                    await cancellation.async_result(_CLEANUP_TIMEOUT_S)
            with suppress(Exception):
                await submission.wait_result_async(_CLEANUP_TIMEOUT_S)
        finally:
            try:
                await revalidation.close()
            finally:
                await source._finish_control()


class PluginClient:
    """Single beginner-facing entry point for coherent reads and joint control."""

    __slots__ = (
        "_captures",
        "_cleanup_failure",
        "_closed",
        "_context",
        "_control",
        "_control_service",
        "_counter",
        "_counter_lock",
        "_heartbeat_failure",
        "_heartbeat_task",
        "_planning_service",
        "_retained",
        "_session_lock",
        "_session_value",
        "_target_service",
    )

    def __init__(self, context: PluginRuntimeContext) -> None:
        if type(context) is not PluginRuntimeContext:
            raise TypeError("PluginClient requires an exact PluginRuntimeContext")
        planning = context.services.require(PLANNING_CAPTURE_SERVICE_KEY)
        control = context.services.require("control")
        targets = context.services.require("control.targets")
        if not isinstance(planning, PlanningCaptureService):
            raise TypeError("planning.capture service has an incompatible contract")
        if not isinstance(control, ScopedControlService):
            raise TypeError("control service has an incompatible contract")
        if not isinstance(targets, ScopedControlTargetService):
            raise TypeError("control.targets service has an incompatible contract")
        self._context = context
        self._planning_service = cast(PlanningCaptureService, planning)
        self._control_service = cast(ScopedControlService, control)
        self._target_service = cast(ScopedControlTargetService, targets)
        self._control = PluginControlClient(self)
        self._session_lock = asyncio.Lock()
        self._session_value: ScopedControlSession | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._heartbeat_failure: PluginClientError | None = None
        self._captures: set[_PluginCapture] = set()
        self._retained: set[asyncio.Task[None]] = set()
        self._cleanup_failure: PluginClientError | None = None
        self._counter = 0
        self._counter_lock = threading.Lock()
        self._closed = False

    @property
    def control(self) -> PluginControlClient:
        return self._control

    @property
    def closed(self) -> bool:
        return self._closed

    async def capture(
        self,
        actor: str | None = None,
        group: str | None = None,
        *,
        ee: str | None = None,
        geometry: bool | None = None,
        timeout: float | None = None,
    ) -> PluginCapture:
        self._require_active()
        descriptors = self._target_service.descriptors
        selected = _select_one(descriptors, actor, group)
        return await self.capture_many(
            (CaptureTarget(selected.binding_role, selected.resource_group, ee),),
            geometry=geometry,
            timeout=timeout,
        )

    async def capture_many(
        self,
        targets: Sequence[CaptureTarget],
        *,
        geometry: bool | None = None,
        timeout: float | None = None,
    ) -> PluginCapture:
        self._require_active()
        normalized_timeout = _timeout(timeout)
        deadline = _deadline(normalized_timeout)
        values = _snapshot_sequence(targets, "capture targets")
        if not values:
            raise PluginClientError("EMPTY_CAPTURE_TARGETS", "capture targets must not be empty") from None
        if len(values) > _MAX_TARGETS:
            raise PluginClientError("TOO_MANY_TARGETS", "capture targets exceed the limit of 16") from None
        if any(type(item) is not CaptureTarget for item in values):
            raise PluginClientError("INVALID_INPUT", "capture targets must be CaptureTarget values") from None
        canonical_targets = cast(tuple[CaptureTarget, ...], values)
        keys = tuple((item.actor, item.group) for item in canonical_targets)
        if len(set(keys)) != len(keys):
            raise PluginClientError("DUPLICATE_CAPTURE_TARGET", "capture target is duplicated") from None
        descriptors = tuple(
            _select_exact(self._target_service.descriptors, item.actor, item.group) for item in canonical_targets
        )
        session = await self._session(_remaining(deadline))
        try:
            lease = await self._planning_service.capture(
                session_id=session.session_id,
                geometry=geometry,
                timeout=_remaining(deadline),
            )
        except PlanningCaptureError as error:
            raise PluginClientError(error.code, error.message) from None
        try:
            projected = tuple(
                _project_target(lease.view, descriptor, selector.ee)
                for selector, descriptor in zip(canonical_targets, descriptors, strict=True)
            )
            ordered = tuple(
                sorted(
                    projected,
                    key=lambda item: (
                        item.entity_id.encode("utf-8"),
                        item.group.encode("utf-8"),
                        item.controller_id.encode("utf-8"),
                    ),
                )
            )
            wrapper = _PluginCapture(
                self,
                lease,
                PluginCaptureView("fastsim-plugin-capture/1", lease.view, ordered),
            )
            self._captures.add(wrapper)
            return wrapper
        except BaseException:
            await lease.close()
            raise

    def _require_active(self) -> None:
        if self._closed:
            raise PluginClientError("SERVICE_REVOKED", "plugin client is closed") from None
        if self._heartbeat_failure is not None:
            failure = self._heartbeat_failure
            raise PluginClientError(failure.code, failure.message) from None

    async def _session(self, timeout: float | None = None) -> ScopedControlSession:
        self._require_active()
        async with self._session_lock:
            self._require_active()
            if self._session_value is not None and self._session_value.closed:
                self._heartbeat_failure = PluginClientError("HEARTBEAT_FAILED", "owned control session is closed")
                self._require_active()
            if self._session_value is None:
                try:
                    opened = await self._control_service.open_session(timeout)
                except PluginServiceRevokedError:
                    raise PluginClientError("SERVICE_REVOKED", "control service was revoked") from None
                try:
                    self._require_active()
                except PluginClientError:
                    with suppress(Exception):
                        await opened.close(_CLEANUP_TIMEOUT_S)
                    raise
                self._session_value = opened
                self._heartbeat_task = asyncio.create_task(
                    self._heartbeat_loop(),
                    name=f"fastsim-plugin-heartbeat:{self._context.binding.instance}",
                )
            return self._session_value

    async def _session_submit(
        self,
        chunk: ControlChunk,
        planning_submission: object | None,
        *,
        timeout: float | None,
    ) -> tuple[ScopedControlSession, ControlSubmission]:
        session = await self._session(timeout)
        if timeout is None:
            submission = await session.submit(chunk, planning_submission=planning_submission)
            return session, submission
        submission = await asyncio.wait_for(
            session.submit(chunk, planning_submission=planning_submission),
            timeout,
        )
        return session, submission

    async def _heartbeat_loop(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(_HEARTBEAT_PERIOD_S)
                session = self._session_value
                if session is not None:
                    if session.closed:
                        raise PluginClientError("HEARTBEAT_FAILED", "owned control session is closed")
                    # Maintenance follows authority liveness and shutdown.
                    # The bounded cleanup budget is not a heartbeat deadline.
                    ticket = await session.heartbeat()
                    await ticket.async_result()
                captures = tuple(self._captures)
                for capture in captures:
                    with suppress(Exception):
                        await capture._heartbeat()
        except asyncio.CancelledError:
            raise
        except PluginServiceRevokedError:
            self._heartbeat_failure = PluginClientError("SERVICE_REVOKED", "control service was revoked")
        except Exception as error:
            self._heartbeat_failure = PluginClientError(
                "HEARTBEAT_FAILED",
                f"control session heartbeat failed: {_exception_type_name(error)}",
            )

    def _next_counter(self) -> int:
        with self._counter_lock:
            self._counter += 1
            return self._counter

    def _encode_joint_chunk(
        self,
        paths: tuple[JointPath, ...],
        source: PluginCaptureView,
        revalidation: PlanningRevalidationLease,
        *,
        wait_until_settled: bool = False,
    ) -> ControlChunk:
        counter = self._next_counter()
        path_by_key = {(path.actor, path.group): path for path in paths}
        tracks: list[ControlTrack] = []
        for target in source.targets:
            path = path_by_key.get((target.actor, target.group))
            if path is None:
                continue
            assert path.times_s is not None
            ordinal = len(tracks)
            frames = tuple(
                ControlFrame(
                    time_from_start_s=frame_time,
                    axes=target.joint_ids,
                    values=values,
                    units=target.position_units,
                )
                for frame_time, values in zip(path.times_s, path.positions, strict=True)
            )
            tracks.append(
                ControlTrack(
                    track_id=f"easy-track-{counter:08d}-{ordinal:02d}",
                    resource=ActuatorResource(EntityId(target.entity_id), ResourceGroupId(target.group)),
                    controller=ControllerId(target.controller_id),
                    command_space=CommandSpaceId(target.command_space_id),
                    frames=frames,
                    interpolation=InterpolationMode.LINEAR,
                    semantics={
                        "schema_version": "fastsim-plugin-joint-path/1",
                        "target_ordinal": ordinal,
                    },
                )
            )
        return self._encode_tracks_chunk(
            tuple(tracks),
            source,
            revalidation,
            counter=counter,
            schema_version="fastsim-plugin-joint-path/1",
            execution=(
                ChunkExecutionPolicy(completion=CompletionPolicy.CONTROLLER_DONE) if wait_until_settled else None
            ),
        )

    def _encode_physical_chunk(
        self,
        tracks: tuple[ControlTrack, ...],
        source: PluginCaptureView,
        revalidation: PlanningRevalidationLease,
    ) -> ControlChunk:
        counter = self._next_counter()
        return self._encode_tracks_chunk(
            tracks,
            source,
            revalidation,
            counter=counter,
            schema_version="fastsim-plugin-physical-tracks/1",
            execution=ChunkExecutionPolicy(preemption=PreemptionPolicy.DENY),
        )

    # Retained for internal tamper tests that exercise the planning-submission
    # seal directly. Public plugins never receive this chunk encoder.
    def _encode_chunk(
        self,
        paths: tuple[JointPath, ...],
        source: PluginCaptureView,
        revalidation: PlanningRevalidationLease,
    ) -> ControlChunk:
        return self._encode_joint_chunk(paths, source, revalidation)

    def _encode_tracks_chunk(
        self,
        tracks: tuple[ControlTrack, ...],
        source: PluginCaptureView,
        revalidation: PlanningRevalidationLease,
        *,
        counter: int,
        schema_version: str,
        execution: ChunkExecutionPolicy | None = None,
    ) -> ControlChunk:
        return ControlChunk(
            run_id=source.planning.run_id,
            chunk_id=f"easy-chunk-{counter:08d}",
            session_id=source.planning.session_id,
            generation=source.planning.generation,
            dependency=revalidation.result.dependency,
            observation=revalidation.result.validated_observation_ref,
            tracks=tracks,
            execution=ChunkExecutionPolicy() if execution is None else execution,
            provenance=ControlProvenance(
                producer=self._context.binding.plugin_id,
                producer_version=self._context.binding.plugin_version,
                trace_id=f"easy-trace-{counter:08d}",
                details={
                    "fastsim.easy_schema": schema_version,
                    "fastsim.planning_dependency": revalidation.provenance_details,
                },
            ),
        )

    def _retain_cleanup(self, coroutine) -> asyncio.Task[None]:
        task = asyncio.create_task(coroutine, name=f"fastsim-plugin-cleanup:{self._context.binding.instance}")
        self._retained.add(task)
        task.add_done_callback(self._cleanup_done)
        return task

    def _cleanup_done(self, task: asyncio.Task[None]) -> None:
        self._retained.discard(task)
        self._inspect_cleanup_task(task)

    def _inspect_cleanup_task(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        try:
            error = task.exception()
        except BaseException as inspection_error:
            error = inspection_error
        if error is not None and self._cleanup_failure is None:
            self._cleanup_failure = PluginClientError(
                "CLEANUP_FAILED",
                f"background control reconciliation failed: {_exception_type_name(error)}",
            )

    def _discard_capture(self, capture: _PluginCapture) -> None:
        self._captures.discard(capture)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        heartbeat, self._heartbeat_task = self._heartbeat_task, None
        if heartbeat is not None:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await heartbeat
        for capture in tuple(self._captures):
            with suppress(PluginClientError):
                await capture.close()
        retained = tuple(self._retained)
        if retained:
            done, pending = await asyncio.wait(retained, timeout=_CLEANUP_TIMEOUT_S)
            for task in done:
                self._inspect_cleanup_task(task)
            if pending and self._cleanup_failure is None:
                self._cleanup_failure = PluginClientError(
                    "CLEANUP_FAILED",
                    "background control reconciliation exceeded its cleanup timeout",
                )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
                for task in pending:
                    self._inspect_cleanup_task(task)
        session, self._session_value = self._session_value, None
        if session is not None and not session.closed:
            with suppress(Exception):
                await session.close(_CLEANUP_TIMEOUT_S)
        self._captures.clear()
        self._retained.clear()
        if self._cleanup_failure is not None:
            raise self._cleanup_failure from None

    async def __aenter__(self) -> PluginClient:
        self._require_active()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()


def _number(value: object, label: str) -> float:
    if type(value) not in (int, float):
        raise PluginClientError("NONFINITE_WAYPOINT", f"{label} must contain finite numbers") from None
    number = float(cast(int | float, value))
    if not math.isfinite(number):
        raise PluginClientError("NONFINITE_WAYPOINT", f"{label} must contain finite numbers") from None
    return number


def _exception_type_name(error: BaseException) -> str:
    try:
        name = type.__getattribute__(type(error), "__name__")
    except BaseException:
        return "Exception"
    return name if type(name) is str and name else "Exception"


def _select_one(descriptors, actor: str | None, group: str | None):
    candidates = tuple(descriptors)
    actors = _choices(tuple(item.binding_role for item in candidates))
    if actor is None:
        if not actors:
            raise PluginClientError("NO_ACTOR", "no authorized actor is available") from None
        if len(actors) != 1:
            raise PluginClientError("AMBIGUOUS_ACTOR", "actor must be specified", choices=actors) from None
        actor = actors[0]
    actor_candidates = tuple(item for item in candidates if item.binding_role == actor)
    if not actor_candidates:
        raise PluginClientError("NO_ACTOR", "requested actor is not authorized", choices=actors) from None
    groups = _choices(tuple(item.resource_group for item in actor_candidates))
    if group is None:
        if not groups:
            raise PluginClientError("NO_RESOURCE_GROUP", "actor has no authorized resource group") from None
        if len(groups) != 1:
            raise PluginClientError(
                "AMBIGUOUS_RESOURCE_GROUP",
                "resource group must be specified",
                choices=groups,
            ) from None
        group = groups[0]
    return _select_exact(actor_candidates, actor, group)


def _select_exact(descriptors, actor: str, group: str):
    candidates = tuple(item for item in descriptors if (item.binding_role, item.resource_group) == (actor, group))
    if len(candidates) != 1:
        groups = _choices(tuple(item.resource_group for item in descriptors if item.binding_role == actor))
        raise PluginClientError(
            "NO_RESOURCE_GROUP" if not candidates else "AMBIGUOUS_RESOURCE_GROUP",
            "requested actor/resource group is not uniquely authorized",
            choices=groups,
        ) from None
    return candidates[0]


def _project_target(planning, descriptor, ee: str | None) -> PluginTargetView:
    spaces = tuple(item for item in descriptor.command_spaces if item.command_space_id == "joint.position@1")
    if not spaces:
        raise PluginClientError("NO_JOINT_POSITION_SPACE", "target has no joint.position@1 capability") from None
    if len(spaces) != 1:
        raise PluginClientError(
            "AMBIGUOUS_JOINT_POSITION_SPACE",
            "target joint position capability is ambiguous",
        ) from None
    space = spaces[0]
    controllers = tuple(
        item.controller_id
        for item in descriptor.controller_executions
        if item.controller_id in space.controller_ids and "hold" in item.terminal_policies
    )
    if not controllers:
        raise PluginClientError("NO_CONTROLLER", "target has no safe joint position controller") from None
    if len(controllers) != 1:
        raise PluginClientError("AMBIGUOUS_CONTROLLER", "target has multiple safe joint position controllers") from None
    state_matches = tuple(
        item for item in planning.scene_state.articulation_states if item.entity_id == descriptor.entity_id
    )
    articulation_matches = tuple(
        item for item in planning.scene_catalog.articulations if item.entity_id == descriptor.entity_id
    )
    if len(state_matches) != 1 or len(articulation_matches) != 1:
        raise PluginClientError("NO_JOINT_POSITION_SPACE", "target has no coherent articulation state") from None
    state = state_matches[0]
    articulation = articulation_matches[0]
    state_index = {joint_id: index for index, joint_id in enumerate(state.joint_ids)}
    joint_by_id = {joint.joint_id: joint for joint in articulation.joints}
    joint_ids = tuple(axis.name for axis in space.axes)
    authored_name_counts = Counter(joint.authored_name for joint in articulation.joints)
    joint_by_authored_name = {joint.authored_name: joint for joint in articulation.joints}
    selected_joints = []
    for joint_name in joint_ids:
        by_id = joint_by_id.get(joint_name)
        by_authored_name = joint_by_authored_name.get(joint_name) if authored_name_counts[joint_name] == 1 else None
        if by_id is not None and by_authored_name is not None and by_id.joint_id != by_authored_name.joint_id:
            raise PluginClientError(
                "NO_JOINT_POSITION_SPACE",
                "target axis is ambiguous between articulation joint ID and authored name",
            ) from None
        selected = by_id if by_id is not None else by_authored_name
        if selected is None:
            raise PluginClientError(
                "NO_JOINT_POSITION_SPACE",
                "target axis does not map to an articulation joint",
            ) from None
        selected_joints.append(selected)
    joints = tuple(selected_joints)
    if len({joint.joint_id for joint in joints}) != len(joints):
        raise PluginClientError(
            "NO_JOINT_POSITION_SPACE",
            "target axes alias the same articulation joint",
        ) from None
    if any(joint.joint_id not in state_index for joint in joints):
        raise PluginClientError(
            "NO_JOINT_POSITION_SPACE",
            "target authored joints do not close to articulation state",
        ) from None
    indices = tuple(state_index[joint.joint_id] for joint in joints)
    position_units = tuple(state.position_units[index] for index in indices)
    if any(unit not in axis.units for unit, axis in zip(position_units, space.axes, strict=True)):
        raise PluginClientError("NO_JOINT_POSITION_SPACE", "target state units differ from its capability") from None
    ee_frame_id = None
    world_T_ee = None
    if ee is not None:
        frames = tuple(
            item
            for item in planning.frame_catalog.frames
            if item.owner_entity_id == descriptor.entity_id
            and item.kind in {FrameKind.EE, FrameKind.TOOL, FrameKind.REFERENCE}
            and item.name == ee
        )
        if not frames:
            raise PluginClientError("NO_EE_FRAME", "requested EE frame does not exist") from None
        if len(frames) != 1:
            raise PluginClientError("AMBIGUOUS_EE_FRAME", "requested EE frame is ambiguous") from None
        ee_frame_id = frames[0].frame_id
        worlds = tuple(item.frame_id for item in planning.frame_catalog.frames if item.kind is FrameKind.WORLD)
        transforms = tuple(
            item
            for item in planning.frame_transforms
            if item.target_frame in worlds and item.source_frame == ee_frame_id
        )
        if not transforms:
            raise PluginClientError("NO_EE_FRAME", "requested EE transform is unavailable") from None
        if len(transforms) != 1:
            raise PluginClientError("AMBIGUOUS_EE_FRAME", "requested EE transform is ambiguous") from None
        world_T_ee = transforms[0]
    return PluginTargetView(
        actor=descriptor.binding_role,
        entity_id=descriptor.entity_id,
        group=descriptor.resource_group,
        controller_id=controllers[0],
        command_space_id="joint.position@1",
        joint_ids=joint_ids,
        positions=tuple(state.positions[index] for index in indices),
        velocities=tuple(state.velocities[index] for index in indices),
        position_units=cast(tuple, position_units),
        velocity_units=cast(tuple, tuple(state.velocity_units[index] for index in indices)),
        lower_limits=tuple(joint.lower for joint in joints),
        upper_limits=tuple(joint.upper for joint in joints),
        ee_frame_id=ee_frame_id,
        world_T_ee=world_T_ee,
        descriptor=descriptor,
    )


def _normalize_paths(paths: Sequence[JointPath], source: PluginCaptureView, dt: float | None) -> tuple[JointPath, ...]:
    values = _snapshot_sequence(paths, "joint paths")
    if not values:
        raise PluginClientError("EMPTY_PATHS", "joint paths must not be empty") from None
    if len(values) > _MAX_TARGETS:
        raise PluginClientError("TOO_MANY_PATHS", "joint paths exceed the limit of 16") from None
    if any(type(item) is not JointPath for item in values):
        raise PluginClientError("INVALID_INPUT", "joint paths must be JointPath values") from None
    paths_value = cast(tuple[JointPath, ...], values)
    keys = tuple((item.actor, item.group) for item in paths_value)
    if len(set(keys)) != len(keys):
        raise PluginClientError("DUPLICATE_PATH_TARGET", "joint path target is duplicated") from None
    if dt is not None:
        if type(dt) not in (int, float) or not math.isfinite(float(dt)) or float(dt) <= 0.0:
            raise PluginClientError("INVALID_DT", "dt must be finite and positive") from None
        if any(item.times_s is not None for item in paths_value):
            raise PluginClientError("TIMELINE_MISMATCH", "times_s cannot be combined with dt") from None
        counts = {len(item.positions) for item in paths_value}
        if len(counts) != 1:
            raise PluginClientError("TIMELINE_MISMATCH", "all paths must share one timeline") from None
        count = next(iter(counts))
        timeline = tuple(index * float(dt) for index in range(count))
        normalized = tuple(JointPath(item.actor, item.group, item.positions, timeline) for item in paths_value)
    else:
        if any(item.times_s is None for item in paths_value):
            raise PluginClientError("TIMELINE_MISMATCH", "every path requires times_s when dt is omitted") from None
        timeline = cast(tuple[float, ...], paths_value[0].times_s)
        if timeline[0] != 0.0 or any(current <= previous for previous, current in pairwise(timeline)):
            raise PluginClientError("TIMELINE_MISMATCH", "timeline must begin at zero and increase strictly") from None
        if any(item.times_s != timeline for item in paths_value):
            raise PluginClientError("TIMELINE_MISMATCH", "all paths must share one exact timeline") from None
        normalized = paths_value
    if timeline[-1] > _MAX_DURATION_S:
        raise PluginClientError("TIMELINE_MISMATCH", "joint path duration exceeds 300 seconds") from None
    order = {(item.actor, item.group): index for index, item in enumerate(source.targets)}
    if any(key not in order for key in keys):
        raise PluginClientError("TARGET_NOT_IN_SOURCE", "joint path target is not present in the capture") from None
    return tuple(sorted(normalized, key=lambda item: order[(item.actor, item.group)]))


def _expected_motion(values: Sequence[str]) -> tuple[str, ...]:
    snapshot = _snapshot_sequence(values, "expected motion entities")
    if len(snapshot) > _MAX_EXPECTED_MOTION or any(type(item) is not str or not item for item in snapshot):
        raise PluginClientError("INVALID_INPUT", "expected_motion_entities is invalid") from None
    if len(set(snapshot)) != len(snapshot):
        raise PluginClientError(
            "DUPLICATE_EXPECTED_MOTION_ENTITY",
            "expected_motion_entities contains a duplicate entity",
        ) from None
    return cast(tuple[str, ...], tuple(sorted(snapshot, key=str.encode)))


def _validate_paths(paths: tuple[JointPath, ...], source: PluginCaptureView) -> None:
    total = sum(len(path.positions) for path in paths)
    if total > _MAX_TOTAL_FRAMES or any(len(path.positions) > _MAX_FRAMES_PER_TRACK for path in paths):
        raise PluginClientError("TOO_MANY_PATHS", "joint paths exceed the frame limit") from None
    resources: set[tuple[str, str]] = set()
    for path in paths:
        target = source.target(path.actor, path.group)
        resource = (target.entity_id, target.group)
        if resource in resources:
            raise PluginClientError("AXIS_OVERLAP", "joint paths overlap one physical resource") from None
        resources.add(resource)
        for waypoint_index, waypoint in enumerate(path.positions):
            if len(waypoint) != len(target.joint_ids):
                raise PluginClientError(
                    "WAYPOINT_SHAPE_MISMATCH",
                    "waypoint width does not match the target physical joints",
                ) from None
            captured_start = waypoint_index == 0 and waypoint == target.positions
            for joint_index, (value, lower, upper, unit) in enumerate(zip(
                waypoint,
                target.lower_limits,
                target.upper_limits,
                target.position_units,
                strict=True,
            )):
                if not math.isfinite(value):
                    raise PluginClientError("NONFINITE_WAYPOINT", "waypoint contains a non-finite value") from None
                if lower is not None and (value < lower or value > cast(float, upper)):
                    tolerance = CAPTURED_START_LIMIT_TOLERANCE[unit]
                    if captured_start and lower - tolerance <= value <= cast(float, upper) + tolerance:
                        continue
                    raise PluginClientError(
                        "LIMIT_EXCEEDED",
                        "waypoint exceeds a physical joint limit: "
                        f"waypoint={waypoint_index}, joint={target.joint_ids[joint_index]!r}, "
                        f"value={value!r}, lower={lower!r}, upper={upper!r}, unit={unit!r}",
                    ) from None


def _normalize_physical_tracks(tracks: Sequence[ControlTrack]) -> tuple[ControlTrack, ...]:
    values = _snapshot_sequence(tracks, "physical tracks")
    if not values:
        raise PluginClientError("EMPTY_TRACKS", "physical tracks must not be empty") from None
    if len(values) > _MAX_TARGETS:
        raise PluginClientError("TOO_MANY_TRACKS", "physical tracks exceed the limit of 16") from None
    if any(type(item) is not ControlTrack for item in values):
        raise PluginClientError("INVALID_INPUT", "physical tracks must be exact ControlTrack values") from None
    return cast(tuple[ControlTrack, ...], values)


def _validate_physical_tracks(
    tracks: tuple[ControlTrack, ...],
    source: PluginCaptureView,
) -> Mapping[ActuatorResource, tuple[str, str]]:
    track_ids = tuple(track.track_id for track in tracks)
    if len(set(track_ids)) != len(track_ids):
        raise PluginClientError("DUPLICATE_TRACK_ID", "physical track IDs must be unique") from None
    resources = tuple(track.resource for track in tracks)
    if len(set(resources)) != len(resources):
        raise PluginClientError("RESOURCE_OVERLAP", "physical tracks overlap one actuator resource") from None
    total_frames = sum(len(track.frames) for track in tracks)
    if total_frames > _MAX_TOTAL_FRAMES or any(len(track.frames) > _MAX_FRAMES_PER_TRACK for track in tracks):
        raise PluginClientError("TOO_MANY_TRACKS", "physical tracks exceed the frame limit") from None
    if any(track.duration_s > _MAX_DURATION_S for track in tracks):
        raise PluginClientError("TIMELINE_MISMATCH", "physical track duration exceeds 300 seconds") from None

    result_targets: dict[ActuatorResource, tuple[str, str]] = {}
    for track in tracks:
        descriptors = tuple(
            descriptor
            for descriptor in source.planning.targets
            if (descriptor.entity_id, descriptor.resource_group)
            == (track.resource.entity_id.value, track.resource.group.value)
        )
        if not descriptors:
            raise PluginClientError(
                "TARGET_NOT_IN_SOURCE",
                "physical track resource is not authorized by the capture",
            ) from None
        if len(descriptors) != 1:
            raise PluginClientError(
                "AMBIGUOUS_RESOURCE_TARGET",
                "physical track resource maps to more than one authorized target",
            ) from None
        descriptor = descriptors[0]
        _validate_physical_track_descriptor(track, descriptor)
        result_targets[track.resource] = (descriptor.binding_role, descriptor.resource_group)
    return result_targets


def _validate_physical_track_descriptor(track: ControlTrack, descriptor: ControlTargetDescriptor) -> None:
    controller_id = track.controller.value
    command_space_id = track.command_space.value
    executions = tuple(item for item in descriptor.controller_executions if item.controller_id == controller_id)
    if len(executions) != 1 or "hold" not in executions[0].terminal_policies:
        raise PluginClientError(
            "CONTROLLER_NOT_AUTHORIZED",
            "physical track controller is not authorized for hold execution",
        ) from None
    spaces = tuple(item for item in descriptor.command_spaces if item.command_space_id == command_space_id)
    if len(spaces) != 1:
        raise PluginClientError(
            "COMMAND_SPACE_NOT_AUTHORIZED",
            "physical track command space is not authorized",
        ) from None
    space = spaces[0]
    if controller_id not in space.controller_ids:
        raise PluginClientError(
            "CONTROLLER_NOT_AUTHORIZED",
            "physical track controller is incompatible with its command space",
        ) from None

    sample = track.frames[0]
    advertised_axes = tuple(axis.name for axis in space.axes)
    if sample.axes != advertised_axes:
        raise PluginClientError(
            "AXIS_MISMATCH",
            "physical track axes differ from the authorized physical axes",
        ) from None
    if any(unit not in axis.units for unit, axis in zip(sample.units, space.axes, strict=True)):
        raise PluginClientError(
            "UNIT_MISMATCH",
            "physical track units differ from the authorized physical units",
        ) from None
    if space.unit_rule == "uniform" and len(set(sample.units)) != 1:
        raise PluginClientError(
            "UNIT_MISMATCH",
            "physical track command space requires one uniform unit",
        ) from None

    frame = sample.frame
    if space.frame_requirement == "required" and frame is None:
        raise PluginClientError("FRAME_MISMATCH", "physical track requires an explicit frame") from None
    if space.frame_requirement == "forbidden" and frame is not None:
        raise PluginClientError("FRAME_MISMATCH", "physical track forbids a coordinate frame") from None
    if frame is not None and (space.allowed_frames is None or frame not in space.allowed_frames):
        raise PluginClientError(
            "FRAME_MISMATCH",
            "physical track frame is outside the authorized frame set",
        ) from None
    if track.interpolation is InterpolationMode.LINEAR and not space.supports_linear:
        raise PluginClientError(
            "INTERPOLATION_UNSUPPORTED",
            "physical track interpolation is not authorized",
        ) from None
    for key, choices in space.required_semantics.items():
        if track.semantics.get(key) not in choices:
            raise PluginClientError(
                "SEMANTICS_MISMATCH",
                f"physical track semantics.{key} is not authorized",
            ) from None
    _validate_projection_claim(track, descriptor)


def _validate_projection_claim(track: ControlTrack, descriptor: ControlTargetDescriptor) -> None:
    projection_keys = frozenset({"manifest_declaration", "projection_model", "source_axes"})
    claimed = projection_keys.intersection(track.semantics)
    if not claimed:
        return
    # A pose-path projection is governed by its explicitly advertised command
    # space. Embedded SE(2) projections arrive as physical joint trajectories
    # and require the exact declaration frozen into this capture.
    if track.command_space.value != "joint.trajectory_point@1":
        return
    embedded = descriptor.embedded_base_joints
    if claimed != projection_keys or embedded is None:
        raise PluginClientError(
            "PROJECTION_NOT_AUTHORIZED",
            "embedded projection is not declared by the captured target manifest",
        ) from None
    if (
        type(track.semantics["manifest_declaration"]) is not str
        or track.semantics["manifest_declaration"] != embedded.declaration_id
        or type(track.semantics["projection_model"]) is not str
        or track.semantics["projection_model"] not in embedded.supported_models
        or track.controller.value != embedded.controller_id
        or track.frames[0].axes != embedded.physical_joint_names
        or track.frames[0].units != embedded.units
    ):
        raise PluginClientError(
            "PROJECTION_NOT_AUTHORIZED",
            "embedded projection differs from the captured target manifest",
        ) from None
    source_axes = track.semantics["source_axes"]
    if (
        type(source_axes) is not tuple
        or len(source_axes) != 3
        or len(set(source_axes)) != 3
        or any(type(axis) is not str for axis in source_axes)
    ):
        raise PluginClientError(
            "PROJECTION_NOT_AUTHORIZED",
            "embedded projection source axes are malformed",
        ) from None


def _control_timeout(chunk: ControlChunk | None, admission: ChunkAdmission | None) -> ControlResult:
    return ControlResult(
        ok=False,
        status=PluginControlStatus.CONTROL_TIMEOUT,
        message="control operation exceeded the caller timeout",
        chunk_id=None if chunk is None else chunk.chunk_id,
        track_results=(),
        raw=RawControlResult("fastsim-plugin-control-raw/1", admission, None),
    )


def _empty_result(
    status: PluginControlStatus,
    message: str,
    chunk: ControlChunk | None,
) -> ControlResult:
    return ControlResult(
        ok=status is PluginControlStatus.SUCCEEDED,
        status=status,
        message=message,
        chunk_id=None if chunk is None else chunk.chunk_id,
        track_results=(),
        raw=RawControlResult("fastsim-plugin-control-raw/1", None, None),
    )


async def _terminal_if_ready(submission: ControlSubmission | None) -> ChunkResult | None:
    if submission is None or not submission.execution.done:
        return None
    with suppress(Exception):
        return await submission.wait_result_async(0.001)
    return None


def _result_from_terminal(
    chunk: ControlChunk,
    result_targets: Mapping[ActuatorResource, tuple[str, str]],
    admission: ChunkAdmission | None,
    terminal: ChunkResult | None,
    *,
    fallback: PluginControlStatus,
    message: str,
) -> ControlResult:
    status = (
        fallback
        if terminal is None
        else {
            ChunkStatus.SUCCEEDED: PluginControlStatus.SUCCEEDED,
            ChunkStatus.CANCELLED: PluginControlStatus.CONTROL_CANCELLED,
            ChunkStatus.PREEMPTED: PluginControlStatus.CONTROL_PREEMPTED,
            ChunkStatus.EXPIRED: PluginControlStatus.CONTROL_EXPIRED,
            ChunkStatus.REJECTED: PluginControlStatus.CONTROL_REJECTED,
            ChunkStatus.FAILED: PluginControlStatus.CONTROL_FAILED,
            ChunkStatus.GENERATION_CHANGED: PluginControlStatus.RESET_DURING_PLAN,
            ChunkStatus.WORLD_CHANGED: PluginControlStatus.CAPTURE_STALE,
        }[terminal.status]
    )
    target_by_track = {track.track_id: result_targets[track.resource] for track in chunk.tracks}
    track_results: tuple[TrackResult, ...] = ()
    if terminal is not None:
        by_id = {item.track_id: item for item in terminal.track_results}
        projected: list[TrackResult] = []
        for track in chunk.tracks:
            raw = by_id[track.track_id]
            actor, group = target_by_track[track.track_id]
            projected.append(
                TrackResult(
                    actor=actor,
                    group=group,
                    track_id=track.track_id,
                    planned_frames=raw.planned_frames,
                    applied_frames=raw.applied_frames,
                    applied_batches=raw.applied_batches,
                    final_frame_index=raw.final_frame_index,
                )
            )
        track_results = tuple(projected)
    terminal_message = message
    if terminal is not None:
        terminal_message = (
            "control succeeded"
            if terminal.status is ChunkStatus.SUCCEEDED
            else (f"control finished with {terminal.status.value}: {terminal.reason_code}")
        )
    return ControlResult(
        ok=status is PluginControlStatus.SUCCEEDED,
        status=status,
        message=terminal_message,
        chunk_id=chunk.chunk_id,
        track_results=track_results,
        raw=RawControlResult("fastsim-plugin-control-raw/1", admission, terminal),
    )


__all__ = ("PluginClient", "PluginControlClient")
