"""Composition-root broker for capability-limited plugin services."""

from __future__ import annotations

import asyncio
import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, Protocol, cast

from fastsim._visualization_contract import (
    VISUALIZATION_SERVICE_ID,
    VISUALIZATION_SERVICE_KEY,
    VisualizationClearResult,
    VisualizationEventRecord,
    VisualizationMetricRecord,
    VisualizationPrimitive,
    VisualizationPublishResult,
    VisualizationService,
    VisualizationSnapshot,
)
from fastsim.api.artifacts import ARTIFACT_READ_SERVICE_ID
from fastsim.api.authority import ApplicationAuthority, normalize_application_authority
from fastsim.api.checkpoint import (
    CHECKPOINT_SERVICE_ID,
    CHECKPOINT_SERVICE_KEY,
    CheckpointHandle,
    CheckpointRestoreResult,
    CheckpointService,
)
from fastsim.api.output import RUN_OUTPUT_SERVICE_ID, RUN_OUTPUT_SERVICE_KEY
from fastsim.api.planning import PLANNING_CAPTURE_SERVICE_ID, PLANNING_CAPTURE_SERVICE_KEY
from fastsim.api.recording import (
    CONTROL_AUDIT_SERVICE_ID,
    CONTROL_AUDIT_SERVICE_KEY,
    EVENT_SUBSCRIBE_SERVICE_KEY,
    RUN_LIFECYCLE_SERVICE_KEY,
    RUN_MANIFEST_SERVICE_KEY,
)
from fastsim.api.scenario import (
    SCENARIO_READ_SERVICE_ID,
    SCENARIO_READ_SERVICE_KEY,
    ScenarioComponentSelection,
    ScenarioIdentity,
    ScenarioReadError,
    ScenarioReadErrorCode,
    ScenarioSection,
)
from fastsim.api.services import (
    CONTROL_SERVICE_ID,
    CONTROL_TARGET_SERVICE_ID,
    EVENT_PUBLISH_SERVICE_ID,
    OBSERVATION_SERVICE_ID,
    RUN_INFO_SERVICE_ID,
    ControlAxisDescriptor,
    ControlCommandSpaceDescriptor,
    ControlControllerExecutionDescriptor,
    ControlEmbeddedBaseJointDescriptor,
    ControlTargetDescriptor,
    PublishedPluginEvent,
    RunInfoSnapshot,
)
from fastsim.control import (
    ActuatorResource,
    BoundControlService,
    ChunkTicket,
    ControlAuditHub,
    ControlAuditKind,
    ControlAuditOverloadPolicy,
    ControlAuditStreamItem,
    ControlAuditSubscription,
    ControlChunk,
    ControlContext,
    ControlOperationTicket,
    ControlPolicyFactory,
    ControlService,
    ControlSession,
    ControlSessionState,
    ControlSubmission,
    ResourceGroupId,
    ResourceSet,
    SessionPolicy,
)
from fastsim.plan import ExecutionPlan, FrozenDict
from fastsim.plugins.errors import PluginServiceAccessError, PluginServiceRevokedError
from fastsim.plugins.spi import PLUGIN_PUBLIC_SERVICE_KEYS, PluginBinding, PluginServices
from fastsim.runtime import (
    FLUID_AUDIT_SERVICE_ID,
    FLUID_AUDIT_SERVICE_KEY,
    FLUID_EMITTER_SERVICE_ID,
    FLUID_EMITTER_SERVICE_KEY,
    FLUID_REPLAY_SERVICE_ID,
    FLUID_REPLAY_SERVICE_KEY,
    MEDIA_SERVICE_ID,
    MEDIA_SERVICE_KEY,
    RENDER_STATE_APPLY_SERVICE_ID,
    RENDER_STATE_APPLY_SERVICE_KEY,
    RENDER_STATE_CAPTURE_SERVICE_ID,
    RENDER_STATE_CAPTURE_SERVICE_KEY,
    SCENE_COMMAND_SERVICE_ID,
    SCENE_COMMAND_SERVICE_KEY,
    EncodedMediaDescriptor,
    EncodedMediaFrame,
    EntityId,
    FluidAuditEnvelope,
    FluidAuditService,
    FluidAuditSubscription,
    FluidEmitterRequest,
    FluidEmitterService,
    FluidEmitterStatus,
    FluidReplayService,
    FluidReservoirSpec,
    FluidReservoirStatus,
    MediaHub,
    MediaSubscription,
    ObservationChannelGenerationBarrier,
    ObservationChannelStreamItem,
    ObservationChannelSubscription,
    ObservationDescriptor,
    ObservationGenerationBarrier,
    ObservationKey,
    ObservationSample,
    ObservationService,
    ObservationSnapshot,
    ObservationStreamItem,
    ObservationSubscription,
    RecordedRenderStateEnvelope,
    RecordingCaptureContext,
    RecordingHistoryUnavailableError,
    RecordingSource,
    RenderStateApplyResult,
    RenderStateApplyService,
    RenderStateCaptureService,
    RenderStateSubscription,
    RuntimeService,
    SceneCommand,
    SceneCommandResult,
    SceneCommandService,
    SubscriptionOverflowPolicy,
)

from ._planning_capture import ScopedPlanningCaptureGrant
from ._planning_capture_tolerances import planning_capture_tolerances_from_plan
from ._planning_services import (
    PlanningReadProvider,
    application_planning_service_grants,
    planning_read_demand,
    planning_service_grants,
    validate_planning_read_provider,
)
from .artifacts import ScopedArtifactReadGrant, artifact_records
from .output import RunOutputManager
from .physics_pause import NativePhysicsPauseRoot, ScopedPhysicsPauseGrant
from .recording_services import (
    PluginEventEnvelope,
    PluginEventSubscription,
    ScopedEventSubscribeGrant,
    ScopedRunLifecycleGrant,
    ScopedRunManifestGrant,
)
from .terminal import RunTerminalCoordinator

_SUPPORTED_EXPLICIT_SERVICES = PLUGIN_PUBLIC_SERVICE_KEYS | {PLANNING_CAPTURE_SERVICE_KEY}
_EVENT_TOPIC = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:[._:/-][A-Za-z0-9]+)*$")
_SCOPE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:[._:/-][A-Za-z0-9]+)*$")
_EVENT_TOPIC_LENGTH = 256
_EVENT_PAYLOAD_DEPTH = 16
_EVENT_PAYLOAD_NODES = 2048
_EVENT_PAYLOAD_TEXT_BYTES = 65_536
_EVENT_PAYLOAD_INTEGER_BITS = 4096
_FROZEN_MAPPING_TYPE = type(MappingProxyType({}))
_APPLICATION_OBSERVATION_FRESHNESS_SECONDS = 0.25


class _GrantState(StrEnum):
    ACTIVE = "active"
    REVOKING = "revoking"
    REVOKED = "revoked"


class _RevocationToken:
    __slots__ = ("_instance", "_lock", "_reason", "_state")

    def __init__(self, instance: str) -> None:
        self._instance = instance
        self._lock = threading.Lock()
        self._state = _GrantState.ACTIVE
        self._reason = "service grant revoked"

    @property
    def active(self) -> bool:
        with self._lock:
            return self._state is _GrantState.ACTIVE

    def require_active(self, service_id: str) -> None:
        with self._lock:
            if self._state is _GrantState.ACTIVE:
                return
            reason = self._reason
        raise PluginServiceRevokedError(
            service_id=service_id,
            instance=self._instance,
            reason=reason,
        ) from None

    def revoked_error(self, service_id: str) -> PluginServiceRevokedError:
        with self._lock:
            reason = self._reason
        return PluginServiceRevokedError(
            service_id=service_id,
            instance=self._instance,
            reason=reason,
        )

    def begin(self, reason: str) -> bool:
        with self._lock:
            if self._state is not _GrantState.ACTIVE:
                return False
            self._reason = reason
            self._state = _GrantState.REVOKING
            return True

    def finish(self) -> None:
        with self._lock:
            self._state = _GrantState.REVOKED


class _RevocableGrant(Protocol):
    async def _revoke(self, deadline: float) -> None: ...


class _FluidEmitterGrant:
    """Revocable plugin view of the runtime-owned fluid emitter service."""

    __slots__ = ("_root", "_token")
    service_id = FLUID_EMITTER_SERVICE_ID

    def __init__(self, root: FluidEmitterService, token: _RevocationToken) -> None:
        self._root = root
        self._token = token

    def start(self, request: FluidEmitterRequest) -> FluidEmitterStatus:
        self._token.require_active(self.service_id)
        return self._root.start(request)

    def stop(self, emitter_id: str) -> FluidEmitterStatus:
        self._token.require_active(self.service_id)
        return self._root.stop(emitter_id)

    def status(self, emitter_id: str) -> FluidEmitterStatus:
        self._token.require_active(self.service_id)
        return self._root.status(emitter_id)

    def set_enabled(self, emitter_id: str, enabled: bool) -> FluidEmitterStatus:
        self._token.require_active(self.service_id)
        return self._root.set_enabled(emitter_id, enabled)

    def create_reservoir(self, spec: FluidReservoirSpec) -> FluidReservoirStatus:
        self._token.require_active(self.service_id)
        return self._root.create_reservoir(spec)

    def reservoir_status(self, reservoir_id: str) -> FluidReservoirStatus:
        self._token.require_active(self.service_id)
        return self._root.reservoir_status(reservoir_id)

    def set_reservoir_volume(self, reservoir_id: str, volume_ml: float) -> FluidReservoirStatus:
        self._token.require_active(self.service_id)
        return self._root.set_reservoir_volume(reservoir_id, volume_ml)

    async def _revoke(self, deadline: float) -> None:
        return None


class _ScopedFluidAuditSubscription:
    __slots__ = ("_grant", "_lock", "_root", "_token")

    def __init__(
        self,
        root: FluidAuditSubscription,
        token: _RevocationToken,
        grant: _FluidAuditGrant,
    ) -> None:
        self._root: FluidAuditSubscription | None = root
        self._token = token
        self._grant = grant
        self._lock = threading.Lock()

    @property
    def closed(self) -> bool:
        with self._lock:
            root = self._root
        return root is None or root.closed

    @property
    def queued_items(self) -> int:
        return self._active_root().queued_items

    def get(self, timeout: float | None = None) -> FluidAuditEnvelope:
        root = self._active_root()
        try:
            return root.get(timeout)
        except Exception:
            self._token.require_active(FLUID_AUDIT_SERVICE_ID)
            raise

    async def get_async(self, timeout: float | None = None) -> FluidAuditEnvelope:
        return await asyncio.to_thread(self.get, timeout)

    def close(self) -> None:
        with self._lock:
            root, self._root = self._root, None
        if root is not None:
            root.close()
            self._grant._forget_subscription(self)

    def _active_root(self) -> FluidAuditSubscription:
        self._token.require_active(FLUID_AUDIT_SERVICE_ID)
        with self._lock:
            root = self._root
        if root is None:
            raise RuntimeError("scoped fluid audit subscription is closed")
        return root

    def _force_close(self) -> None:
        with self._lock:
            root, self._root = self._root, None
        if root is not None:
            root.close()


class _FluidAuditGrant:
    __slots__ = ("_instance", "_lock", "_root", "_subscriptions", "_token")
    service_id = FLUID_AUDIT_SERVICE_ID

    def __init__(self, root: FluidAuditService, token: _RevocationToken, instance: str) -> None:
        self._root: FluidAuditService | None = root
        self._token = token
        self._instance = instance
        self._lock = threading.Lock()
        self._subscriptions: set[_ScopedFluidAuditSubscription] = set()

    def subscribe(self, capacity: int = 1024) -> _ScopedFluidAuditSubscription:
        self._token.require_active(self.service_id)
        with self._lock:
            root = self._root
            if root is None:
                raise self._token.revoked_error(self.service_id) from None
            scoped = _ScopedFluidAuditSubscription(root.subscribe(capacity), self._token, self)
            self._subscriptions.add(scoped)
        return scoped

    def _forget_subscription(self, subscription: _ScopedFluidAuditSubscription) -> None:
        with self._lock:
            self._subscriptions.discard(subscription)

    async def _revoke(self, deadline: float) -> None:
        del deadline
        with self._lock:
            self._root = None
            subscriptions = tuple(self._subscriptions)
            self._subscriptions.clear()
        for subscription in subscriptions:
            subscription._force_close()


class _FluidReplayGrant:
    __slots__ = ("_root", "_token")
    service_id = FLUID_REPLAY_SERVICE_ID

    def __init__(self, root: FluidReplayService, token: _RevocationToken) -> None:
        self._root = root
        self._token = token

    @property
    def loaded(self) -> bool:
        self._token.require_active(self.service_id)
        return self._root.loaded

    def load(self, schedule: tuple[FluidAuditEnvelope, ...]) -> None:
        self._token.require_active(self.service_id)
        self._root.load(schedule)

    async def _revoke(self, deadline: float) -> None:
        del deadline


class _ScopedRenderStateSubscription:
    __slots__ = ("_grant", "_lock", "_root", "_token")

    def __init__(
        self,
        root: RenderStateSubscription,
        token: _RevocationToken,
        grant: _RenderStateCaptureGrant,
    ) -> None:
        self._root: RenderStateSubscription | None = root
        self._token = token
        self._grant = grant
        self._lock = threading.Lock()

    @property
    def closed(self) -> bool:
        with self._lock:
            root = self._root
        return root is None or root.closed

    @property
    def queued_items(self) -> int:
        return self._active_root().queued_items

    def get(self, timeout: float | None = None) -> RecordedRenderStateEnvelope:
        root = self._active_root()
        try:
            return root.get(timeout)
        except Exception:
            self._token.require_active(RENDER_STATE_CAPTURE_SERVICE_ID)
            raise

    async def get_async(self, timeout: float | None = None) -> RecordedRenderStateEnvelope:
        return await asyncio.to_thread(self.get, timeout)

    def close(self) -> None:
        with self._lock:
            root, self._root = self._root, None
        if root is not None:
            root.close()
            self._grant._forget_subscription(self)

    def _active_root(self) -> RenderStateSubscription:
        self._token.require_active(RENDER_STATE_CAPTURE_SERVICE_ID)
        with self._lock:
            root = self._root
        if root is None:
            raise RuntimeError("scoped render-state subscription is closed")
        return root

    def _force_close(self) -> None:
        with self._lock:
            root, self._root = self._root, None
        if root is not None:
            root.close()


class _RenderStateCaptureGrant:
    __slots__ = ("_lock", "_root", "_subscriptions", "_token")
    service_id = RENDER_STATE_CAPTURE_SERVICE_ID

    def __init__(self, root: RenderStateCaptureService, token: _RevocationToken) -> None:
        self._root: RenderStateCaptureService | None = root
        self._token = token
        self._lock = threading.Lock()
        self._subscriptions: set[_ScopedRenderStateSubscription] = set()

    async def capture_appearance_async(self, timeout: float | None = 30.0) -> object:
        self._token.require_active(self.service_id)
        root = self._root
        if root is None:
            raise self._token.revoked_error(self.service_id)
        result = await root.capture_appearance_async(timeout)
        self._token.require_active(self.service_id)
        return result

    def subscribe(
        self, *, capacity: int = 8, rate_hz: float = 30.0,
        geometry_ids: tuple[str, ...] | None = None, geometry_rate_hz: float | None = None,
    ) -> _ScopedRenderStateSubscription:
        self._token.require_active(self.service_id)
        with self._lock:
            root = self._root
            if root is None:
                raise self._token.revoked_error(self.service_id) from None
            scoped = _ScopedRenderStateSubscription(
                root.subscribe(capacity=capacity, rate_hz=rate_hz,
                               geometry_ids=geometry_ids, geometry_rate_hz=geometry_rate_hz),
                self._token,
                self,
            )
            self._subscriptions.add(scoped)
        return scoped

    def _forget_subscription(self, subscription: _ScopedRenderStateSubscription) -> None:
        with self._lock:
            self._subscriptions.discard(subscription)

    async def _revoke(self, deadline: float) -> None:
        del deadline
        with self._lock:
            self._root = None
            subscriptions = tuple(self._subscriptions)
            self._subscriptions.clear()
        for subscription in subscriptions:
            subscription._force_close()


class _RenderStateApplyGrant:
    __slots__ = ("_root", "_token")
    service_id = RENDER_STATE_APPLY_SERVICE_ID

    def __init__(self, root: RenderStateApplyService, token: _RevocationToken) -> None:
        self._root = root
        self._token = token

    @property
    def supports_render_quality(self) -> bool:
        self._token.require_active(self.service_id)
        return self._root.supports_render_quality

    @property
    def supports_render_visibility(self) -> bool:
        self._token.require_active(self.service_id)
        return self._root.supports_render_visibility

    def load(
        self,
        frame: RecordedRenderStateEnvelope,
        timeout: float | None = None,
        *,
        enable_global_illumination: bool | None = None,
        enable_ambient_occlusion: bool | None = None,
    ) -> RenderStateApplyResult:
        self._token.require_active(self.service_id)
        return self._root.load(frame, timeout, enable_global_illumination=enable_global_illumination, enable_ambient_occlusion=enable_ambient_occlusion)

    def apply(
        self,
        frame: RecordedRenderStateEnvelope,
        timeout: float | None = None,
        *,
        enable_global_illumination: bool | None = None,
        enable_ambient_occlusion: bool | None = None,
    ) -> RenderStateApplyResult:
        return self.load(frame, timeout, enable_global_illumination=enable_global_illumination, enable_ambient_occlusion=enable_ambient_occlusion)

    async def load_async(
        self,
        frame: RecordedRenderStateEnvelope,
        timeout: float | None = None,
        *,
        enable_global_illumination: bool | None = None,
        enable_ambient_occlusion: bool | None = None,
        appearance: Mapping[str, object] | None = None,
        structural_compatibility: bool = False,
        visibility_overrides: tuple[Mapping[str, str], ...] = (),
    ) -> RenderStateApplyResult:
        self._token.require_active(self.service_id)
        result = await self._root.load_async(frame, timeout, enable_global_illumination=enable_global_illumination, enable_ambient_occlusion=enable_ambient_occlusion, **({} if appearance is None else {"appearance": appearance}), **({} if not structural_compatibility else {"structural_compatibility": True}), visibility_overrides=visibility_overrides)
        self._token.require_active(self.service_id)
        return result

    async def _revoke(self, deadline: float) -> None:
        del deadline


class _CheckpointGrant:
    """Revocable async checkpoint service exposed without backend handles."""

    __slots__ = ("_root", "_token")
    service_id = CHECKPOINT_SERVICE_ID

    def __init__(self, root: CheckpointService, token: _RevocationToken) -> None:
        self._root = root
        self._token = token

    async def create(self) -> CheckpointHandle:
        self._token.require_active(self.service_id)
        result = await self._root.create()
        self._token.require_active(self.service_id)
        return result

    async def restore(self, handle: CheckpointHandle) -> CheckpointRestoreResult:
        self._token.require_active(self.service_id)
        result = await self._root.restore(handle)
        self._token.require_active(self.service_id)
        return result

    async def save(self, handle: CheckpointHandle, path: str | Path) -> Path:
        self._token.require_active(self.service_id)
        result = await self._root.save(handle, path)
        self._token.require_active(self.service_id)
        return result

    async def load(self, path: str | Path) -> CheckpointHandle:
        self._token.require_active(self.service_id)
        result = await self._root.load(path)
        self._token.require_active(self.service_id)
        return result

    async def _revoke(self, deadline: float) -> None:
        del deadline


class _SceneCommandGrant:
    """Revocable plugin view of Runtime's scene-mutation authority port."""

    __slots__ = ("_root", "_token")
    service_id = SCENE_COMMAND_SERVICE_ID

    def __init__(self, root: SceneCommandService, token: _RevocationToken) -> None:
        self._root = root
        self._token = token

    def execute(self, command: SceneCommand, deadline_s: float | None = None) -> SceneCommandResult:
        self._token.require_active(self.service_id)
        return self._root.execute(command, deadline_s)

    def attach(self, child_entity_id: str, **kwargs: Any) -> SceneCommandResult:
        self._token.require_active(self.service_id)
        return self._root.attach(child_entity_id, **kwargs)

    def detach(self, child_entity_id: str, attachment_id: str, **kwargs: Any) -> SceneCommandResult:
        self._token.require_active(self.service_id)
        return self._root.detach(child_entity_id, attachment_id, **kwargs)

    def set_pose(self, entity_id: str, **kwargs: Any) -> SceneCommandResult:
        self._token.require_active(self.service_id)
        return self._root.set_pose(entity_id, **kwargs)

    def begin_drag(self, entity_id: str, **kwargs: Any) -> SceneCommandResult:
        self._token.require_active(self.service_id)
        return self._root.begin_drag(entity_id, **kwargs)

    def update_drag(self, entity_id: str, drag_id: str, **kwargs: Any) -> SceneCommandResult:
        self._token.require_active(self.service_id)
        return self._root.update_drag(entity_id, drag_id, **kwargs)

    def end_drag(self, entity_id: str, drag_id: str, **kwargs: Any) -> SceneCommandResult:
        self._token.require_active(self.service_id)
        return self._root.end_drag(entity_id, drag_id, **kwargs)

    def cancel_drag(self, entity_id: str, drag_id: str, **kwargs: Any) -> SceneCommandResult:
        self._token.require_active(self.service_id)
        return self._root.cancel_drag(entity_id, drag_id, **kwargs)

    async def _revoke(self, deadline: float) -> None:
        return None


class _VisualizationGrant:
    """Revocable plugin view of Runtime's portable visualization service."""

    __slots__ = ("_root", "_token")
    service_id = VISUALIZATION_SERVICE_ID

    def __init__(self, root: VisualizationService, token: _RevocationToken) -> None:
        self._root = root
        self._token = token

    def publish(
        self,
        primitives: tuple[VisualizationPrimitive, ...],
        **kwargs: Any,
    ) -> VisualizationPublishResult:
        self._token.require_active(self.service_id)
        return self._root.publish(primitives, **kwargs)

    def clear(self, **kwargs: Any) -> VisualizationClearResult:
        self._token.require_active(self.service_id)
        return self._root.clear(**kwargs)

    def metric(self, series_id: str, value: object, **kwargs: Any) -> VisualizationMetricRecord:
        self._token.require_active(self.service_id)
        return self._root.metric(series_id, value, **kwargs)

    def event(self, event_id: str, message: str, **kwargs: Any) -> VisualizationEventRecord:
        self._token.require_active(self.service_id)
        return self._root.event(event_id, message, **kwargs)

    def snapshot(self) -> VisualizationSnapshot:
        self._token.require_active(self.service_id)
        return self._root.snapshot()

    async def _revoke(self, deadline: float) -> None:
        return None


class _ScopedControlSession:
    __slots__ = ("_grant", "_lock", "_root", "_run_id", "_session_id", "_source_id", "_token")

    def __init__(self, root: ControlSession, token: _RevocationToken, grant: _ControlGrant) -> None:
        self._root: ControlSession | None = root
        self._token = token
        self._grant = grant
        self._session_id = root.session_id
        self._run_id = root.run_id
        self._source_id = root.source_id
        self._lock = threading.Lock()

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def source_id(self) -> str:
        return self._source_id

    @property
    def closed(self) -> bool:
        with self._lock:
            root = self._root
        return root is None or root.closed

    @property
    def state(self) -> ControlSessionState:
        with self._lock:
            root = self._root
        return ControlSessionState.CLOSED if root is None else root.state

    async def submit(
        self,
        chunk: ControlChunk,
        *,
        planning_submission: object | None = None,
    ) -> ControlSubmission:
        return await self._active_root().submit_async(
            chunk,
            planning_submission=planning_submission,
        )

    async def cancel(self, chunk_id: str, timeout: float | None = None) -> ControlOperationTicket[bool]:
        return await self._active_root().cancel_async(chunk_id, timeout)

    async def heartbeat(self, timeout: float | None = None) -> ControlOperationTicket[None]:
        return await self._active_root().heartbeat_async(timeout)

    async def observe(self, timeout: float | None = None) -> ControlContext:
        return await self._active_root().observe_async(timeout)

    async def query(self, chunk_id: str, timeout: float | None = None) -> ChunkTicket:
        return await self._active_root().query_async(chunk_id, timeout)

    async def close(self, timeout: float | None = None) -> None:
        with self._lock:
            root = self._root
        if root is None:
            return
        await root.close_async(timeout)
        self._release(root)

    def _active_root(self) -> ControlSession:
        self._token.require_active(CONTROL_SERVICE_ID)
        with self._lock:
            root = self._root
        if root is None:
            raise RuntimeError(f"scoped control session {self._session_id!r} is closed")
        return root

    async def _force_close(self, deadline: float) -> None:
        with self._lock:
            root = self._root
        if root is None:
            return
        try:
            remaining = _remaining(deadline)
            if remaining <= 0.0:
                await root.close_async(0.0)
            else:
                await asyncio.wait_for(root.close_async(remaining), timeout=remaining)
        finally:
            # Revocation is terminal even when the root close reports a
            # timeout/failure.  Sever the plugin-side reference while the
            # retained executor close request completes or core reports it.
            self._release(root)

    def _release(self, root: ControlSession) -> None:
        with self._lock:
            if self._root is root:
                self._root = None
        self._grant._forget_session(self)


class _ControlGrant:
    __slots__ = (
        "_bound",
        "_instance",
        "_lock",
        "_pending",
        "_revocation_deadline",
        "_revoked",
        "_sessions",
        "_token",
    )

    def __init__(self, bound: BoundControlService, token: _RevocationToken, instance: str) -> None:
        self._bound: BoundControlService | None = bound
        self._token = token
        self._instance = instance
        self._lock = threading.Lock()
        self._pending: set[asyncio.Task[object]] = set()
        self._sessions: list[_ScopedControlSession] = []
        self._revocation_deadline: float | None = None
        self._revoked = False

    @property
    def service_id(self) -> str:
        return CONTROL_SERVICE_ID

    async def open_session(self, timeout: float | None = None) -> _ScopedControlSession:
        normalized_timeout = _normalize_optional_timeout(timeout, "control session open timeout")
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("scoped control sessions require an asyncio Task")
        with self._lock:
            self._token.require_active(self.service_id)
            bound = self._bound
            if bound is None:
                raise self._token.revoked_error(self.service_id) from None
            self._pending.add(task)

        session: ControlSession | None = None
        wrapper: _ScopedControlSession | None = None
        try:
            opening = bound.open_session_async()
            session = (
                await opening
                if normalized_timeout is None
                else await asyncio.wait_for(opening, timeout=normalized_timeout)
            )
            wrapper = _ScopedControlSession(session, self._token, self)
            with self._lock:
                self._sessions.append(wrapper)
            if not self._token.active:
                await wrapper._force_close(self._cleanup_deadline())
                raise self._token.revoked_error(self.service_id) from None
            return wrapper
        except asyncio.CancelledError:
            if not self._token.active:
                raise self._token.revoked_error(self.service_id) from None
            raise
        except PluginServiceRevokedError:
            raise
        except Exception:
            if not self._token.active:
                if wrapper is not None:
                    with suppress(Exception):
                        await wrapper._force_close(self._cleanup_deadline())
                elif session is not None:
                    with suppress(Exception):
                        deadline = self._cleanup_deadline()
                        remaining = _remaining(deadline)
                        if remaining <= 0.0:
                            await session.close_async(0.0)
                        else:
                            await asyncio.wait_for(session.close_async(remaining), timeout=remaining)
                raise self._token.revoked_error(self.service_id) from None
            raise
        finally:
            with self._lock:
                self._pending.discard(task)

    def _forget_session(self, session: _ScopedControlSession) -> None:
        with self._lock, suppress(ValueError):
            self._sessions.remove(session)

    def _owns_session(self, session_id: str) -> bool:
        """Return whether one currently open scoped session belongs to this grant."""

        with self._lock:
            return any(session.session_id == session_id and not session.closed for session in self._sessions)

    def _cleanup_deadline(self) -> float:
        with self._lock:
            deadline = self._revocation_deadline
        return time.monotonic() + 1.0 if deadline is None else deadline

    async def _revoke(self, deadline: float) -> None:
        with self._lock:
            if self._revoked:
                return
            self._revoked = True
            self._revocation_deadline = deadline
            self._bound = None
            pending = tuple(self._pending)
        for task in pending:
            task.cancel()

        failures: list[Exception] = []
        if pending:
            _, unfinished = await asyncio.wait(pending, timeout=_remaining(deadline))
            if unfinished:
                failures.append(TimeoutError(f"control grant {self._instance!r} session opening cleanup timed out"))

        with self._lock:
            sessions = tuple(reversed(self._sessions))
        for session in sessions:
            try:
                await session._force_close(deadline)
            except Exception as error:
                failures.append(error)
        with self._lock:
            self._sessions.clear()
            self._pending.clear()
        if failures:
            raise ExceptionGroup(f"control grant {self._instance!r} revocation failed", failures)


class _ScopedControlAuditSubscription:
    __slots__ = ("_grant", "_lock", "_root", "_token")

    def __init__(
        self,
        root: ControlAuditSubscription,
        token: _RevocationToken,
        grant: _ControlAuditGrant,
    ) -> None:
        self._root: ControlAuditSubscription | None = root
        self._token = token
        self._grant = grant
        self._lock = threading.Lock()

    @property
    def closed(self) -> bool:
        with self._lock:
            root = self._root
        return root is None or root.closed

    @property
    def queued_items(self) -> int:
        return self._active_root().queued_items

    @property
    def queued_bytes(self) -> int:
        return self._active_root().queued_bytes

    @property
    def dropped_items(self) -> int:
        return self._active_root().dropped_items

    @property
    def dropped_bytes(self) -> int:
        return self._active_root().dropped_bytes

    def get(self, timeout: float | None = None) -> ControlAuditStreamItem:
        root = self._active_root()
        try:
            return root.get(timeout)
        except Exception:
            self._token.require_active(CONTROL_AUDIT_SERVICE_ID)
            raise

    async def get_async(self, timeout: float | None = None) -> ControlAuditStreamItem:
        return await asyncio.to_thread(self.get, timeout)

    def close(self) -> None:
        with self._lock:
            root, self._root = self._root, None
        if root is not None:
            root.close()
            self._grant._forget_subscription(self)

    def _active_root(self) -> ControlAuditSubscription:
        self._token.require_active(CONTROL_AUDIT_SERVICE_ID)
        with self._lock:
            root = self._root
        if root is None:
            raise RuntimeError("scoped control audit subscription is closed")
        return root

    def _force_close(self) -> None:
        with self._lock:
            root, self._root = self._root, None
        if root is not None:
            root.close()


class _ControlAuditGrant:
    __slots__ = ("_hub", "_instance", "_kinds", "_lock", "_subscriptions", "_token")

    def __init__(
        self,
        hub: ControlAuditHub | Callable[[], ControlAuditHub],
        token: _RevocationToken,
        instance: str,
        *,
        kinds: frozenset[ControlAuditKind] | None = None,
    ) -> None:
        if not isinstance(hub, ControlAuditHub) and not callable(hub):
            raise TypeError("control audit grant requires a hub or hub factory")
        if kinds is not None and (not kinds or any(not isinstance(kind, ControlAuditKind) for kind in kinds)):
            raise TypeError("control audit grant kinds must be a non-empty ControlAuditKind set or None")
        self._hub: ControlAuditHub | Callable[[], ControlAuditHub] | None = hub
        self._token = token
        self._instance = instance
        self._kinds = kinds
        self._lock = threading.Lock()
        self._subscriptions: set[_ScopedControlAuditSubscription] = set()

    @property
    def service_id(self) -> str:
        return CONTROL_AUDIT_SERVICE_ID

    def subscribe(
        self,
        capacity: int = 1024,
        max_item_bytes: int = 1_048_576,
        overload: ControlAuditOverloadPolicy | str = ControlAuditOverloadPolicy.FAIL_RUN,
    ) -> _ScopedControlAuditSubscription:
        self._token.require_active(self.service_id)
        with self._lock:
            source = self._hub
            if source is None:
                raise self._token.revoked_error(self.service_id) from None
            hub = source() if callable(source) else source
            if not isinstance(hub, ControlAuditHub):
                raise TypeError("control audit hub factory returned an invalid value")
            self._hub = hub
            root = hub.subscribe(capacity, max_item_bytes, overload, kinds=self._kinds)
            scoped = _ScopedControlAuditSubscription(root, self._token, self)
            self._subscriptions.add(scoped)
        return scoped

    def _forget_subscription(self, subscription: _ScopedControlAuditSubscription) -> None:
        with self._lock:
            self._subscriptions.discard(subscription)

    async def _revoke(self, deadline: float) -> None:
        del deadline
        with self._lock:
            self._hub = None
            subscriptions = tuple(self._subscriptions)
            self._subscriptions.clear()
        for subscription in subscriptions:
            subscription._force_close()


class _ScopedObservationSubscription:
    __slots__ = ("_allowed", "_dropped", "_grant", "_lock", "_root", "_token")

    def __init__(
        self,
        root: ObservationSubscription,
        token: _RevocationToken,
        grant: _ObservationGrant,
        allowed: frozenset[str],
    ) -> None:
        self._root: ObservationSubscription | None = root
        self._token = token
        self._grant = grant
        self._allowed = allowed
        self._lock = threading.Lock()
        self._dropped = 0

    @property
    def closed(self) -> bool:
        with self._lock:
            root = self._root
        return root is None or root.closed

    @property
    def dropped(self) -> int:
        with self._lock:
            root = self._root
            cached = self._dropped
        return cached if root is None else root.dropped

    def get(self, timeout: float | None = None) -> ObservationStreamItem:
        root = self._active_root()
        try:
            item = root.get(timeout)
        except Exception:
            self._token.require_active(OBSERVATION_SERVICE_ID)
            raise
        if isinstance(item, ObservationGenerationBarrier):
            return item
        return _filter_snapshot(item, self._allowed)

    async def get_async(self, timeout: float | None = None) -> ObservationStreamItem:
        """Wait without blocking the application asyncio loop."""

        return await asyncio.to_thread(self.get, timeout)

    def close(self) -> None:
        with self._lock:
            root = self._root
        if root is None:
            return
        self._release(root)

    def _active_root(self) -> ObservationSubscription:
        self._token.require_active(OBSERVATION_SERVICE_ID)
        with self._lock:
            root = self._root
        if root is None:
            raise RuntimeError("scoped observation subscription is closed")
        return root

    def _force_close(self) -> None:
        with self._lock:
            root = self._root
        if root is not None:
            self._release(root)

    def _release(self, root: ObservationSubscription) -> None:
        with self._lock:
            if self._root is not root:
                return
            self._dropped = root.dropped
            self._root = None
        root.close()
        self._grant._forget_subscription(self)


class _ScopedObservationChannelSubscription:
    __slots__ = ("_allowed", "_dropped", "_grant", "_lock", "_root", "_token")

    def __init__(
        self,
        root: ObservationChannelSubscription,
        token: _RevocationToken,
        grant: _ObservationGrant,
        allowed: frozenset[str],
    ) -> None:
        self._root: ObservationChannelSubscription | None = root
        self._token = token
        self._grant = grant
        self._allowed = allowed
        self._lock = threading.Lock()
        self._dropped = 0

    @property
    def closed(self) -> bool:
        with self._lock:
            root = self._root
        return root is None or root.closed

    @property
    def dropped(self) -> int:
        with self._lock:
            root = self._root
            cached = self._dropped
        return cached if root is None else root.dropped

    def get(self, timeout: float | None = None) -> ObservationChannelStreamItem:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            root = self._active_root()
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            try:
                item = root.get(remaining)
            except Exception:
                self._token.require_active(OBSERVATION_SERVICE_ID)
                raise
            if isinstance(item, ObservationChannelGenerationBarrier) or item.sample.key.value in self._allowed:
                return item

    async def get_async(self, timeout: float | None = None) -> ObservationChannelStreamItem:
        return await asyncio.to_thread(self.get, timeout)

    def close(self) -> None:
        with self._lock:
            root = self._root
        if root is not None:
            self._release(root)

    def _active_root(self) -> ObservationChannelSubscription:
        self._token.require_active(OBSERVATION_SERVICE_ID)
        with self._lock:
            root = self._root
        if root is None:
            raise RuntimeError("scoped observation channel subscription is closed")
        return root

    def _force_close(self) -> None:
        with self._lock:
            root = self._root
        if root is not None:
            self._release(root)

    def _release(self, root: ObservationChannelSubscription) -> None:
        with self._lock:
            if self._root is not root:
                return
            self._dropped = root.dropped
            self._root = None
        root.close()
        self._grant._forget_subscription(self)


class _ObservationGrant:
    __slots__ = ("_allowed", "_channels", "_instance", "_lock", "_revoked", "_root", "_subscriptions", "_token")

    def __init__(
        self,
        root: ObservationService,
        token: _RevocationToken,
        instance: str,
        channels: tuple[str, ...],
    ) -> None:
        self._root: ObservationService | None = root
        self._token = token
        self._instance = instance
        self._channels = channels
        self._allowed = frozenset(channels)
        self._subscriptions: list[_ScopedObservationSubscription | _ScopedObservationChannelSubscription] = []
        self._lock = threading.Lock()
        self._revoked = False

    @property
    def service_id(self) -> str:
        return OBSERVATION_SERVICE_ID

    @property
    def channels(self) -> tuple[str, ...]:
        self._token.require_active(self.service_id)
        return self._channels

    @property
    def descriptors(self) -> tuple[ObservationDescriptor, ...]:
        root = self._active_root()
        return tuple(descriptor for descriptor in root.descriptors if descriptor.key.value in self._allowed)

    def latest_snapshot(self, *, generation: int | None = None) -> ObservationSnapshot:
        return _filter_snapshot(self._active_root().latest_snapshot(generation=generation), self._allowed)

    def snapshot(self, tick: int, *, generation: int | None = None) -> ObservationSnapshot:
        return _filter_snapshot(self._active_root().snapshot(tick, generation=generation), self._allowed)

    def latest(
        self,
        key: ObservationKey | str,
        *,
        generation: int | None = None,
        current_tick: int | None = None,
        max_age_ticks: int | None = None,
        allow_stale: bool = False,
    ) -> ObservationSample:
        self._token.require_active(self.service_id)
        channel = key.value if isinstance(key, ObservationKey) else key
        if type(channel) is not str:
            raise TypeError("scoped observation key must be ObservationKey or an exact string")
        if channel not in self._allowed:
            raise PluginServiceAccessError(
                service_id=self.service_id,
                instance=self._instance,
                reason=f"observation channel {channel!r} is outside the exact grant",
            ) from None
        return self._active_root().latest(
            channel,
            generation=generation,
            current_tick=current_tick,
            max_age_ticks=max_age_ticks,
            allow_stale=allow_stale,
        )

    def subscribe(
        self,
        capacity: int = 16,
        overflow: SubscriptionOverflowPolicy = SubscriptionOverflowPolicy.DROP_OLDEST,
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
    ) -> _ScopedObservationSubscription:
        with self._lock:
            self._token.require_active(self.service_id)
            root = self._root
            if root is None:
                raise self._token.revoked_error(self.service_id) from None
            subscription = _ScopedObservationSubscription(
                root.subscribe(
                    capacity,
                    overflow,
                    replay_history=replay_history,
                    from_record_sequence=from_record_sequence,
                ),
                self._token,
                self,
                self._allowed,
            )
            self._subscriptions.append(subscription)
            return subscription

    def subscribe_channels(
        self,
        capacity: int = 16,
        overflow: SubscriptionOverflowPolicy = SubscriptionOverflowPolicy.DROP_OLDEST,
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
    ) -> _ScopedObservationChannelSubscription:
        with self._lock:
            self._token.require_active(self.service_id)
            root = self._root
            if root is None:
                raise self._token.revoked_error(self.service_id) from None
            subscription = _ScopedObservationChannelSubscription(
                root.subscribe_channels(
                    capacity,
                    overflow,
                    replay_history=replay_history,
                    from_record_sequence=from_record_sequence,
                    _filter_keys=self._allowed,
                ),
                self._token,
                self,
                self._allowed,
            )
            self._subscriptions.append(subscription)
            return subscription

    def _active_root(self) -> ObservationService:
        self._token.require_active(self.service_id)
        with self._lock:
            root = self._root
        if root is None:
            raise self._token.revoked_error(self.service_id) from None
        return root

    def _forget_subscription(
        self,
        subscription: _ScopedObservationSubscription | _ScopedObservationChannelSubscription,
    ) -> None:
        with self._lock, suppress(ValueError):
            self._subscriptions.remove(subscription)

    async def _revoke(self, deadline: float) -> None:
        del deadline
        with self._lock:
            if self._revoked:
                return
            self._revoked = True
            self._root = None
            subscriptions = tuple(reversed(self._subscriptions))
            self._subscriptions.clear()
        failures: list[Exception] = []
        for subscription in subscriptions:
            try:
                subscription._force_close()
            except Exception as error:
                failures.append(error)
        if failures:
            raise ExceptionGroup(f"observation grant {self._instance!r} revocation failed", failures)


class _ScopedMediaSubscription:
    __slots__ = ("_allowed", "_grant", "_lock", "_root", "_token")

    def __init__(
        self,
        root: MediaSubscription,
        token: _RevocationToken,
        grant: _MediaGrant,
        allowed: frozenset[str],
    ) -> None:
        self._root: MediaSubscription | None = root
        self._token = token
        self._grant = grant
        self._allowed = allowed
        self._lock = threading.Lock()

    @property
    def closed(self) -> bool:
        with self._lock:
            root = self._root
        return root is None or root.closed

    @property
    def dropped(self) -> int:
        with self._lock:
            root = self._root
        return 0 if root is None else root.dropped

    def get(self, timeout: float | None = None) -> EncodedMediaFrame:
        while True:
            root = self._active_root()
            try:
                item = root.get(timeout)
            except Exception:
                self._token.require_active(MEDIA_SERVICE_ID)
                raise
            if item.descriptor.source_channel in self._allowed:
                return item

    async def get_async(self, timeout: float | None = None) -> EncodedMediaFrame:
        return await asyncio.to_thread(self.get, timeout)

    def close(self) -> None:
        with self._lock:
            root = self._root
        if root is not None:
            self._release(root)

    def _active_root(self) -> MediaSubscription:
        self._token.require_active(MEDIA_SERVICE_ID)
        with self._lock:
            root = self._root
        if root is None:
            raise RuntimeError("scoped media subscription is closed")
        return root

    def _force_close(self) -> None:
        with self._lock:
            root = self._root
        if root is not None:
            self._release(root)

    def _release(self, root: MediaSubscription) -> None:
        with self._lock:
            if self._root is not root:
                return
            self._root = None
        root.close()
        self._grant._forget_subscription(self)


class _MediaGrant:
    __slots__ = ("_allowed", "_descriptors", "_instance", "_lock", "_revoked", "_root", "_subscriptions", "_token")

    def __init__(
        self,
        root: MediaHub,
        token: _RevocationToken,
        instance: str,
        channels: tuple[str, ...],
    ) -> None:
        allowed = frozenset(channels)
        descriptors = tuple(descriptor for descriptor in root.descriptors if descriptor.source_channel in allowed)
        if not descriptors or {descriptor.source_channel for descriptor in descriptors} != allowed:
            raise PluginServiceAccessError(
                service_id=MEDIA_SERVICE_ID,
                instance=instance,
                reason="compiled media demand differs from the active media descriptors",
            ) from None
        self._root: MediaHub | None = root
        self._token = token
        self._instance = instance
        self._allowed = allowed
        self._descriptors = descriptors
        self._subscriptions: list[_ScopedMediaSubscription] = []
        self._lock = threading.Lock()
        self._revoked = False

    @property
    def service_id(self) -> str:
        return MEDIA_SERVICE_ID

    @property
    def descriptors(self) -> tuple[EncodedMediaDescriptor, ...]:
        self._token.require_active(self.service_id)
        return self._descriptors

    def subscribe(
        self,
        capacity: int = 16,
        overflow: SubscriptionOverflowPolicy = SubscriptionOverflowPolicy.DROP_OLDEST,
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
    ) -> _ScopedMediaSubscription:
        with self._lock:
            self._token.require_active(self.service_id)
            root = self._root
            if root is None:
                raise self._token.revoked_error(self.service_id) from None
            subscription = _ScopedMediaSubscription(
                root.subscribe(
                    capacity,
                    overflow,
                    replay_history=replay_history,
                    from_record_sequence=from_record_sequence,
                ),
                self._token,
                self,
                self._allowed,
            )
            self._subscriptions.append(subscription)
            return subscription

    def _forget_subscription(self, subscription: _ScopedMediaSubscription) -> None:
        with self._lock, suppress(ValueError):
            self._subscriptions.remove(subscription)

    async def _revoke(self, deadline: float) -> None:
        del deadline
        with self._lock:
            if self._revoked:
                return
            self._revoked = True
            self._root = None
            subscriptions = tuple(reversed(self._subscriptions))
            self._subscriptions.clear()
        for subscription in subscriptions:
            subscription._force_close()


class _ControlTargetsGrant:
    __slots__ = ("_descriptors", "_index", "_instance", "_lock", "_revoked", "_token")

    def __init__(
        self,
        descriptors: tuple[ControlTargetDescriptor, ...],
        token: _RevocationToken,
        instance: str,
    ) -> None:
        if (
            not isinstance(descriptors, tuple)
            or not descriptors
            or any(type(descriptor) is not ControlTargetDescriptor for descriptor in descriptors)
        ):
            raise TypeError("control target grant requires immutable descriptors")
        keys = tuple((descriptor.binding_role, descriptor.resource_group) for descriptor in descriptors)
        if len(set(keys)) != len(keys):
            raise ValueError("control target descriptors must have unique binding-role/resource-group keys")
        self._descriptors: tuple[ControlTargetDescriptor, ...] | None = descriptors
        self._index: Mapping[tuple[str, str], ControlTargetDescriptor] | None = MappingProxyType(
            dict(zip(keys, descriptors, strict=True))
        )
        self._token = token
        self._instance = instance
        self._lock = threading.Lock()
        self._revoked = False

    @property
    def service_id(self) -> str:
        return CONTROL_TARGET_SERVICE_ID

    @property
    def descriptors(self) -> tuple[ControlTargetDescriptor, ...]:
        self._token.require_active(self.service_id)
        with self._lock:
            descriptors = self._descriptors
        if descriptors is None:
            raise self._token.revoked_error(self.service_id) from None
        return descriptors

    def get(self, binding_role: str, resource_group: str) -> ControlTargetDescriptor:
        self._token.require_active(self.service_id)
        if (
            type(binding_role) is not str
            or _SCOPE_NAME.fullmatch(binding_role) is None
            or type(resource_group) is not str
            or _SCOPE_NAME.fullmatch(resource_group) is None
        ):
            raise TypeError("control target lookup requires exact stable binding role and resource group strings")
        with self._lock:
            index = self._index
        if index is None:
            raise self._token.revoked_error(self.service_id) from None
        try:
            return index[(binding_role, resource_group)]
        except KeyError:
            raise PluginServiceAccessError(
                service_id=self.service_id,
                instance=self._instance,
                reason=f"control target {binding_role!r}/{resource_group!r} is outside the exact grant",
            ) from None

    async def _revoke(self, deadline: float) -> None:
        del deadline
        with self._lock:
            if self._revoked:
                return
            self._revoked = True
            self._descriptors = None
            self._index = None


class _RunInfoGrant:
    __slots__ = ("_instance", "_revoked", "_snapshot", "_token")

    def __init__(self, snapshot: RunInfoSnapshot, token: _RevocationToken, instance: str) -> None:
        self._snapshot = snapshot
        self._token = token
        self._instance = instance
        self._revoked = False

    @property
    def service_id(self) -> str:
        return RUN_INFO_SERVICE_ID

    @property
    def snapshot(self) -> RunInfoSnapshot:
        self._token.require_active(self.service_id)
        return self._snapshot

    def get(self) -> RunInfoSnapshot:
        return self.snapshot

    async def _revoke(self, deadline: float) -> None:
        del deadline
        self._revoked = True


class _EventJournal:
    __slots__ = (
        "_capture_history",
        "_capture_history_evicted_record_sequence",
        "_committed",
        "_events",
        "_lock",
        "_plan_digest",
        "_record_sequence_allocator",
        "_run_id",
        "_sequence",
        "_subscriptions",
    )

    def __init__(
        self,
        *,
        run_id: str,
        plan_digest: str,
        capacity: int,
        committed: Callable[[], object],
        record_sequence_allocator: Callable[[], int] | None = None,
    ) -> None:
        if record_sequence_allocator is not None and not callable(record_sequence_allocator):
            raise TypeError("record_sequence_allocator must be callable or None")
        self._run_id = run_id
        self._plan_digest = plan_digest
        self._committed = committed
        self._record_sequence_allocator = record_sequence_allocator
        self._events: deque[PublishedPluginEvent] = deque(maxlen=capacity)
        self._capture_history: deque[PluginEventEnvelope] | None = (
            deque(maxlen=capacity) if record_sequence_allocator is not None else None
        )
        self._capture_history_evicted_record_sequence = 0
        self._sequence = 0
        self._lock = threading.Lock()
        self._subscriptions: set[PluginEventSubscription] = set()

    @property
    def events(self) -> tuple[PublishedPluginEvent, ...]:
        with self._lock:
            return tuple(self._events)

    @property
    def sequence(self) -> int:
        with self._lock:
            return self._sequence

    def publish(self, *, instance: str, topic: str, payload: Mapping[str, object] | None) -> PublishedPluginEvent:
        canonical_topic = _canonical_event_topic(topic)
        canonical_payload = _freeze_event_payload({} if payload is None else payload)
        with self._lock:
            self._sequence += 1
            event = PublishedPluginEvent(
                run_id=self._run_id,
                plan_digest=self._plan_digest,
                instance=instance,
                topic=canonical_topic,
                sequence=self._sequence,
                published_monotonic_ns=time.monotonic_ns(),
                payload=canonical_payload,
            )
            self._events.append(event)
            subscriptions = tuple(item for item in self._subscriptions if not item.closed)
            self._subscriptions = set(subscriptions)
            envelope = None
            if self._record_sequence_allocator is not None or subscriptions:
                envelope = PluginEventEnvelope(
                    record_sequence=(
                        None if self._record_sequence_allocator is None else self._record_sequence_allocator()
                    ),
                    journal_sequence=event.sequence,
                    run_id=event.run_id,
                    plan_digest=event.plan_digest,
                    publisher_instance=event.instance,
                    local_topic=event.topic,
                    qualified_topic=event.qualified_topic,
                    published_monotonic_ns=event.published_monotonic_ns,
                    committed=self._committed(),
                    payload=event.payload,
                )
                history = self._capture_history
                if history is not None:
                    if len(history) == history.maxlen:
                        evicted = history[0]
                        assert evicted.record_sequence is not None
                        self._capture_history_evicted_record_sequence = max(
                            self._capture_history_evicted_record_sequence,
                            evicted.record_sequence,
                        )
                    history.append(envelope)
            # Keep live fanout in the same publication order as the retained
            # journal. Built-in subscriptions only enqueue/notify here; they
            # never call user code or acquire the journal lock in reverse.
            if envelope is not None:
                for subscription in subscriptions:
                    subscription._publish(envelope)
        return event

    def subscribe(
        self,
        capacity: int,
        max_item_bytes: int,
        overload: str,
        topics: tuple[str, ...],
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
    ) -> PluginEventSubscription:
        if type(replay_history) is not bool:
            raise TypeError("replay_history must be boolean")
        if from_record_sequence is not None and (type(from_record_sequence) is not int or from_record_sequence <= 0):
            raise ValueError("from_record_sequence must be a positive exact integer or None")
        if from_record_sequence is not None and not replay_history:
            raise ValueError("from_record_sequence requires replay_history=True")
        subscription = PluginEventSubscription(capacity, max_item_bytes, overload, topics)
        with self._lock:
            self._subscriptions = {item for item in self._subscriptions if not item.closed}
            if replay_history:
                history = self._capture_history
                if history is None:
                    raise RecordingHistoryUnavailableError("plugin event source has no ordered capture sequence")
                first = 1 if from_record_sequence is None else from_record_sequence
                if self._capture_history_evicted_record_sequence >= first:
                    raise RecordingHistoryUnavailableError("plugin event ordered replay prefix has been evicted")
                subscription._bootstrap(
                    tuple(
                        envelope
                        for envelope in history
                        if envelope.record_sequence is not None and envelope.record_sequence >= first
                    )
                )
            self._subscriptions.add(subscription)
        return subscription


class _EventPublishGrant:
    __slots__ = ("_instance", "_journal", "_lock", "_revoked", "_token")

    def __init__(self, journal: _EventJournal, token: _RevocationToken, instance: str) -> None:
        self._journal: _EventJournal | None = journal
        self._token = token
        self._instance = instance
        self._lock = threading.Lock()
        self._revoked = False

    @property
    def service_id(self) -> str:
        return EVENT_PUBLISH_SERVICE_ID

    def publish(
        self,
        topic: str,
        payload: Mapping[str, object] | None = None,
    ) -> PublishedPluginEvent:
        self._token.require_active(self.service_id)
        with self._lock:
            journal = self._journal
        if journal is None:
            raise self._token.revoked_error(self.service_id) from None
        return journal.publish(instance=self._instance, topic=topic, payload=payload)

    async def _revoke(self, deadline: float) -> None:
        del deadline
        with self._lock:
            if self._revoked:
                return
            self._revoked = True
            self._journal = None


class _ScenarioReadGrant:
    """A projection that retains only sections authorized for one plugin."""

    __slots__ = ("_authorized", "_identity", "_lock", "_run_id", "_sections", "_token")

    def __init__(
        self,
        identity: ScenarioIdentity,
        sections: Mapping[ScenarioSection, FrozenDict[str, object] | None],
        token: _RevocationToken,
    ) -> None:
        self._identity: ScenarioIdentity | None = identity
        self._run_id = identity.run_id
        self._sections: Mapping[ScenarioSection, FrozenDict[str, object] | None] = MappingProxyType(dict(sections))
        self._authorized = frozenset(sections)
        self._token = token
        self._lock = threading.Lock()

    @property
    def service_id(self) -> str:
        return SCENARIO_READ_SERVICE_ID

    @property
    def available_sections(self) -> tuple[ScenarioSection, ...]:
        identity, sections = self._active_projection()
        del identity
        return tuple(section for section in ScenarioSection if section in sections and sections[section] is not None)

    def identity(self) -> ScenarioIdentity:
        identity, _ = self._active_projection()
        return identity

    def get(self, section: ScenarioSection | str) -> FrozenDict[str, object] | None:
        identity, sections = self._active_projection()
        try:
            canonical = ScenarioSection(section)
        except (TypeError, ValueError):
            raise ScenarioReadError(
                ScenarioReadErrorCode.SCENARIO_SECTION_DENIED,
                "requested Scenario section is outside the @1 contract",
                run_id=identity.run_id,
            ) from None
        if canonical not in self._authorized:
            raise ScenarioReadError(
                ScenarioReadErrorCode.SCENARIO_SECTION_DENIED,
                f"Scenario section {canonical.value!r} is outside this plugin grant",
                run_id=identity.run_id,
            ) from None
        return sections[canonical]

    async def _revoke(self, deadline: float) -> None:
        del deadline
        with self._lock:
            self._identity = None
            self._sections = MappingProxyType({})

    def _active_projection(
        self,
    ) -> tuple[ScenarioIdentity, Mapping[ScenarioSection, FrozenDict[str, object] | None]]:
        try:
            self._token.require_active(self.service_id)
        except PluginServiceRevokedError as error:
            raise ScenarioReadError(
                ScenarioReadErrorCode.SERVICE_REVOKED,
                error.reason,
                run_id=self._run_id,
            ) from None
        with self._lock:
            identity = self._identity
            sections = self._sections
        if identity is None:
            raise ScenarioReadError(
                ScenarioReadErrorCode.SERVICE_REVOKED,
                "Scenario read grant was revoked",
                run_id=self._run_id,
            ) from None
        return identity, sections


@dataclass(slots=True)
class _GrantRecord:
    instance: str
    role: str
    token: _RevocationToken
    resources: tuple[_RevocableGrant, ...]
    resources_by_service: tuple[tuple[str, _RevocableGrant], ...]
    services: object
    revoke_task: asyncio.Task[None] | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class ApplicationServiceGrant:
    """Private, bounded services for the public application facade.

    This is deliberately not a ``PluginServices`` catalog and is never built
    from a synthetic ``PluginBinding``.  The application principal is fixed by
    core and has no caller-controlled precedence or priority surface.
    """

    authority: ApplicationAuthority
    control: _ControlGrant | None
    targets: _ControlTargetsGrant | None
    descriptors: tuple[ControlTargetDescriptor, ...]
    scene: object
    frames: object
    geometry: object
    applied_frames: _ControlAuditGrant | None = None


class ServiceBroker:
    """Issue and revoke one immutable service catalog per plugin instance."""

    __slots__ = (
        "_application_record",
        "_application_state",
        "_checkpoint",
        "_closed",
        "_control",
        "_fluid_audit",
        "_fluid_emitters",
        "_fluid_replay",
        "_journal",
        "_lock",
        "_media",
        "_observations",
        "_output",
        "_physics_pause",
        "_plan",
        "_planning_capture_tolerances",
        "_planning_reads",
        "_policy_factory",
        "_recording_capture",
        "_records",
        "_render_state_apply",
        "_render_state_capture",
        "_revoke_timeout_seconds",
        "_run_info",
        "_runtime",
        "_scene_command",
        "_terminal_coordinator",
        "_visualization",
    )

    def __init__(
        self,
        plan: ExecutionPlan,
        runtime: RuntimeService,
        control: ControlService,
        *,
        planning_reads: PlanningReadProvider | None = None,
        application_enabled: bool = False,
        application_planning_reads: bool = False,
        output_manager: RunOutputManager | None = None,
        recording_capture: RecordingCaptureContext | None = None,
        terminal_coordinator: RunTerminalCoordinator | None = None,
        application_state: Callable[[], str] | None = None,
        media: MediaHub | None = None,
        fluid_audit: FluidAuditService | None = None,
        fluid_emitters: FluidEmitterService | None = None,
        fluid_replay: FluidReplayService | None = None,
        render_state_apply: RenderStateApplyService | None = None,
        render_state_capture: RenderStateCaptureService | None = None,
        scene_command: SceneCommandService | None = None,
        visualization: VisualizationService | None = None,
        checkpoint: CheckpointService | None = None,
        event_history_capacity: int = 1024,
        revoke_timeout_seconds: float = 5.0,
    ) -> None:
        if not isinstance(plan, ExecutionPlan):
            raise TypeError("ServiceBroker requires an ExecutionPlan")
        if not isinstance(runtime, RuntimeService):
            raise TypeError("ServiceBroker requires the root RuntimeService")
        if not isinstance(control, ControlService):
            raise TypeError("ServiceBroker requires the root ControlService")
        if type(event_history_capacity) is not int or not 1 <= event_history_capacity <= 1_000_000:
            raise ValueError("event_history_capacity must be an exact integer between 1 and 1000000")
        if type(application_enabled) is not bool:
            raise TypeError("application_enabled must be boolean")
        if type(application_planning_reads) is not bool:
            raise TypeError("application_planning_reads must be boolean")
        if application_planning_reads and not application_enabled:
            raise ValueError("application_planning_reads requires application_enabled=True")
        if output_manager is not None and type(output_manager) is not RunOutputManager:
            raise TypeError("output_manager must be an exact RunOutputManager or None")
        if recording_capture is not None and type(recording_capture) is not RecordingCaptureContext:
            raise TypeError("recording_capture must be an exact RecordingCaptureContext or None")
        if terminal_coordinator is not None and type(terminal_coordinator) is not RunTerminalCoordinator:
            raise TypeError("terminal_coordinator must be an exact RunTerminalCoordinator or None")
        if application_state is not None and not callable(application_state):
            raise TypeError("application_state must be callable or None")
        if media is not None and type(media) is not MediaHub:
            raise TypeError("media must be an exact MediaHub or None")
        if fluid_audit is not None and type(fluid_audit) is not FluidAuditService:
            raise TypeError("fluid_audit must be an exact FluidAuditService or None")
        if fluid_emitters is not None and type(fluid_emitters) is not FluidEmitterService:
            raise TypeError("fluid_emitters must be an exact FluidEmitterService or None")
        if fluid_replay is not None and type(fluid_replay) is not FluidReplayService:
            raise TypeError("fluid_replay must be an exact FluidReplayService or None")
        if render_state_apply is not None and type(render_state_apply) is not RenderStateApplyService:
            raise TypeError("render_state_apply must be an exact RenderStateApplyService or None")
        if render_state_capture is not None and type(render_state_capture) is not RenderStateCaptureService:
            raise TypeError("render_state_capture must be an exact RenderStateCaptureService or None")
        if scene_command is not None and type(scene_command) is not SceneCommandService:
            raise TypeError("scene_command must be an exact SceneCommandService or None")
        if visualization is not None and type(visualization) is not VisualizationService:
            raise TypeError("visualization must be an exact VisualizationService or None")
        if checkpoint is not None and type(checkpoint) is not CheckpointService:
            raise TypeError("checkpoint must be an exact CheckpointService or None")
        revoke_timeout = _positive_seconds(revoke_timeout_seconds, "revoke_timeout_seconds")
        run_id = runtime.snapshot.run_id
        if control.run_id != run_id:
            raise ValueError("runtime and control roots must belong to the same run")
        if output_manager is not None and output_manager.run_id != run_id:
            raise ValueError("runtime and output manager roots must belong to the same run")
        if recording_capture is not None and recording_capture.run_id != run_id:
            raise ValueError("runtime and recording capture roots must belong to the same run")
        planning_reads = validate_planning_read_provider(
            plan,
            planning_reads,
            run_id=run_id,
            generation=runtime.snapshot.generation,
            demanded=(planning_read_demand(plan) or application_planning_reads if application_enabled else None),
        )

        self._plan = plan
        self._planning_capture_tolerances = planning_capture_tolerances_from_plan(plan)
        self._runtime = runtime
        self._terminal_coordinator = terminal_coordinator
        self._application_state = application_state
        self._closed = False
        self._observations = runtime.observations
        self._media = media
        self._output = output_manager
        self._recording_capture = recording_capture
        self._planning_reads = planning_reads
        self._control = control
        self._physics_pause = NativePhysicsPauseRoot(runtime, control)
        self._fluid_audit = fluid_audit
        self._fluid_emitters = fluid_emitters
        self._fluid_replay = fluid_replay
        self._render_state_apply = render_state_apply
        self._render_state_capture = render_state_capture
        self._scene_command = scene_command
        self._visualization = visualization
        self._checkpoint = checkpoint
        self._policy_factory = ControlPolicyFactory(plan)
        self._revoke_timeout_seconds = revoke_timeout
        self._run_info = RunInfoSnapshot(
            run_id=run_id,
            plan_digest=plan.digest,
            name=plan.name,
            backend=plan.backend,
            physics_hz=cast(float | None, plan.runtime.get("physics_hz")),
            rate_policy=cast(Literal["exact", "accumulate"] | None, plan.runtime.get("rate_policy")),
        )
        self._journal = _EventJournal(
            run_id=run_id,
            plan_digest=plan.digest,
            capacity=event_history_capacity,
            committed=lambda: runtime.committed_tick,
            record_sequence_allocator=(
                None if recording_capture is None else recording_capture.allocator_for(RecordingSource.PLUGIN_EVENT)
            ),
        )
        self._application_record: _GrantRecord | None = None
        self._records: dict[str, _GrantRecord] = {}
        self._lock = threading.RLock()

    @property
    def events(self) -> tuple[PublishedPluginEvent, ...]:
        """Return the bounded immutable event history for trusted application code."""

        return self._journal.events

    @property
    def recording_capture(self) -> RecordingCaptureContext | None:
        """Return the exact optional ordered-capture identity retained by the broker."""

        return self._recording_capture

    @property
    def event_sequence(self) -> int:
        """Last committed plugin-event source sequence (zero before publish)."""

        return self._journal.sequence

    def grant(self, binding: PluginBinding) -> PluginServices:
        """Build the least-privilege catalog for one canonical compiled binding."""

        if type(binding) is not PluginBinding:
            raise TypeError("ServiceBroker grants require a canonical PluginBinding")
        canonical = PluginBinding.from_plan(self._plan, binding.instance)
        if binding != canonical:
            raise PluginServiceAccessError(
                service_id="fastsim.plugin-services@1",
                instance=binding.instance,
                reason="binding does not exactly match the compiled ExecutionPlan",
            ) from None

        with self._lock:
            if self._closed:
                raise PluginServiceAccessError(
                    service_id="fastsim.plugin-services@1",
                    instance=binding.instance,
                    reason="service broker is closed",
                ) from None
            if binding.instance in self._records:
                raise PluginServiceAccessError(
                    service_id="fastsim.plugin-services@1",
                    instance=binding.instance,
                    reason="an instance service grant already exists",
                ) from None
            control_scope, observe_scope, requested = _validated_access(binding)
            media_channels = (
                _validated_media_channels(binding) if MEDIA_SERVICE_KEY in requested else ()
            )
            observation_channels = tuple(
                channel for channel in observe_scope if channel not in frozenset(media_channels)
            )
            has_control = any(bool(groups) for groups in control_scope.values())
            has_observations = bool(observation_channels)
            scenario_inputs = _validated_scenario_inputs(self._plan, binding)
            compiled_artifacts = ()
            if "artifact.read" in requested:
                try:
                    compiled_artifacts = artifact_records(self._plan, binding.instance)
                except PluginServiceAccessError:
                    raise
                except Exception as error:
                    raise PluginServiceAccessError(
                        service_id=ARTIFACT_READ_SERVICE_ID,
                        instance=binding.instance,
                        reason=f"compiled artifacts cannot be granted: {type(error).__name__}",
                    ) from None
            _validate_requested_services(
                binding.instance,
                requested,
                role=binding.role,
                has_output=self._output is not None,
                has_control=has_control,
                has_observations=has_observations,
                has_media=self._media is not None,
                has_artifacts=bool(compiled_artifacts),
                has_scenario_inputs=any(mode != "none" for mode in scenario_inputs.values()),
                requires_scenario_inputs=any(mode == "required" for mode in scenario_inputs.values()),
                has_fluid_audit=self._fluid_audit is not None,
                has_fluid_emitters=self._fluid_emitters is not None,
                has_fluid_replay=self._fluid_replay is not None,
                has_render_state_apply=self._render_state_apply is not None,
                has_render_state_capture=self._render_state_capture is not None,
                has_scene_command=self._scene_command is not None,
                has_visualization=self._visualization is not None,
                has_checkpoint=self._checkpoint is not None,
            )

            token = _RevocationToken(binding.instance)
            catalog: dict[str, object] = {}
            resources: list[_RevocableGrant] = []

            if FLUID_AUDIT_SERVICE_KEY in requested:
                root = self._fluid_audit
                if root is None:
                    raise PluginServiceAccessError(
                        service_id=FLUID_AUDIT_SERVICE_ID,
                        instance=binding.instance,
                        reason="the active scene has no particle-fluid audit service",
                    ) from None
                fluid_audit_grant = _FluidAuditGrant(root, token, binding.instance)
                catalog[FLUID_AUDIT_SERVICE_KEY] = fluid_audit_grant
                resources.append(fluid_audit_grant)

            if FLUID_EMITTER_SERVICE_KEY in requested:
                root = self._fluid_emitters
                if root is None:
                    raise PluginServiceAccessError(
                        service_id=FLUID_EMITTER_SERVICE_ID,
                        instance=binding.instance,
                        reason="the active scene has no particle-fluid emitter service",
                    ) from None
                fluid_grant = _FluidEmitterGrant(root, token)
                catalog[FLUID_EMITTER_SERVICE_KEY] = fluid_grant
                resources.append(fluid_grant)

            if FLUID_REPLAY_SERVICE_KEY in requested:
                root = self._fluid_replay
                if root is None:
                    raise PluginServiceAccessError(
                        service_id=FLUID_REPLAY_SERVICE_ID,
                        instance=binding.instance,
                        reason="the active scene has no particle-fluid replay service",
                    ) from None
                fluid_replay_grant = _FluidReplayGrant(root, token)
                catalog[FLUID_REPLAY_SERVICE_KEY] = fluid_replay_grant
                resources.append(fluid_replay_grant)

            if RENDER_STATE_CAPTURE_SERVICE_KEY in requested:
                render_capture_root = self._render_state_capture
                if render_capture_root is None:
                    raise PluginServiceAccessError(
                        service_id=RENDER_STATE_CAPTURE_SERVICE_ID,
                        instance=binding.instance,
                        reason="the active Runtime has no recorded render-state source",
                    ) from None
                render_capture_grant = _RenderStateCaptureGrant(render_capture_root, token)
                catalog[RENDER_STATE_CAPTURE_SERVICE_KEY] = render_capture_grant
                resources.append(render_capture_grant)

            if RENDER_STATE_APPLY_SERVICE_KEY in requested:
                render_apply_root = self._render_state_apply
                if render_apply_root is None:
                    raise PluginServiceAccessError(
                        service_id=RENDER_STATE_APPLY_SERVICE_ID,
                        instance=binding.instance,
                        reason="the active Runtime has no recorded render-state target",
                    ) from None
                render_apply_grant = _RenderStateApplyGrant(render_apply_root, token)
                catalog[RENDER_STATE_APPLY_SERVICE_KEY] = render_apply_grant
                resources.append(render_apply_grant)

            if SCENE_COMMAND_SERVICE_KEY in requested:
                root = self._scene_command
                if root is None:
                    raise PluginServiceAccessError(
                        service_id=SCENE_COMMAND_SERVICE_ID,
                        instance=binding.instance,
                        reason="the active Runtime has no scene command service",
                    ) from None
                scene_command_grant = _SceneCommandGrant(root, token)
                catalog[SCENE_COMMAND_SERVICE_KEY] = scene_command_grant
                resources.append(scene_command_grant)

            if VISUALIZATION_SERVICE_KEY in requested:
                root = self._visualization
                if root is None:
                    raise PluginServiceAccessError(
                        service_id=VISUALIZATION_SERVICE_ID,
                        instance=binding.instance,
                        reason="the active Runtime has no visualization service",
                    ) from None
                visualization_grant = _VisualizationGrant(root, token)
                catalog[VISUALIZATION_SERVICE_KEY] = visualization_grant
                resources.append(visualization_grant)

            if CHECKPOINT_SERVICE_KEY in requested:
                root = self._checkpoint
                if root is None:
                    raise PluginServiceAccessError(
                        service_id=CHECKPOINT_SERVICE_ID,
                        instance=binding.instance,
                        reason="the active Runtime has no checkpoint service",
                    ) from None
                checkpoint_grant = _CheckpointGrant(root, token)
                catalog[CHECKPOINT_SERVICE_KEY] = checkpoint_grant
                resources.append(checkpoint_grant)

            if SCENARIO_READ_SERVICE_KEY in requested:
                scenario_grant = _scenario_read_grant(
                    self._plan,
                    binding,
                    scenario_inputs,
                    token,
                    run_id=self._run_info.run_id,
                )
                catalog[SCENARIO_READ_SERVICE_KEY] = scenario_grant
                resources.append(scenario_grant)

            control_grant: _ControlGrant | None = None
            target_descriptors: tuple[ControlTargetDescriptor, ...] = ()
            if has_control:
                try:
                    policy = self._policy_factory.for_plugin(binding.instance)
                    control_grant = _ControlGrant(
                        self._control.bind_session_factory(policy),
                        token,
                        binding.instance,
                    )
                except Exception as error:
                    raise PluginServiceAccessError(
                        service_id=CONTROL_SERVICE_ID,
                        instance=binding.instance,
                        reason=f"compiled control scope cannot be granted: {type(error).__name__}",
                    ) from None
                catalog["control"] = control_grant
                resources.append(control_grant)

                if "control.targets" in requested or PLANNING_CAPTURE_SERVICE_KEY in requested:
                    try:
                        target_descriptors = _control_target_descriptors(
                            binding,
                            control_scope,
                            self._control,
                        )
                        target_grant = _ControlTargetsGrant(
                            target_descriptors,
                            token,
                            binding.instance,
                        )
                    except Exception as error:
                        raise PluginServiceAccessError(
                            service_id=CONTROL_TARGET_SERVICE_ID,
                            instance=binding.instance,
                            reason=f"compiled control targets cannot be granted: {type(error).__name__}",
                        ) from None
                    if "control.targets" in requested:
                        catalog["control.targets"] = target_grant
                        resources.append(target_grant)

            if "physics.pause" in requested:
                producers = tuple(
                    name for name, plugin in self._plan.plugins.items()
                    if isinstance(plugin, FrozenDict) and plugin.get("role") == "control_producer"
                )
                writers = tuple(
                    name for name, plugin in self._plan.plugins.items()
                    if isinstance(plugin, FrozenDict)
                    and any(plugin.get("access", FrozenDict()).get("control", FrozenDict()).values())
                )
                if (
                    control_grant is None or binding.role != "control_producer"
                    or producers != (binding.instance,) or writers != (binding.instance,)
                ):
                    raise PluginServiceAccessError(
                        service_id="fastsim.physics.pause@1",
                        instance=binding.instance,
                        reason="native inference pause requires exactly one control producer and its control grant",
                    ) from None
                pause_grant = ScopedPhysicsPauseGrant(
                    self._physics_pause, token, control_grant, observation_channels,
                )
                catalog["physics.pause"] = pause_grant
                resources.append(pause_grant)

            planning_grants = planning_service_grants(
                requested,
                self._planning_reads,
                token,
                binding,
            )
            catalog.update(planning_grants)
            resources.extend(cast(_RevocableGrant, grant) for grant in planning_grants.values())

            if PLANNING_CAPTURE_SERVICE_KEY in requested:
                if self._planning_reads is None or control_grant is None or not target_descriptors:
                    raise PluginServiceAccessError(
                        service_id=PLANNING_CAPTURE_SERVICE_ID,
                        instance=binding.instance,
                        reason="planning.capture requires coherent planning reads and a non-empty control grant",
                    ) from None
                try:
                    capture_grant = ScopedPlanningCaptureGrant(
                        self._planning_reads,
                        token,
                        binding,
                        target_descriptors,
                        owns_session=control_grant._owns_session,
                        tolerance_profiles=self._planning_capture_tolerances,
                    )
                except Exception as error:
                    raise PluginServiceAccessError(
                        service_id=PLANNING_CAPTURE_SERVICE_ID,
                        instance=binding.instance,
                        reason=f"planning capture scope cannot be granted: {type(error).__name__}",
                    ) from None
                catalog[PLANNING_CAPTURE_SERVICE_KEY] = capture_grant
                resources.append(capture_grant)

            if has_observations:
                observation_grant = _ObservationGrant(
                    self._observations,
                    token,
                    binding.instance,
                    observation_channels,
                )
                catalog["observations"] = observation_grant
                resources.append(observation_grant)

            if MEDIA_SERVICE_KEY in requested:
                root = self._media
                if root is None:
                    raise PluginServiceAccessError(
                        service_id=MEDIA_SERVICE_ID,
                        instance=binding.instance,
                        reason="the active Runtime has no encoded media service",
                    ) from None
                media_grant = _MediaGrant(root, token, binding.instance, media_channels)
                catalog[MEDIA_SERVICE_KEY] = media_grant
                resources.append(media_grant)

            if compiled_artifacts:
                artifact_grant = ScopedArtifactReadGrant(
                    compiled_artifacts,
                    token,
                    binding.instance,
                )
                catalog["artifact.read"] = artifact_grant
                resources.append(artifact_grant)

            if "run.info" in requested:
                run_info_grant = _RunInfoGrant(self._run_info, token, binding.instance)
                catalog["run.info"] = run_info_grant
                resources.append(run_info_grant)

            if "event.publish" in requested:
                event_grant = _EventPublishGrant(self._journal, token, binding.instance)
                catalog["event.publish"] = event_grant
                resources.append(event_grant)

            if EVENT_SUBSCRIBE_SERVICE_KEY in requested:
                event_subscribe_grant = ScopedEventSubscribeGrant(
                    self._journal.subscribe,
                    token,
                    binding.instance,
                )
                catalog[EVENT_SUBSCRIBE_SERVICE_KEY] = event_subscribe_grant
                resources.append(event_subscribe_grant)

            if CONTROL_AUDIT_SERVICE_KEY in requested:
                try:
                    control_audit_grant = _ControlAuditGrant(
                        self._control.audit_hub,
                        token,
                        binding.instance,
                    )
                except Exception as error:
                    raise PluginServiceAccessError(
                        service_id=CONTROL_AUDIT_SERVICE_ID,
                        instance=binding.instance,
                        reason=f"control audit cannot be granted: {type(error).__name__}",
                    ) from None
                catalog[CONTROL_AUDIT_SERVICE_KEY] = control_audit_grant
                resources.append(control_audit_grant)

            if RUN_LIFECYCLE_SERVICE_KEY in requested:
                lifecycle_grant = ScopedRunLifecycleGrant(
                    self._runtime,
                    self._plan.digest,
                    token,
                    binding.instance,
                    role=binding.role,
                    coordinator=self._terminal_coordinator,
                    application_state=self._application_state,
                )
                catalog[RUN_LIFECYCLE_SERVICE_KEY] = lifecycle_grant
                resources.append(lifecycle_grant)

            if RUN_MANIFEST_SERVICE_KEY in requested:
                media_descriptors = () if self._media is None else self._media.descriptors
                manifest_grant = ScopedRunManifestGrant(
                    self._plan,
                    self._runtime,
                    self._control,
                    token,
                    binding.instance,
                    media_descriptors=media_descriptors,
                )
                catalog[RUN_MANIFEST_SERVICE_KEY] = manifest_grant
                resources.append(manifest_grant)

            if RUN_OUTPUT_SERVICE_KEY in requested:
                output = self._output
                if output is None:  # guarded above; retain a fail-closed local invariant
                    raise PluginServiceAccessError(
                        service_id=RUN_OUTPUT_SERVICE_ID,
                        instance=binding.instance,
                        reason="run.output requires a trusted deployment output policy",
                    ) from None
                output_grant = output.scoped_grant(binding.instance, token)
                catalog[RUN_OUTPUT_SERVICE_KEY] = output_grant
                resources.append(output_grant)

            services = PluginServices(catalog)
            resource_ids = {id(resource) for resource in resources}
            self._records[binding.instance] = _GrantRecord(
                instance=binding.instance,
                role=binding.role,
                token=token,
                resources=tuple(resources),
                resources_by_service=tuple(
                    (name, cast(_RevocableGrant, resource))
                    for name, resource in catalog.items()
                    if id(resource) in resource_ids
                ),
                services=services,
            )
            return services

    def grant_application(
        self,
        authority: ApplicationAuthority | str = ApplicationAuthority.EXCLUSIVE,
    ) -> ApplicationServiceGrant:
        """Grant the core-owned direct-application principal exactly once.

        Core maps the bounded authority enum to a fixed arbitration policy.
        No direct caller can author a precedence tier or numeric priority.
        """

        canonical_authority = normalize_application_authority(authority)
        instance = "fastsim.application"
        with self._lock:
            if self._closed:
                raise RuntimeError("service broker is closed")
            if self._application_record is not None:
                record = self._application_record
                if not isinstance(record.services, ApplicationServiceGrant):
                    raise RuntimeError("application service identity is already in use")
                if record.services.authority is not canonical_authority:
                    raise RuntimeError("application service authority is already frozen")
                return record.services

            resources = self._control.target_resources()
            precedence = _validated_application_precedence(self._plan)
            if canonical_authority is ApplicationAuthority.EXCLUSIVE:
                _reject_application_plugin_overlap(self._plan, resources)
            descriptors = tuple(
                _control_target_descriptor(resource.entity_id.value, resource, self._control) for resource in resources
            )
            token = _RevocationToken(instance)
            revocables: list[_RevocableGrant] = []
            control_grant: _ControlGrant | None = None
            target_grant: _ControlTargetsGrant | None = None
            if resources:
                target_grant = _ControlTargetsGrant(descriptors, token, instance)
                revocables.append(target_grant)
            if resources and canonical_authority is not ApplicationAuthority.READ_ONLY:
                channels = tuple(
                    sorted(
                        {descriptor.key.value for descriptor in self._observations.descriptors},
                        key=str.encode,
                    )
                )
                policy = SessionPolicy(
                    principal_id="application:direct",
                    source_id="application",
                    allowed_resources=ResourceSet(resources),
                    observation_channels=channels,
                    precedence_tier=(
                        len(precedence) + 1 if canonical_authority is ApplicationAuthority.BACKGROUND else 0
                    ),
                    priority=(1 if canonical_authority is ApplicationAuthority.OPERATOR else 0),
                    # Direct applications observe and submit through two
                    # authority requests. A continuously running simulator may
                    # commit another tick between those awaits, so exact
                    # freshness would reject a newly built Chunk by race.
                    max_observation_age_sim_s=_APPLICATION_OBSERVATION_FRESHNESS_SECONDS,
                    # The direct Application API already owns the operation
                    # lifecycle and cancels a Chunk when its bounded wait is
                    # cancelled or times out.  An additional fixed wall-clock
                    # lease would incorrectly cap simulation-time trajectories:
                    # a 4 s trajectory needs more than 5 wall seconds whenever
                    # a rendered simulator runs below 0.8 RTF.  Keep session
                    # heartbeat reclamation, but do not impose an unrelated
                    # wall-clock duration ceiling on an accepted Chunk.
                    lease_timeout_wall_s=None,
                    heartbeat_timeout_wall_s=1.0,
                )
                control_grant = _ControlGrant(
                    self._control.bind_session_factory(policy),
                    token,
                    instance,
                )
                revocables.append(control_grant)
            planning = application_planning_service_grants(
                self._planning_reads,
                token,
                run_id=self._run_info.run_id,
                plan_digest=self._run_info.plan_digest,
                generation=self._runtime.snapshot.generation,
            )
            revocables.extend(cast(_RevocableGrant, value) for value in planning.values())
            applied_frame_grant = _ControlAuditGrant(
                lambda: self._control.audit_hub,
                token,
                instance,
                kinds=frozenset({ControlAuditKind.APPLIED_FRAME}),
            )
            revocables.append(applied_frame_grant)
            grant = ApplicationServiceGrant(
                authority=canonical_authority,
                control=control_grant,
                targets=target_grant,
                descriptors=descriptors,
                scene=planning["scene.query"],
                frames=planning["frame.query"],
                geometry=planning["scene.geometry"],
                applied_frames=applied_frame_grant,
            )
            self._application_record = _GrantRecord(
                instance=instance,
                role="application",
                token=token,
                resources=tuple(revocables),
                resources_by_service=(),
                services=grant,
            )
            return grant

    async def revoke_application(
        self,
        reason: str = "application terminal cleanup",
        *,
        deadline: float | None = None,
    ) -> None:
        """Fence and revoke the exact core-owned direct-application principal."""

        canonical_reason = _revoke_reason(reason)
        absolute = _absolute_deadline(deadline, self._revoke_timeout_seconds, "application revocation deadline")
        with self._lock:
            record = self._application_record
            if record is None:
                return
            if record.revoke_task is None:
                # Token transition is synchronous: after this lock is released,
                # no new scoped application operation can pass its authority gate.
                record.token.begin(canonical_reason)
                record.revoke_task = asyncio.create_task(
                    self._revoke_record(record, absolute),
                    name="fastsim-service-revoke:fastsim.application",
                )
                record.revoke_task.add_done_callback(_consume_revoke_outcome)
            task = record.revoke_task
        await _await_revoke_task(task, absolute, "application service revocation")

    async def revoke_role(
        self,
        role: str,
        reason: str,
        *,
        deadline: float | None = None,
    ) -> None:
        """Revoke every instance of one role in reverse ASCII startup order."""

        canonical_reason = _revoke_reason(reason)
        absolute = _absolute_deadline(deadline, self._revoke_timeout_seconds, "role revocation deadline")
        with self._lock:
            instances = tuple(
                sorted(
                    (record.instance for record in self._records.values() if record.role == role),
                    key=str.encode,
                    reverse=True,
                )
            )
        failures: list[Exception] = []
        for instance in instances:
            try:
                await self._revoke_instance_at(instance, canonical_reason, absolute)
            except Exception as error:
                failures.append(error)
        if failures:
            raise ExceptionGroup(f"role {role!r} service revocation failed", failures)

    async def revoke_terminal_instance(self, instance: str, reason: str, deadline: float) -> None:
        """Terminal-only exact-instance revocation in Host-provided order."""

        absolute = _absolute_deadline(deadline, self._revoke_timeout_seconds, "terminal revocation deadline")
        await self._revoke_instance_at(instance, _revoke_reason(reason), absolute)

    async def restrict_interfaces_to_terminal_observer(self, *, deadline: float | None = None) -> None:
        """Drop mutation/nonterminal services while retaining declared read lanes."""

        retained = frozenset(
            {
                "observations",
                CONTROL_AUDIT_SERVICE_KEY,
                EVENT_SUBSCRIBE_SERVICE_KEY,
                RUN_LIFECYCLE_SERVICE_KEY,
                RUN_MANIFEST_SERVICE_KEY,
            }
        )
        await self._revoke_role_services(
            "interface",
            lambda name: name not in retained,
            deadline=deadline,
        )
        with self._lock:
            lifecycle_grants = tuple(
                resource
                for record in self._records.values()
                if record.role == "interface"
                for name, resource in record.resources_by_service
                if name == RUN_LIFECYCLE_SERVICE_KEY
            )
        for grant in lifecycle_grants:
            if not isinstance(grant, ScopedRunLifecycleGrant):
                raise RuntimeError("interface run.lifecycle grant has an invalid terminal projection")
            grant._restrict_to_readonly()

    async def revoke_role_service(
        self,
        role: str,
        service: str,
        *,
        deadline: float | None = None,
    ) -> None:
        """Revoke one already-declared service from every instance of a role."""

        await self._revoke_role_services(role, lambda name: name == service, deadline=deadline)

    async def revoke(
        self,
        instance: str,
        reason: str = "plugin stopped",
        *,
        deadline: float | None = None,
    ) -> None:
        """Irrevocably close one instance's services inside a total wall budget."""

        canonical_reason = _revoke_reason(reason)
        absolute = _absolute_deadline(deadline, self._revoke_timeout_seconds, "service revocation deadline")
        with self._lock:
            record = self._records.get(instance)
            if record is None:
                raise PluginServiceAccessError(
                    service_id="fastsim.plugin-services@1",
                    instance=instance,
                    reason="no service grant exists for this instance",
                ) from None
            if record.revoke_task is None:
                record.token.begin(canonical_reason)
                record.revoke_task = asyncio.create_task(
                    self._revoke_record(record, absolute),
                    name=f"fastsim-service-revoke:{instance}",
                )
                record.revoke_task.add_done_callback(_consume_revoke_outcome)
            task = record.revoke_task
        if task.done():
            task.result()
            return
        try:
            await _await_revoke_task(task, absolute, f"service grant {instance!r} revocation")
        except ExceptionGroup:
            raise
        except Exception as error:
            raise ExceptionGroup(f"service grant {instance!r} revocation failed", [error]) from None

    async def _revoke_instance_at(self, instance: str, reason: str, deadline: float) -> None:
        with self._lock:
            record = self._records.get(instance)
            if record is None:
                return
            if record.revoke_task is None:
                record.token.begin(reason)
                record.revoke_task = asyncio.create_task(
                    self._revoke_record(record, deadline),
                    name=f"fastsim-service-revoke:{instance}",
                )
                record.revoke_task.add_done_callback(_consume_revoke_outcome)
            task = record.revoke_task
        await _await_revoke_task(task, deadline, f"service grant {instance!r} revocation")

    async def _revoke_role_services(
        self,
        role: str,
        selected: Callable[[str], bool],
        *,
        deadline: float | None,
    ) -> None:
        absolute = _absolute_deadline(deadline, self._revoke_timeout_seconds, "partial role revocation deadline")
        with self._lock:
            records = tuple(
                sorted(
                    (record for record in self._records.values() if record.role == role),
                    key=lambda item: item.instance.encode(),
                    reverse=True,
                )
            )
        failures: list[Exception] = []
        for record in records:
            for name, resource in reversed(record.resources_by_service):
                if not selected(name):
                    continue
                try:
                    await _await_revocable(resource, absolute, f"role {role!r} service {name!r} revocation")
                except Exception as error:
                    failures.append(error)
        if failures:
            raise ExceptionGroup(f"role {role!r} partial service revocation failed", failures)

    async def revoke_all(
        self,
        reason: str = "plugin host stopped",
        *,
        deadline: float | None = None,
    ) -> None:
        """Revoke every catalog in reverse grant order under one wall budget."""

        canonical_reason = _revoke_reason(reason)
        absolute = _absolute_deadline(deadline, self._revoke_timeout_seconds, "revoke_all deadline")
        tasks: list[asyncio.Task[None]] = []
        failures: list[Exception] = []
        predecessor: asyncio.Task[None] | None = None
        with self._lock:
            records = tuple(self._records.values())
            if self._application_record is not None:
                records = (self._application_record, *records)
            records = tuple(reversed(records))
            for record in records:
                if record.revoke_task is None:
                    record.token.begin(canonical_reason)
                    record.revoke_task = asyncio.create_task(
                        self._revoke_after(record, predecessor, absolute),
                        name=f"fastsim-service-revoke:{record.instance}",
                    )
                    record.revoke_task.add_done_callback(_consume_revoke_outcome)
                task = record.revoke_task
                if task.done():
                    try:
                        task.result()
                    except Exception as error:
                        failures.append(error)
                    continue
                predecessor = task
                tasks.append(task)
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=_remaining(absolute))
            for task in done:
                try:
                    task.result()
                except Exception as error:
                    failures.append(error)
            if pending:
                for task in pending:
                    task.cancel()
                failures.append(TimeoutError("service revocation exceeded the shared absolute deadline"))
        if failures:
            raise ExceptionGroup("one or more plugin service revocations failed", failures)

    def synchronize_planning_generation(
        self,
        generation: int,
        timeout: float | None = None,
    ) -> None:
        """Wait for the mapped root and invalidate every old-generation lease."""

        if type(generation) is not int or generation <= 0:
            raise TypeError("planning generation must be a positive exact integer")
        normalized_timeout = _normalize_optional_timeout(timeout, "planning synchronization timeout")
        with self._lock:
            if self._closed:
                raise RuntimeError("service broker is closed")
            provider = self._planning_reads
            records = tuple(self._records.values())
            if self._application_record is not None:
                records = (self._application_record, *records)
        started = time.monotonic()
        if provider is not None:
            provider.synchronize_generation(generation, normalized_timeout)
        deadline = math.inf if normalized_timeout is None else started + normalized_timeout
        failures: list[Exception] = []
        for record in records:
            for resource in record.resources:
                synchronize = getattr(resource, "_synchronize_generation", None)
                if callable(synchronize):
                    try:
                        synchronize(generation, deadline)
                    except Exception as error:
                        failures.append(error)
        if failures:
            raise ExceptionGroup("planning generation synchronization failed", failures)

    async def close(
        self,
        reason: str = "service broker closed",
        *,
        deadline: float | None = None,
    ) -> None:
        absolute = _absolute_deadline(deadline, self._revoke_timeout_seconds, "service broker close deadline")
        with self._lock:
            if self._closed:
                return
            self._closed = True
        failures: list[Exception] = []
        try:
            await self.revoke_all(reason, deadline=absolute)
        except Exception as error:
            failures.append(error)
        provider = self._planning_reads
        if provider is not None:
            if _remaining(absolute) <= 0.0:
                failures.append(TimeoutError("planning provider close had no global terminal budget remaining"))
            else:
                try:
                    provider.close()
                except Exception as error:
                    failures.append(error)
        if failures:
            raise ExceptionGroup("service broker close failed", failures)

    async def _revoke_after(
        self,
        record: _GrantRecord,
        predecessor: asyncio.Task[None] | None,
        deadline: float,
    ) -> None:
        if predecessor is not None:
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(predecessor)
        await self._revoke_record(record, deadline)

    async def _revoke_record(self, record: _GrantRecord, deadline: float) -> None:
        failures: list[Exception] = []
        try:
            for resource in reversed(record.resources):
                try:
                    await resource._revoke(deadline)
                except Exception as error:
                    failures.append(error)
        finally:
            record.token.finish()
        if failures:
            raise ExceptionGroup(f"service grant {record.instance!r} revocation failed", failures)


def _validated_access(
    binding: PluginBinding,
) -> tuple[FrozenDict[str, object], tuple[str, ...], tuple[str, ...]]:
    access = binding.access
    if not {"control", "observe", "services"} <= frozenset(access) or frozenset(access) - {
        "control",
        "observe",
        "services",
        "planning",
    }:
        raise PluginServiceAccessError(
            service_id="fastsim.plugin-services@1",
            instance=binding.instance,
            reason="compiled access must contain exactly services/control/observe",
        ) from None
    control = access.get("control")
    observe = access.get("observe")
    services = access.get("services")
    if not isinstance(control, FrozenDict):
        raise PluginServiceAccessError(
            service_id=CONTROL_SERVICE_ID,
            instance=binding.instance,
            reason="compiled control access is not an immutable role mapping",
        ) from None
    for role, groups in control.items():
        if type(role) is not str or _SCOPE_NAME.fullmatch(role) is None:
            raise PluginServiceAccessError(
                service_id=CONTROL_SERVICE_ID,
                instance=binding.instance,
                reason="compiled control roles must be stable exact strings",
            ) from None
        if (
            not isinstance(groups, tuple)
            or any(type(group) is not str or _SCOPE_NAME.fullmatch(group) is None for group in groups)
            or len(set(groups)) != len(groups)
        ):
            raise PluginServiceAccessError(
                service_id=CONTROL_SERVICE_ID,
                instance=binding.instance,
                reason=f"compiled control role {role!r} must contain unique stable group names",
            ) from None
    if not isinstance(observe, tuple) or any(
        type(channel) is not str or _SCOPE_NAME.fullmatch(channel) is None for channel in observe
    ):
        raise PluginServiceAccessError(
            service_id=OBSERVATION_SERVICE_ID,
            instance=binding.instance,
            reason="compiled observation access is not an immutable channel tuple",
        ) from None
    if not isinstance(services, tuple) or any(
        type(service) is not str or _SCOPE_NAME.fullmatch(service) is None for service in services
    ):
        raise PluginServiceAccessError(
            service_id="fastsim.plugin-services@1",
            instance=binding.instance,
            reason="compiled explicit services are not an immutable name tuple",
        ) from None
    if len(set(observe)) != len(observe) or len(set(services)) != len(services):
        raise PluginServiceAccessError(
            service_id="fastsim.plugin-services@1",
            instance=binding.instance,
            reason="compiled service and observation scopes must not contain duplicates",
        ) from None
    _validate_access_within_requirements(
        binding,
        control=control,
        observe=observe,
        services=services,
    )
    return control, observe, services


def _validated_media_channels(binding: PluginBinding) -> tuple[str, ...]:
    raw = binding.requirements.get("media_demand")
    if not isinstance(raw, tuple) or not raw:
        raise PluginServiceAccessError(
            service_id=MEDIA_SERVICE_ID,
            instance=binding.instance,
            reason="media access requires a non-empty locked media demand",
        ) from None
    channels: list[str] = []
    for item in raw:
        if not isinstance(item, FrozenDict):
            raise PluginServiceAccessError(
                service_id=MEDIA_SERVICE_ID,
                instance=binding.instance,
                reason="locked media demand is invalid",
            ) from None
        channel = item.get("source_channel")
        if type(channel) is not str or _SCOPE_NAME.fullmatch(channel) is None:
            raise PluginServiceAccessError(
                service_id=MEDIA_SERVICE_ID,
                instance=binding.instance,
                reason="locked media source channel is invalid",
            ) from None
        channels.append(channel)
    if len(set(channels)) != len(channels):
        raise PluginServiceAccessError(
            service_id=MEDIA_SERVICE_ID,
            instance=binding.instance,
            reason="locked media demand contains duplicate source channels",
        ) from None
    return tuple(channels)


def _control_target_descriptors(
    binding: PluginBinding,
    control_scope: FrozenDict[str, object],
    control: ControlService,
) -> tuple[ControlTargetDescriptor, ...]:
    descriptors: list[ControlTargetDescriptor] = []
    for role, groups in sorted(control_scope.items()):
        entity = binding.bindings.get(role)
        if type(role) is not str or type(entity) is not str or not isinstance(groups, tuple):
            raise TypeError("compiled control target binding is invalid")
        for group in sorted(groups):
            if type(group) is not str:
                raise TypeError("compiled control target resource group is invalid")
            descriptors.append(
                _control_target_descriptor(
                    role,
                    ActuatorResource(EntityId(entity), ResourceGroupId(group)),
                    control,
                )
            )
    return tuple(descriptors)


def _control_target_descriptor(
    role: str,
    resource: ActuatorResource,
    control: ControlService,
) -> ControlTargetDescriptor:
    capability = control.describe_target(resource)
    command_spaces = tuple(
        ControlCommandSpaceDescriptor(
            command_space_id=item.command_space_id.value,
            controller_ids=tuple(controller_id.value for controller_id in item.controller_ids),
            axes=tuple(ControlAxisDescriptor(name=axis.name, units=axis.units) for axis in item.axes),
            unit_rule=item.unit_rule.value,
            supports_linear=item.supports_linear,
            frame_requirement=item.frame_requirement.value,
            allowed_frames=item.allowed_frames,
            default_frame=item.default_frame,
            required_semantics=MappingProxyType(dict(item.required_semantics)),
        )
        for item in capability.command_spaces
    )
    return ControlTargetDescriptor(
        binding_role=role,
        entity_id=capability.resource.entity_id.value,
        resource_group=capability.resource.group.value,
        controller_ids=tuple(item.value for item in capability.controller_ids),
        controller_executions=tuple(
            ControlControllerExecutionDescriptor(
                controller_id=item.controller_id.value,
                terminal_policies=tuple(policy.value for policy in item.terminal_policies),
                supports_convergence=item.supports_convergence,
            )
            for item in capability.controller_executions
        ),
        command_space_ids=tuple(item.command_space_id for item in command_spaces),
        command_spaces=command_spaces,
        max_command_rate_hz=capability.max_command_rate_hz,
        embedded_base_joints=(
            None
            if capability.embedded_base_joints is None
            else ControlEmbeddedBaseJointDescriptor(
                declaration_id=capability.embedded_base_joints.declaration_id,
                physical_joint_names=capability.embedded_base_joints.physical_joint_names,
                units=capability.embedded_base_joints.units,
                supported_models=capability.embedded_base_joints.supported_models,
                controller_id=capability.embedded_base_joints.controller.value,
            )
        ),
    )


def _validated_application_precedence(plan: ExecutionPlan) -> tuple[str, ...]:
    """Validate the locked producer order before assigning core authority."""

    value = plan.control.get("precedence")
    if not isinstance(value, tuple) or any(type(item) is not str or not item for item in value):
        raise PluginServiceAccessError(
            service_id=CONTROL_SERVICE_ID,
            instance="fastsim.application",
            reason="control.precedence is not a locked tuple of plugin instance names",
        ) from None
    precedence = tuple(value)
    if len(set(precedence)) != len(precedence):
        raise PluginServiceAccessError(
            service_id=CONTROL_SERVICE_ID,
            instance="fastsim.application",
            reason="control.precedence contains duplicate plugin instances",
        ) from None

    producers: set[str] = set()
    for instance in sorted(plan.plugins, key=str.encode):
        binding = PluginBinding.from_plan(plan, instance)
        control_scope, _, _ = _validated_access(binding)
        if any(isinstance(groups, tuple) and bool(groups) for groups in control_scope.values()):
            producers.add(instance)
    if set(precedence) != producers:
        missing = sorted(producers - set(precedence), key=str.encode)
        unexpected = sorted(set(precedence) - producers, key=str.encode)
        details: list[str] = []
        if missing:
            details.append(f"missing producers: {', '.join(missing)}")
        if unexpected:
            details.append(f"non-producers: {', '.join(unexpected)}")
        raise PluginServiceAccessError(
            service_id=CONTROL_SERVICE_ID,
            instance="fastsim.application",
            reason=f"control.precedence does not exactly cover control producers ({'; '.join(details)})",
        ) from None
    return precedence


def _reject_application_plugin_overlap(
    plan: ExecutionPlan,
    application_resources: tuple[ActuatorResource, ...],
) -> None:
    allowed = set(application_resources)
    overlaps: list[str] = []
    for instance in sorted(plan.plugins, key=str.encode):
        binding = PluginBinding.from_plan(plan, instance)
        control_scope, _, _ = _validated_access(binding)
        for role, groups in control_scope.items():
            entity = binding.bindings.get(role)
            if type(entity) is not str or not isinstance(groups, tuple):
                continue
            for group in groups:
                if ActuatorResource(EntityId(entity), ResourceGroupId(group)) in allowed:
                    overlaps.append(f"{instance}:{role}/{group}")
    if overlaps:
        joined = ", ".join(overlaps[:16])
        raise PluginServiceAccessError(
            service_id=CONTROL_SERVICE_ID,
            instance="fastsim.application",
            reason=f"direct application control overlaps configured control producers: {joined}",
        ) from None


def _validate_access_within_requirements(
    binding: PluginBinding,
    *,
    control: FrozenDict[str, object],
    observe: tuple[str, ...],
    services: tuple[str, ...],
) -> None:
    required_control = binding.requirements.get("control_groups")
    required_observe = binding.requirements.get("observation_channels")
    required_services = binding.requirements.get("services")
    if not isinstance(required_control, FrozenDict):
        raise PluginServiceAccessError(
            service_id="fastsim.plugin-services@1",
            instance=binding.instance,
            reason="compiled requirements control_groups is not an immutable role mapping",
        ) from None
    if not isinstance(required_observe, tuple) or any(type(channel) is not str for channel in required_observe):
        raise PluginServiceAccessError(
            service_id=OBSERVATION_SERVICE_ID,
            instance=binding.instance,
            reason="compiled requirement observation_channels is not an immutable string tuple",
        ) from None
    if not isinstance(required_services, tuple) or any(type(service) is not str for service in required_services):
        raise PluginServiceAccessError(
            service_id="fastsim.plugin-services@1",
            instance=binding.instance,
            reason="compiled requirement services is not an immutable string tuple",
        ) from None
    if not set(observe).issubset(required_observe):
        raise PluginServiceAccessError(
            service_id=OBSERVATION_SERVICE_ID,
            instance=binding.instance,
            reason="compiled observation access exceeds the locked Plugin requirements",
        ) from None
    if not set(services).issubset(required_services):
        raise PluginServiceAccessError(
            service_id="fastsim.plugin-services@1",
            instance=binding.instance,
            reason="compiled explicit service scope exceeds the locked Plugin requirements",
        ) from None
    for role, groups in control.items():
        allowed = required_control.get(role)
        if not isinstance(allowed, tuple) or any(type(group) is not str for group in allowed):
            raise PluginServiceAccessError(
                service_id=CONTROL_SERVICE_ID,
                instance=binding.instance,
                reason=f"compiled control role {role!r} is absent from the locked Plugin requirements",
            ) from None
        assert isinstance(groups, tuple)
        if not set(groups).issubset(allowed):
            raise PluginServiceAccessError(
                service_id=CONTROL_SERVICE_ID,
                instance=binding.instance,
                reason=f"compiled control role {role!r} exceeds the locked Plugin requirements",
            ) from None


def _validate_requested_services(
    instance: str,
    requested: tuple[str, ...],
    *,
    role: str,
    has_output: bool,
    has_control: bool,
    has_observations: bool,
    has_media: bool,
    has_artifacts: bool,
    has_scenario_inputs: bool,
    requires_scenario_inputs: bool,
    has_fluid_audit: bool,
    has_fluid_emitters: bool,
    has_fluid_replay: bool,
    has_render_state_apply: bool,
    has_render_state_capture: bool,
    has_scene_command: bool,
    has_visualization: bool,
    has_checkpoint: bool,
) -> None:
    unknown = sorted(set(requested) - _SUPPORTED_EXPLICIT_SERVICES)
    if unknown:
        raise PluginServiceAccessError(
            service_id="fastsim.plugin-services@1",
            instance=instance,
            reason=f"unsupported explicit service: {', '.join(unknown)}",
        ) from None
    if FLUID_EMITTER_SERVICE_KEY in requested and not has_fluid_emitters:
        raise PluginServiceAccessError(
            service_id=FLUID_EMITTER_SERVICE_ID,
            instance=instance,
            reason="fluid.emitters requires at least one particle-fluid scene entity",
        ) from None
    if FLUID_AUDIT_SERVICE_KEY in requested and not has_fluid_audit:
        raise PluginServiceAccessError(
            service_id=FLUID_AUDIT_SERVICE_ID,
            instance=instance,
            reason="fluid.audit requires an active particle-fluid audit source",
        ) from None
    if FLUID_REPLAY_SERVICE_KEY in requested and not has_fluid_replay:
        raise PluginServiceAccessError(
            service_id=FLUID_REPLAY_SERVICE_ID,
            instance=instance,
            reason="fluid.replay requires an active particle-fluid replay target",
        ) from None
    if RENDER_STATE_CAPTURE_SERVICE_KEY in requested and not has_render_state_capture:
        raise PluginServiceAccessError(
            service_id=RENDER_STATE_CAPTURE_SERVICE_ID,
            instance=instance,
            reason="render.state.capture requires an active recorded render-state source",
        ) from None
    if RENDER_STATE_APPLY_SERVICE_KEY in requested and not has_render_state_apply:
        raise PluginServiceAccessError(
            service_id=RENDER_STATE_APPLY_SERVICE_ID,
            instance=instance,
            reason="render.state.apply requires an active recorded render-state target",
        ) from None
    if SCENE_COMMAND_SERVICE_KEY in requested and not has_scene_command:
        raise PluginServiceAccessError(
            service_id=SCENE_COMMAND_SERVICE_ID,
            instance=instance,
            reason="scene.command requires an active Runtime scene command service",
        ) from None
    if VISUALIZATION_SERVICE_KEY in requested and not has_visualization:
        raise PluginServiceAccessError(
            service_id=VISUALIZATION_SERVICE_ID,
            instance=instance,
            reason="visualization requires an active Runtime visualization service",
        ) from None
    if CHECKPOINT_SERVICE_KEY in requested and not has_checkpoint:
        raise PluginServiceAccessError(
            service_id=CHECKPOINT_SERVICE_ID,
            instance=instance,
            reason="checkpoint requires an active Runtime checkpoint service",
        ) from None
    restricted_record_services = {CONTROL_AUDIT_SERVICE_KEY, EVENT_SUBSCRIBE_SERVICE_KEY}
    disallowed = (
        sorted(set(requested) & restricted_record_services) if role not in {"data_consumer", "interface"} else []
    )
    if disallowed:
        raise PluginServiceAccessError(
            service_id="fastsim.plugin-services@1",
            instance=instance,
            reason=f"plugin role {role!r} cannot receive: {', '.join(disallowed)}",
        ) from None
    if FLUID_AUDIT_SERVICE_KEY in requested and role != "data_consumer":
        raise PluginServiceAccessError(
            service_id="fastsim.plugin-services@1",
            instance=instance,
            reason=f"plugin role {role!r} cannot receive: {FLUID_AUDIT_SERVICE_KEY}",
        ) from None
    if FLUID_REPLAY_SERVICE_KEY in requested and role != "control_producer":
        raise PluginServiceAccessError(
            service_id="fastsim.plugin-services@1",
            instance=instance,
            reason=f"plugin role {role!r} cannot receive: {FLUID_REPLAY_SERVICE_KEY}",
        ) from None
    if RENDER_STATE_CAPTURE_SERVICE_KEY in requested and role != "data_consumer":
        raise PluginServiceAccessError(
            service_id="fastsim.plugin-services@1",
            instance=instance,
            reason=f"plugin role {role!r} cannot receive: {RENDER_STATE_CAPTURE_SERVICE_KEY}",
        ) from None
    if RENDER_STATE_APPLY_SERVICE_KEY in requested and role != "control_producer":
        raise PluginServiceAccessError(
            service_id="fastsim.plugin-services@1",
            instance=instance,
            reason=f"plugin role {role!r} cannot receive: {RENDER_STATE_APPLY_SERVICE_KEY}",
        ) from None
    if RUN_OUTPUT_SERVICE_KEY in requested and role != "data_consumer":
        raise PluginServiceAccessError(
            service_id=RUN_OUTPUT_SERVICE_ID,
            instance=instance,
            reason="run.output is available only to data_consumer plugins",
        ) from None
    if RUN_OUTPUT_SERVICE_KEY in requested and not has_output:
        raise PluginServiceAccessError(
            service_id=RUN_OUTPUT_SERVICE_ID,
            instance=instance,
            reason="run.output requires a trusted deployment output policy",
        ) from None
    if "control" in requested and not has_control:
        raise PluginServiceAccessError(
            service_id=CONTROL_SERVICE_ID,
            instance=instance,
            reason="the explicit control key cannot create an empty control grant",
        ) from None
    if "control.targets" in requested and not has_control:
        raise PluginServiceAccessError(
            service_id=CONTROL_TARGET_SERVICE_ID,
            instance=instance,
            reason="the explicit control.targets key cannot create an empty control grant",
        ) from None
    if PLANNING_CAPTURE_SERVICE_KEY in requested and (
        not has_control or "control.targets" not in requested or "control" not in requested
    ):
        raise PluginServiceAccessError(
            service_id=PLANNING_CAPTURE_SERVICE_ID,
            instance=instance,
            reason="planning.capture requires explicit control and control.targets access",
        ) from None
    if "observations" in requested and not has_observations:
        raise PluginServiceAccessError(
            service_id=OBSERVATION_SERVICE_ID,
            instance=instance,
            reason="the explicit observations key cannot create an empty observation grant",
        ) from None
    if MEDIA_SERVICE_KEY in requested and not has_media:
        raise PluginServiceAccessError(
            service_id=MEDIA_SERVICE_ID,
            instance=instance,
            reason="media requires an active encoded media producer",
        ) from None
    if "artifact.read" in requested and not has_artifacts:
        raise PluginServiceAccessError(
            service_id=ARTIFACT_READ_SERVICE_ID,
            instance=instance,
            reason="the explicit artifact.read key cannot create an empty artifact grant",
        ) from None
    if SCENARIO_READ_SERVICE_KEY in requested and not has_scenario_inputs:
        raise PluginServiceAccessError(
            service_id=SCENARIO_READ_SERVICE_ID,
            instance=instance,
            reason="the scenario.read key cannot create an empty Scenario-section grant",
        ) from None
    if requires_scenario_inputs and SCENARIO_READ_SERVICE_KEY not in requested:
        raise PluginServiceAccessError(
            service_id=SCENARIO_READ_SERVICE_ID,
            instance=instance,
            reason="required Scenario inputs cannot be granted without scenario.read access",
        ) from None


def _validated_scenario_inputs(plan: ExecutionPlan, binding: PluginBinding) -> dict[str, str]:
    sections = ("scene", "behavior", "evaluation")
    modes = frozenset({"required", "optional", "none"})
    declared = binding.requirements.get("scenario_inputs")
    if declared is None:
        locked: dict[str, str] = {}
    elif not isinstance(declared, FrozenDict) or frozenset(declared) != frozenset(sections):
        raise PluginServiceAccessError(
            service_id=SCENARIO_READ_SERVICE_ID,
            instance=binding.instance,
            reason="compiled scenario_inputs must contain exactly scene, behavior, and evaluation",
        ) from None
    else:
        locked = {}
        for section in sections:
            mode = declared.get(section)
            if type(mode) is not str or mode not in modes:
                raise PluginServiceAccessError(
                    service_id=SCENARIO_READ_SERVICE_ID,
                    instance=binding.instance,
                    reason=f"compiled scenario_inputs.{section} has an invalid mode",
                ) from None
            locked[section] = mode

    component = next(
        (
            item
            for item in plan.components
            if item.kind == "plugin"
            and item.identity == binding.plugin_id
            and item.version == binding.plugin_version
            and item.variant == binding.variant
            and item.manifest_sha256 == binding.manifest_sha256
        ),
        None,
    )
    if component is None:
        raise PluginServiceAccessError(
            service_id=SCENARIO_READ_SERVICE_ID,
            instance=binding.instance,
            reason="compiled Plugin does not join an exact locked component release",
        ) from None
    plugin_semantics = component.semantics.get("plugin")
    if not isinstance(plugin_semantics, FrozenDict):
        raise PluginServiceAccessError(
            service_id=SCENARIO_READ_SERVICE_ID,
            instance=binding.instance,
            reason="locked Plugin semantics are malformed",
        ) from None
    if "scenario_inputs" not in plugin_semantics:
        expected: dict[str, str] = {}
    else:
        manifest_value = plugin_semantics.get("scenario_inputs")
        if not isinstance(manifest_value, FrozenDict) or any(section not in sections for section in manifest_value):
            raise PluginServiceAccessError(
                service_id=SCENARIO_READ_SERVICE_ID,
                instance=binding.instance,
                reason="locked Plugin scenario_inputs declaration is malformed",
            ) from None
        expected = {}
        for section in sections:
            mode = manifest_value.get(section, "none")
            if type(mode) is not str or mode not in modes:
                raise PluginServiceAccessError(
                    service_id=SCENARIO_READ_SERVICE_ID,
                    instance=binding.instance,
                    reason=f"locked Plugin scenario_inputs.{section} has an invalid mode",
                ) from None
            expected[section] = mode
    if locked != expected:
        raise PluginServiceAccessError(
            service_id=SCENARIO_READ_SERVICE_ID,
            instance=binding.instance,
            reason="compiled scenario_inputs differ from the exact locked Plugin Manifest",
        ) from None
    return locked


def _scenario_read_grant(
    plan: ExecutionPlan,
    binding: PluginBinding,
    scenario_inputs: Mapping[str, str],
    token: _RevocationToken,
    *,
    run_id: str,
) -> _ScenarioReadGrant:
    source = plan.scenario.source
    if not isinstance(source, FrozenDict):
        raise PluginServiceAccessError(
            service_id=SCENARIO_READ_SERVICE_ID,
            instance=binding.instance,
            reason="locked Scenario source is not an immutable mapping",
        ) from None
    source_kind = source.get("kind")
    selected: ScenarioComponentSelection | None
    if source_kind == "inline":
        if frozenset(source) != {"kind", "authoring_path"} or source.get("authoring_path") != "scenario":
            raise PluginServiceAccessError(
                service_id=SCENARIO_READ_SERVICE_ID,
                instance=binding.instance,
                reason="locked inline Scenario source identity is malformed",
            ) from None
        selected = None
    elif source_kind == "component":
        expected_fields = {"kind", "identity", "requested", "version", "variant", "manifest_sha256"}
        if frozenset(source) != expected_fields or any(
            type(source.get(field)) is not str for field in expected_fields - {"kind"}
        ):
            raise PluginServiceAccessError(
                service_id=SCENARIO_READ_SERVICE_ID,
                instance=binding.instance,
                reason="locked Scenario component source identity is malformed",
            ) from None
        try:
            selected = ScenarioComponentSelection(
                identity=source["identity"],
                requested=source["requested"],
                version=source["version"],
                variant=source["variant"],
                manifest_sha256=source["manifest_sha256"],
            )
        except (KeyError, TypeError, ValueError) as error:
            raise PluginServiceAccessError(
                service_id=SCENARIO_READ_SERVICE_ID,
                instance=binding.instance,
                reason=f"locked Scenario component identity is malformed: {type(error).__name__}",
            ) from None
        selected_release = next(
            (
                item
                for item in plan.components
                if item.kind == "scenario"
                and item.identity == selected.identity
                and item.requested == selected.requested
                and item.version == selected.version
                and item.variant == selected.variant
                and item.manifest_sha256 == selected.manifest_sha256
            ),
            None,
        )
        if selected_release is None:
            raise PluginServiceAccessError(
                service_id=SCENARIO_READ_SERVICE_ID,
                instance=binding.instance,
                reason="locked Scenario source does not join an exact Scenario component release",
            ) from None
    else:
        raise PluginServiceAccessError(
            service_id=SCENARIO_READ_SERVICE_ID,
            instance=binding.instance,
            reason="locked Scenario source kind is invalid",
        ) from None
    try:
        identity = ScenarioIdentity(
            run_id=run_id,
            plan_digest=plan.digest,
            scenario_digest=plan.scenario.digest,
            source_kind=str(source_kind),
            selected_component=selected,
        )
    except (TypeError, ValueError) as error:
        raise PluginServiceAccessError(
            service_id=SCENARIO_READ_SERVICE_ID,
            instance=binding.instance,
            reason=f"locked Scenario identity is malformed: {type(error).__name__}",
        ) from None

    values = {
        ScenarioSection.SCENE: plan.scenario.scene,
        ScenarioSection.BEHAVIOR: plan.scenario.behavior,
        ScenarioSection.EVALUATION: plan.scenario.evaluation,
    }
    authorized: dict[ScenarioSection, FrozenDict[str, object] | None] = {}
    for section in ScenarioSection:
        mode = scenario_inputs.get(section.value, "none")
        if mode == "none":
            continue
        value = values[section]
        if mode == "required" and value is None:
            raise PluginServiceAccessError(
                service_id=SCENARIO_READ_SERVICE_ID,
                instance=binding.instance,
                reason=f"required Scenario section {section.value!r} is absent",
            ) from None
        authorized[section] = value
    return _ScenarioReadGrant(identity, authorized, token)


def _filter_snapshot(snapshot: ObservationSnapshot, allowed: frozenset[str]) -> ObservationSnapshot:
    return replace(snapshot, values={key: value for key, value in snapshot.values.items() if key in allowed})


@dataclass(slots=True)
class _PayloadBudget:
    nodes: int = 0
    text_bytes: int = 0


def _freeze_event_payload(payload: Mapping[str, object]) -> Mapping[str, object]:
    if type(payload) not in {dict, _FROZEN_MAPPING_TYPE}:
        raise TypeError("plugin event payload must be an exact dict or immutable mapping")
    budget = _PayloadBudget()
    frozen = _freeze_event_value(payload, depth=0, budget=budget)
    assert type(frozen) is _FROZEN_MAPPING_TYPE
    return frozen


def _freeze_event_value(value: object, *, depth: int, budget: _PayloadBudget) -> object:
    if depth > _EVENT_PAYLOAD_DEPTH:
        raise ValueError(f"plugin event payload exceeds maximum depth {_EVENT_PAYLOAD_DEPTH}")
    budget.nodes += 1
    if budget.nodes > _EVENT_PAYLOAD_NODES:
        raise ValueError(f"plugin event payload exceeds maximum node count {_EVENT_PAYLOAD_NODES}")

    value_type = type(value)
    if value is None or value_type is bool:
        return value
    if value_type is int:
        if abs(value).bit_length() > _EVENT_PAYLOAD_INTEGER_BITS:
            raise ValueError("plugin event payload integer is too large")
        return value
    if value_type is float:
        if not math.isfinite(value):
            raise ValueError("plugin event payload floats must be finite")
        return value
    if value_type is str:
        _consume_text(value, budget)
        return value
    if value_type in {list, tuple}:
        return tuple(_freeze_event_value(item, depth=depth + 1, budget=budget) for item in value)
    if value_type in {dict, _FROZEN_MAPPING_TYPE}:
        items = tuple(value.items())
        result: dict[str, object] = {}
        for key, item in items:
            if type(key) is not str:
                raise TypeError("plugin event payload mappings require exact string keys")
            _consume_text(key, budget)
            result[key] = _freeze_event_value(item, depth=depth + 1, budget=budget)
        return MappingProxyType(result)
    raise TypeError(f"plugin event payload type {value_type.__name__!r} is not portable")


def _consume_text(value: str, budget: _PayloadBudget) -> None:
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise ValueError("plugin event payload text must be valid UTF-8") from error
    budget.text_bytes += size
    if budget.text_bytes > _EVENT_PAYLOAD_TEXT_BYTES:
        raise ValueError(f"plugin event payload exceeds {_EVENT_PAYLOAD_TEXT_BYTES} UTF-8 bytes")


def _canonical_event_topic(topic: object) -> str:
    if type(topic) is not str or not topic or len(topic) > _EVENT_TOPIC_LENGTH or _EVENT_TOPIC.fullmatch(topic) is None:
        raise ValueError("plugin event topic must be a stable bounded local ASCII identifier")
    return topic


def _positive_seconds(value: object, label: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise TypeError(f"{label} must be finite and positive")
    result = float(value)
    if not math.isfinite(result) or result <= 0.0:
        raise ValueError(f"{label} must be finite and positive")
    return result


def _normalize_optional_timeout(value: object | None, label: str) -> float | None:
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise TypeError(f"{label} must be finite and non-negative")
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{label} must be finite and non-negative")
    return result


def _revoke_reason(reason: object) -> str:
    if not isinstance(reason, str):
        raise TypeError("plugin service revocation reason must be a non-empty string")
    result = str.__str__(reason)
    if not result:
        raise ValueError("plugin service revocation reason must be a non-empty string")
    return result[:1024]


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


def _absolute_deadline(value: object, default_timeout: float, label: str) -> float:
    if value is None:
        return time.monotonic() + default_timeout
    if type(value) not in {int, float}:
        raise TypeError(f"{label} must be finite numeric or None")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{label} must be finite numeric or None")
    return result


async def _await_revoke_task(task: asyncio.Task[None], deadline: float, label: str) -> None:
    if task.done():
        task.result()
        return
    done, _ = await asyncio.wait((task,), timeout=_remaining(deadline))
    if not done:
        raise TimeoutError(f"{label} exceeded the shared absolute deadline")
    task.result()


async def _await_revocable(resource: _RevocableGrant, deadline: float, label: str) -> None:
    task = asyncio.create_task(resource._revoke(deadline), name="fastsim-partial-service-revoke")
    task.add_done_callback(_consume_revoke_outcome)
    done, _ = await asyncio.wait((task,), timeout=_remaining(deadline))
    if not done:
        task.cancel()
        raise TimeoutError(f"{label} exceeded the shared absolute deadline")
    task.result()


def _consume_revoke_outcome(task: asyncio.Task[None]) -> None:
    """Consume detached cleanup failures without erasing their terminal result."""

    if task.cancelled():
        return
    with suppress(BaseException):
        task.exception()


__all__ = ("ServiceBroker",)
