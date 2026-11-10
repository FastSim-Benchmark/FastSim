"""Private RuntimeBackend and actuation port over UniRoboSim's public API."""

from __future__ import annotations

import math
import re
import secrets
import threading
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from fractions import Fraction
from hashlib import blake2s
from importlib import import_module, metadata
from time import monotonic_ns, perf_counter_ns
from types import MappingProxyType
from typing import Any, cast

import numpy as np
from unirobosim.api.frozen import FrozenMap
from unirobosim.api.values import ArrayValue

from fastsim._backend_releases import BACKEND_COMPILER_CAPABILITIES
from fastsim._visualization_contract import (
    VisualizationClearResult,
    VisualizationMeshResource,
    VisualizationPrimitive,
    VisualizationPrimitiveKind,
    VisualizationPublishResult,
)
from fastsim.control import (
    ActuatorResource,
    AppliedControlFrame,
    AppliedTrackCommand,
    AuthorityActuationPort,
    ControllerId,
    ResourceSet,
    TerminalPolicy,
)
from fastsim.control.errors import ControlBackendError
from fastsim.plan import ExecutionPlan, content_digest
from fastsim.runtime import (
    RENDER_STATE_WRITE_CAPABILITY,
    SIMULATION_QUERY_PAYLOAD_LIMIT_BYTES,
    ArticulationRenderState,
    AuthorityGuard,
    BackendTick,
    CameraRgbFrame,
    DeformableSnapshot,
    EncodedMediaPayload,
    Freshness,
    GeometryRenderState,
    ObservationMissingError,
    ParticleFluidRenderState,
    DeformableRenderState,
    DeformableRenderTopology,
    ParticleFluidSnapshot,
    RecordedRenderStateEnvelope,
    RenderStateApplyResult,
    RenderStateApplyStatus,
    RenderStateErrorCode,
    RigidRenderState,
    RuntimeInvariantError,
    RuntimeSnapshot,
    SimulationPerformanceSnapshot,
    ThreadAffinityError,
    WorldStateFieldSchema,
    WorldStateValue,
)
from fastsim.runtime._timing import _TimingCounters
from fastsim.runtime._validation import (
    bounded_exception_text,
    bounded_type_name,
    canonical_float,
    canonical_int,
    canonical_string,
)
from fastsim.runtime.scene_command import (
    SCENE_ATTACHMENT_COMMAND_CAPABILITY,
    SCENE_DRAG_COMMAND_CAPABILITY,
    SCENE_POSE_COMMAND_CAPABILITY,
    SceneCommand,
    SceneCommandKind,
    SceneCommandResult,
    SceneCommandStatus,
)

from ._performance import _provider_performance, _set_provider_performance
from ._failure_diagnostics import render_failure_detail
from .asset_validation import LocalArticulationAssetError, validate_local_articulation_asset
from .discovery import PROVIDER_ENTRY_POINT_GROUP, ProviderEntryPoint, ProviderEntryPointSource
from .projection import (
    ProjectedArticulation,
    ProjectedCamera,
    ProjectedDeformable,
    ProjectedParticleFluid,
    ProjectedPhysicalEntity,
    UniRoboSimProjection,
)

_POSITION_CONTROLLER = "joint.passthrough@1"
_POSITION_SPACE = "joint.position@1"
_TRAJECTORY_POINT_SPACE = "joint.trajectory_point@1"
_PHYSICAL_POSITION_SPACES = frozenset({_POSITION_SPACE, _TRAJECTORY_POINT_SPACE})
_LIFECYCLE_TRACE_CAPACITY = 256
_APPLIED_CONTROL_TRACE_CAPACITY = 1024
_AUTHORITY_REJECTION_CAPACITY = 64
_RUNTIME_DIAGNOSTICS_TRACE_CAPACITY = 64
_RUNTIME_DIAGNOSTICS_CAPABILITY = "runtime.diagnostics@1"
_PLANNING_BATCH_READ_LIMIT_BYTES = 512 * 1024 * 1024
_SCENE_COMMAND_SETTLEMENT_LIMIT = 4096
# Controller-done is deliberately based on observed position changes instead
# of backend-reported joint velocities.  Some PhysX/TGS articulations can hold
# an exactly constant position while continuing to report a non-zero velocity.
# Unit-keyed absolute SI thresholds also keep translational virtual joints from
# accidentally inheriting angular tolerances.
_POSITION_CONVERGENCE_TOLERANCE = MappingProxyType({"m": 1.0e-3, "rad": 5.0e-2})
_FINITE_DIFFERENCE_VELOCITY_TOLERANCE = MappingProxyType({"m": 5.0e-3, "rad": 2.0e-2})
_CONVERGENCE_STABLE_TICKS = 3
_DIAGNOSTICS_MAX_DEPTH = 16
_DIAGNOSTICS_MAX_CONTAINER_ITEMS = 1024
_DIAGNOSTICS_MAX_TEXT = 4096
_DIAGNOSTICS_MAX_KEY_TEXT = 256
_DIAGNOSTICS_MAX_INT_BITS = 2048
_PROVIDER_DIAGNOSTICS_MAX_NODES = 4096
# The public snapshot combines two provider-origin graphs with every retained
# internal trace.  One applied-control entry has eight scalar fields and three
# sequences; each sequence can contain at most the portable container limit.
# This formula is the finite worst-case node budget for all traces at capacity,
# plus a conservative fixed allowance for the top-level scalar fields.
_PUBLIC_DIAGNOSTICS_FIXED_NODES = 256
_PUBLIC_DIAGNOSTICS_MAX_NODES = (
    _PUBLIC_DIAGNOSTICS_FIXED_NODES
    + 2 * _PROVIDER_DIAGNOSTICS_MAX_NODES
    + 1
    + _LIFECYCLE_TRACE_CAPACITY
    + 1
    + _APPLIED_CONTROL_TRACE_CAPACITY * (12 + 3 * _DIAGNOSTICS_MAX_CONTAINER_ITEMS)
    + 1
    + _AUTHORITY_REJECTION_CAPACITY * 7
    + 1
    + _RUNTIME_DIAGNOSTICS_TRACE_CAPACITY * 6
)


@dataclass(frozen=True, slots=True)
class _LiveArticulation:
    projected: ProjectedArticulation
    handle: object


@dataclass(frozen=True, slots=True)
class _LiveParticleFluid:
    projected: ProjectedParticleFluid
    handle: object


@dataclass(frozen=True, slots=True)
class _LiveDeformable:
    projected: ProjectedDeformable
    handle: object


@dataclass(frozen=True, slots=True)
class _LiveRigid:
    projected: ProjectedPhysicalEntity
    handle: object


@dataclass(frozen=True, slots=True)
class _LiveCamera:
    projected: ProjectedCamera
    handle: object


@dataclass(frozen=True, slots=True)
class _CapturedArticulationState:
    joint_positions: np.ndarray
    joint_velocities: np.ndarray
    joint_position_units: tuple[str, ...]
    joint_velocity_units: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _PersistentPositionTarget:
    axes: tuple[str, ...]
    values: tuple[float, ...]
    units: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _CheckpointTarget:
    entity_id: str
    group: str
    axes: tuple[str, ...]
    values: tuple[float, ...]
    units: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _AdapterCheckpoint:
    """FastSim adapter state paired with one opaque UniRoboSim checkpoint."""

    world_checkpoint: object
    persistent_targets: tuple[_CheckpointTarget, ...]


@dataclass(frozen=True, slots=True)
class _PositionConvergenceSample:
    tick: int
    positions: tuple[float, ...]
    stable_ticks: int


@dataclass(frozen=True, slots=True)
class _PlanningSceneCapture:
    """One authority-thread capture with the native identity kept private."""

    catalog: object
    state: object
    provider_id: str
    world_id: str
    generation: int
    tick: object


@dataclass(frozen=True, slots=True)
class _PlanningSceneDeltaCapture:
    """One authority-thread delta with its native identity envelope."""

    delta: object
    provider_id: str
    world_id: str
    generation: int
    tick: object


@dataclass(frozen=True, slots=True)
class _PlanningSceneChangedCapture:
    """One native update or legacy delta with an exact authority identity."""

    value: object
    native_change_only: bool
    provider_id: str
    world_id: str
    generation: int
    tick: object


@dataclass(frozen=True, slots=True)
class _PlanningStaticView:
    """One validated immutable catalog revision and its hot lookup indexes."""

    key: tuple[int, int, int, str]
    catalog: Any
    geometry_by_id: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class _RecordedGeometryLayout:
    static_key: tuple[int, int, int, str]
    geometry_ids: tuple[str, ...]
    entries: tuple[Any, ...]
    targets: tuple[Any, ...]
    rigid_by_link: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class _PlanningResourceOpen:
    """Detached resource metadata returned across the authority mailbox."""

    token: str
    descriptor: object


@dataclass(frozen=True, slots=True)
class _PlanningResourceRequest:
    """One trusted cold-miss request inside a private authority batch."""

    geometry_id: str
    representation: object
    sha256: str


@dataclass(frozen=True, slots=True)
class _PlanningResourceOpenBatch:
    """Ordered native opens committed atomically to the adapter registry."""

    items: tuple[_PlanningResourceOpen, ...]


@dataclass(frozen=True, slots=True)
class _PlanningResourceReadRequest:
    """One already-bounded span in a private authority read batch."""

    token: str
    offset: int
    length: int


@dataclass(slots=True, eq=False)
class _NativePlanningLeaseGroup:
    """Shared native batch whose close is delayed until its final token."""

    lease: object
    generation: int
    close: Callable[[], object]
    read_many: Callable[..., object] | None
    geometry_ids: tuple[str, ...]
    tokens: set[str]
    ordered_tokens: tuple[str, ...] = ()
    payloads: tuple[bytes, ...] | None = None


@dataclass(frozen=True, slots=True)
class _NativePlanningLease:
    """Adapter-only native lease state; this value never crosses authority."""

    lease: object
    descriptor: object
    generation: int
    read: Callable[..., object]
    close: Callable[[], object]
    group: _NativePlanningLeaseGroup | None = None


@dataclass(frozen=True, slots=True)
class _NativePlanningCleanupLease:
    """An unregistered native lease retained only for bounded close retry."""

    lease: object
    close: Callable[[], object] | None


class _PlanningResourceFault(RuntimeError):
    """Bounded adapter fault with no retained native exception graph."""

    __slots__ = ("kind",)

    def __init__(self, kind: str, message: str) -> None:
        self.kind = kind
        super().__init__(message)


class _PlanningDeltaContinuityFault(RuntimeError):
    """Stable signal requesting a full planning-scene recapture."""


class _PlanningChangedUnsupported(RuntimeError):
    """The provider has no native changed-only planning-scene port."""


class _SimulationQueryFault(RuntimeError):
    """Bounded expected simulator-query failure without native references."""

    __slots__ = ("kind",)

    def __init__(self, kind: str, message: str) -> None:
        self.kind = kind
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class _SceneCommandSettlement:
    command: SceneCommand
    result: SceneCommandResult


def _trusted_world_state_value(schema: WorldStateFieldSchema, value: np.ndarray) -> WorldStateValue:
    """Publish a native state array already validated and frozen by capture."""

    if value.flags.writeable:
        raise RuntimeInvariantError("captured articulation state must be read-only before publication")
    published = object.__new__(WorldStateValue)
    object.__setattr__(published, "schema", schema)
    object.__setattr__(published, "value", value)
    object.__setattr__(published, "freshness", Freshness.FRESH)
    object.__setattr__(published, "age_ticks", 0)
    return published


class _UniRoboSimAdapter(AuthorityActuationPort):
    """Own exactly one Provider, Session and World on one authority thread."""

    def __init__(
        self,
        projection: UniRoboSimProjection,
        *,
        entry_points: ProviderEntryPointSource | None = None,
    ) -> None:
        if not isinstance(projection, UniRoboSimProjection):
            raise TypeError("projection must be UniRoboSimProjection")
        if entry_points is not None and not callable(entry_points):
            raise TypeError("entry_points must be callable or None")
        self._projection = projection
        self._entry_points = _backend_entry_points if entry_points is None else entry_points
        self._guard = AuthorityGuard()
        self._state = "new"
        self._provider: object | None = None
        self._provider_open_entered = False
        self._session: object | None = None
        self._world: object | None = None
        self._live: dict[str, _LiveArticulation] = {}
        self._live_rigids: dict[str, _LiveRigid] = {}
        self._live_fluids: dict[str, _LiveParticleFluid] = {}
        self._live_deformables: dict[str, _LiveDeformable] = {}
        self._live_cameras: dict[str, _LiveCamera] = {}
        self._generation = 0
        self._local_tick = 0
        self._performance_epoch = 0
        self._performance_counters: _TimingCounters | None = None
        self._performance_provider_reason: str | None = None
        self._native_origin_step = 0
        self._native_origin_time = 0.0
        self._state_cache_key: tuple[int, int] | None = None
        self._state_cache: dict[str, _CapturedArticulationState] = {}
        self._world_state_schema_cache: dict[
            str,
            tuple[tuple[str, str, int | None, WorldStateFieldSchema], ...],
        ] = {}
        self._camera_rgb_cache: dict[tuple[int, int, str], np.ndarray[Any, Any]] = {}
        self._camera_pose_cache: dict[tuple[int, int, str], tuple[tuple[float, ...], tuple[float, ...]]] = {}
        self._encoded_media_cache: dict[str, object] = {}
        self._persistent_targets: dict[ActuatorResource, _PersistentPositionTarget] = {}
        self._startup_checkpoint: _AdapterCheckpoint | None = None
        self._position_convergence_samples: dict[ActuatorResource, _PositionConvergenceSample] = {}
        self._provider_id: str | None = None
        self._render_quality_effective: tuple[bool, bool] | None = None
        self._render_quality_first_apply: dict[str, int | float] | None = None
        self._provider_version: str | None = None
        self._provider_descriptor: dict[str, object] | None = None
        self._probe_report: dict[str, object] | None = None
        self._selected_entry_point: dict[str, str] | None = None
        self._last_reset_seed: int | None = None
        self._trace: deque[str] = deque(maxlen=_LIFECYCLE_TRACE_CAPACITY)
        self._trace_dropped = 0
        self._applied_control_trace: deque[dict[str, object]] = deque(maxlen=_APPLIED_CONTROL_TRACE_CAPACITY)
        self._applied_control_trace_dropped = 0
        self._authority_rejections: deque[dict[str, object]] = deque(maxlen=_AUTHORITY_REJECTION_CAPACITY)
        self._authority_rejections_dropped = 0
        self._runtime_diagnostics_trace: deque[dict[str, object]] = deque(maxlen=_RUNTIME_DIAGNOSTICS_TRACE_CAPACITY)
        self._runtime_diagnostics_trace_dropped = 0
        self._native_state_reads = 0
        self._native_fluid_reads = 0
        self._native_deformable_reads = 0
        self._native_camera_reads = 0
        self._native_commands = 0
        self._render_state_revision = 0
        self._world_close_attempts = 0
        self._session_close_attempts = 0
        self._planning_static_view: _PlanningStaticView | None = None
        self._frame_observation_offsets: dict[str, tuple[tuple[float, ...], tuple[float, ...]]] = {}
        self._frame_observation_cache: dict[str, np.ndarray[Any, Any]] = {}
        self._frame_observation_generation: int | None = None
        self._recorded_geometry_layout: _RecordedGeometryLayout | None = None
        self._planning_world_attested = False
        self._planning_native_batch_supported: bool | None = None
        self._planning_native_update_supported: bool | None = None
        self._declared_capabilities: frozenset[str] = frozenset()
        self._scene_drag_kinematic_rigid_supported = False
        self._scene_command_paths: dict[str, object] | None = None
        self._scene_command_settlements: dict[tuple[int, str], _SceneCommandSettlement] = {}

    @property
    def generation(self) -> int:
        return self._generation

    def _create_checkpoint(self) -> _AdapterCheckpoint:
        """Capture physical state without releasing the native World."""

        self._require_prepared("checkpoint.create")
        self._assert_authority("checkpoint.create")
        api = _api()
        world = cast(Any, self._required_world())
        if not isinstance(world, api.CheckpointWorld):
            raise _runtime_error(
                "checkpoint.create",
                self._projection.backend.alias,
                "selected backend does not implement checkpoint@1",
            )
        checkpoint = _invoke(
            "checkpoint.create",
            self._projection.backend.alias,
            world.create_checkpoint,
        )
        if type(checkpoint) is not api.WorldCheckpoint:
            raise _runtime_error(
                "checkpoint.create",
                self._projection.backend.alias,
                "backend returned an invalid WorldCheckpoint",
            )
        targets = tuple(
            _CheckpointTarget(
                entity_id=resource.entity_id.value,
                group=resource.group.value,
                axes=target.axes,
                values=target.values,
                units=target.units,
            )
            for resource, target in sorted(self._persistent_targets.items())
        )
        self._record("checkpoint.created")
        return _AdapterCheckpoint(checkpoint, targets)

    def _checkpoint_identity(self) -> tuple[str, str, int, bool]:
        """Return the live identity used for non-fatal checkpoint admission."""

        self._require_prepared("checkpoint.identity")
        self._assert_authority("checkpoint.identity")
        api = _api()
        world = cast(Any, self._required_world())
        if self._provider_id is None:
            raise _runtime_error(
                "checkpoint.identity",
                self._projection.backend.alias,
                "checkpoint provider identity is unavailable",
            )
        return self._provider_id, world.world_id, self._generation, isinstance(world, api.CheckpointWorld)

    def _stage_startup_checkpoint(self, checkpoint: _AdapterCheckpoint) -> None:
        """Stage one external checkpoint before the native World is opened."""

        if type(checkpoint) is not _AdapterCheckpoint:
            raise TypeError("startup checkpoint requires an exact adapter checkpoint")
        if self._state != "new" or self._startup_checkpoint is not None:
            raise RuntimeError("startup checkpoint may be staged exactly once before Runtime prepare")
        self._startup_checkpoint = checkpoint

    def _restore_checkpoint(self, checkpoint: _AdapterCheckpoint) -> object:
        """Restore one previously validated adapter checkpoint atomically."""

        self._require_prepared("checkpoint.restore")
        self._assert_authority("checkpoint.restore")
        if type(checkpoint) is not _AdapterCheckpoint:
            raise _runtime_error(
                "checkpoint.restore",
                self._projection.backend.alias,
                "checkpoint has an invalid adapter envelope",
            )
        api = _api()
        if type(checkpoint.world_checkpoint) is not api.WorldCheckpoint:
            raise _runtime_error(
                "checkpoint.restore",
                self._projection.backend.alias,
                "checkpoint has an invalid backend payload",
            )
        staged_targets: dict[ActuatorResource, _PersistentPositionTarget] = {}
        for item in checkpoint.persistent_targets:
            if type(item) is not _CheckpointTarget:
                raise _runtime_error(
                    "checkpoint.restore",
                    self._projection.backend.alias,
                    "checkpoint target envelope is invalid",
                )
            resource = ActuatorResource(item.entity_id, item.group)
            live, group_axes = self._resource_binding(resource)
            if (
                not item.axes
                or any(axis not in group_axes for axis in item.axes)
                or len(item.axes) != len(item.values)
                or len(item.axes) != len(item.units)
                or tuple(item.units) != tuple(live.projected.joint_units[axis] for axis in item.axes)
                or not _all_finite_numbers(item.values)
            ):
                raise _runtime_error(
                    "checkpoint.restore",
                    self._projection.backend.alias,
                    "checkpoint persistent target differs from the active Plan",
                )
            staged_targets[resource] = _PersistentPositionTarget(item.axes, item.values, item.units)
        world = cast(Any, self._required_world())
        if not isinstance(world, api.CheckpointWorld):
            raise _runtime_error(
                "checkpoint.restore",
                self._projection.backend.alias,
                "selected backend does not implement checkpoint@1",
            )
        result = _invoke(
            "checkpoint.restore",
            self._projection.backend.alias,
            lambda: world.restore_checkpoint(checkpoint.world_checkpoint),
        )
        if type(result) is not api.CheckpointRestoreResult:
            raise _runtime_error(
                "checkpoint.restore",
                self._projection.backend.alias,
                "backend returned an invalid checkpoint restore result",
            )
        self._persistent_targets = staged_targets
        self._position_convergence_samples.clear()
        self._scene_command_settlements.clear()
        self._invalidate_caches()
        self._render_state_revision += 1
        self._reset_performance_counters()
        self._record("checkpoint.restored")
        return result

    def _planning_capture(self) -> _PlanningSceneCapture:
        """Capture one coherent portable planning pair on simulation authority."""

        self._require_prepared("planning_scene.capture")
        api = _api()
        world = cast(Any, self._required_world())
        self._attest_planning_world(world, api)
        state = _invoke(
            "planning_scene.state",
            self._projection.backend.alias,
            lambda: world.planning_scene_state(0),
        )
        if type(state) is not api.PlanningSceneState:
            raise _runtime_error(
                "planning_scene",
                self._projection.backend.alias,
                "PLANNING_SCENE_INCOMPLETE",
            )
        static_view = self._planning_static_view
        state_static_key = _planning_state_static_key(state)
        if static_view is not None and static_view.key == state_static_key:
            # Catalogs are immutable and content-addressed.  A state-only tick
            # therefore reuses the already validated object and its indexes.
            catalog = static_view.catalog
        else:
            catalog = _invoke(
                "planning_scene.catalog",
                self._projection.backend.alias,
                lambda: world.planning_scene_catalog(0),
            )
        native_identity = _invoke(
            "planning_scene.identity",
            self._projection.backend.alias,
            lambda: (world.world_id, world.tick),
        )
        if type(native_identity) is not tuple or len(native_identity) != 2 or self._provider_id is None:
            raise _runtime_error(
                "planning_scene",
                self._projection.backend.alias,
                "PLANNING_SCENE_INCOMPLETE",
            )
        if state.tick != native_identity[1]:
            raise _runtime_error(
                "planning_scene",
                self._projection.backend.alias,
                "PLANNING_SCENE_INCOMPLETE",
            )
        self._validate_planning_axis_units(catalog, state)
        local_tick = api.Tick(
            self._local_tick,
            self._local_tick * self._projection.physics_dt_seconds,
        )
        state = replace(state, tick=local_tick)
        return _PlanningSceneCapture(
            catalog=catalog,
            state=state,
            provider_id=self._provider_id,
            world_id=native_identity[0],
            generation=self._generation,
            tick=local_tick,
        )

    def _planning_pose_capture(self) -> _PlanningSceneCapture:
        """Read every actual entity/link without refreshing geometry or planning history."""
        self._require_prepared("scene.poses")
        api = _api()
        world = cast(Any, self._required_world())
        self._attest_planning_world(world, api)
        if not isinstance(world, api.PlanningScenePoseWorld):
            raise RuntimeInvariantError("backend does not expose the pose-only scene extension")
        before = self._native_tick("scene.poses")
        state = _invoke("scene.poses", self._projection.backend.alias, lambda: world.planning_scene_pose_state(0))
        catalog = world.planning_scene_catalog(0)
        if type(state) is not api.PlanningScenePoseState or state.tick != before:
            raise RuntimeInvariantError("scene pose capture is invalid or stale")
        state.validate_against(catalog)
        if (state.provider_id, state.world_id, state.generation, state.environment_index) != (
            self._provider_id, world.world_id, self._generation, 0,
        ):
            raise RuntimeInvariantError("scene pose capture belongs to a different world or generation")
        if self._native_tick("scene.poses") != before:
            raise RuntimeInvariantError("scene pose capture advanced native physics")
        local_tick = api.Tick(self._local_tick, self._local_tick * self._projection.physics_dt_seconds)
        return _PlanningSceneCapture(catalog, replace(state, tick=local_tick), self._provider_id,
                                     world.world_id, self._generation, local_tick)

    def _planning_delta(self, base_sequence: int) -> _PlanningSceneDeltaCapture:
        """Capture one exact Uni delta without releasing the native World."""

        self._require_prepared("planning_scene.delta")
        if type(base_sequence) is not int or base_sequence <= 0:
            raise _runtime_error(
                "planning_scene.delta",
                self._projection.backend.alias,
                "base sequence must be a positive exact integer",
            )
        api = _api()
        world = cast(Any, self._required_world())
        self._attest_planning_world(world, api)
        try:
            delta = world.planning_scene_delta(base_sequence, 0)
        except api.PlanningSceneDeltaContinuityError as error:
            _scrub_exception(error)
            raise _PlanningDeltaContinuityFault("planning delta continuity was lost") from None
        except BaseException as error:
            _scrub_exception(error)
            raise _runtime_error(
                "planning_scene.delta",
                self._projection.backend.alias,
                "PLANNING_SCENE_INCOMPLETE",
            ) from None
        native_identity = _invoke(
            "planning_scene.delta_identity",
            self._projection.backend.alias,
            lambda: (world.world_id, world.tick),
        )
        if type(native_identity) is not tuple or len(native_identity) != 2 or self._provider_id is None:
            raise _runtime_error(
                "planning_scene.delta",
                self._projection.backend.alias,
                "PLANNING_SCENE_INCOMPLETE",
            )
        if type(delta) is not api.PlanningSceneDelta or delta.tick != native_identity[1]:
            raise _runtime_error(
                "planning_scene.delta",
                self._projection.backend.alias,
                "PLANNING_SCENE_INCOMPLETE",
            )
        local_tick = api.Tick(
            self._local_tick,
            self._local_tick * self._projection.physics_dt_seconds,
        )
        state = None if delta.state is None else replace(delta.state, tick=local_tick)
        delta = replace(delta, tick=local_tick, state=state)
        if delta.kind is api.PlanningSceneDeltaKind.STRUCTURAL:
            # A structural revision crosses the trust boundary once.  State
            # and attachment deltas keep using the existing static attestation.
            assert delta.catalog is not None and delta.state is not None
            self._validate_planning_axis_units(delta.catalog, delta.state, deep_validate=False)
        return _PlanningSceneDeltaCapture(
            delta=delta,
            provider_id=self._provider_id,
            world_id=native_identity[0],
            generation=self._generation,
            tick=local_tick,
        )

    def _planning_update(self, base_sequence: int) -> _PlanningSceneChangedCapture:
        """Capture the native changed-only SPI without flattening legacy full state."""

        self._require_prepared("planning_scene.update")
        if type(base_sequence) is not int or base_sequence <= 0:
            raise _runtime_error(
                "planning_scene.update",
                self._projection.backend.alias,
                "base sequence must be a positive exact integer",
            )
        api = _api()
        world = cast(Any, self._required_world())
        self._attest_planning_world(world, api)
        supported = self._planning_native_update_supported
        if supported is None:
            protocol = getattr(api, "PlanningSceneUpdateWorld", None)
            try:
                supported = isinstance(protocol, type) and isinstance(world, protocol)
            except BaseException as error:
                _scrub_exception(error)
                supported = False
            self._planning_native_update_supported = supported
        if not supported:
            # The legacy delta SPI carries a full dynamic state for ordinary
            # updates.  Turning that N-record value back into a K-record patch
            # would still pay O(N) every tick and can drift from the full
            # checkpoint.  Signal the raw layer to stay on its established
            # full-publication path instead.
            raise _PlanningChangedUnsupported("native planning changed-only SPI is unavailable")
        try:
            value = world.planning_scene_update(base_sequence, 0)
        except api.PlanningSceneDeltaContinuityError as error:
            _scrub_exception(error)
            raise _PlanningDeltaContinuityFault("planning update continuity was lost") from None
        except BaseException as error:
            _scrub_exception(error)
            raise _runtime_error(
                "planning_scene.update",
                self._projection.backend.alias,
                "PLANNING_SCENE_INCOMPLETE",
            ) from None
        native_identity = _invoke(
            "planning_scene.update_identity",
            self._projection.backend.alias,
            lambda: (world.world_id, world.tick),
        )
        if (
            type(native_identity) is not tuple
            or len(native_identity) != 2
            or self._provider_id is None
            or type(value) is not api.PlanningSceneUpdate
            or value.tick != native_identity[1]
        ):
            raise _runtime_error(
                "planning_scene.update",
                self._projection.backend.alias,
                "PLANNING_SCENE_INCOMPLETE",
            )
        local_tick = api.Tick(
            self._local_tick,
            self._local_tick * self._projection.physics_dt_seconds,
        )
        value = _trusted_retick_planning_value(value, local_tick, api)
        if value.kind is api.PlanningSceneUpdateKind.STRUCTURAL:
            assert value.catalog is not None and value.state is not None
            self._validate_planning_axis_units(value.catalog, value.state, deep_validate=False)
        return _PlanningSceneChangedCapture(
            value=value,
            native_change_only=True,
            provider_id=self._provider_id,
            world_id=native_identity[0],
            generation=self._generation,
            tick=local_tick,
        )

    def _validate_planning_axis_units(
        self,
        catalog: object,
        state: object,
        *,
        deep_validate: bool = True,
    ) -> None:
        """Close native planning names and units against the frozen projection."""

        api = _api()
        if type(catalog) is not api.PlanningSceneCatalog or type(state) is not api.PlanningSceneState:
            raise _runtime_error(
                "planning_scene",
                self._projection.backend.alias,
                "PLANNING_SCENE_INCOMPLETE",
            )
        key = _planning_catalog_static_key(catalog)
        if key != _planning_state_static_key(state):
            raise _runtime_error(
                "planning_scene",
                self._projection.backend.alias,
                "PLANNING_SCENE_INCOMPLETE",
            )
        current = self._planning_static_view
        if current is not None and current.key == key:
            # The provider's immutable digest is an attestation for this
            # in-process catalog revision.  Do not repeatedly walk the graph.
            return
        if deep_validate:
            _invoke(
                "planning_scene.validate",
                self._projection.backend.alias,
                lambda: state.validate_against(catalog),
            )
        joint_by_id = {joint.joint_id: joint for joint in catalog.joints}
        entity_by_path: dict[str, list[Any]] = {}
        for entity in catalog.entities:
            entity_by_path.setdefault(entity.path, []).append(entity)
        state_by_entity = {item.entity_id: item for item in state.articulations}
        for projected in self._projection.articulations:
            matching_entities = entity_by_path.get(projected.path.value, ())
            if len(matching_entities) != 1:
                raise _runtime_error(
                    "planning_scene",
                    self._projection.backend.alias,
                    "PLANNING_SCENE_INCOMPLETE",
                )
            entity = matching_entities[0]
            try:
                native_joints = tuple(joint_by_id[joint_id] for joint_id in entity.joint_ids)
                articulation_state = state_by_entity[entity.entity_id]
            except KeyError:
                raise _runtime_error(
                    "planning_scene",
                    self._projection.backend.alias,
                    "PLANNING_SCENE_INCOMPLETE",
                ) from None
            native_by_name: dict[str, list[Any]] = {}
            for joint in native_joints:
                native_by_name.setdefault(joint.authored_name, []).append(joint)
            state_unit_by_joint_id = dict(
                zip(
                    articulation_state.joint_ids,
                    articulation_state.position_units,
                    strict=True,
                )
            )
            projected_units_close = True
            for joint_name, expected_unit in zip(
                projected.joint_names,
                projected.joint_position_units,
                strict=True,
            ):
                matches = native_by_name.get(joint_name, ())
                if len(matches) != 1:
                    projected_units_close = False
                    break
                native_joint = matches[0]
                expected_joint_types = (
                    {api.PlanningJointType.PRISMATIC}
                    if expected_unit == "m"
                    else {
                        api.PlanningJointType.REVOLUTE,
                        api.PlanningJointType.CONTINUOUS,
                    }
                )
                if (
                    native_joint.position_unit != expected_unit
                    or native_joint.joint_type not in expected_joint_types
                    or state_unit_by_joint_id.get(native_joint.joint_id) != expected_unit
                ):
                    projected_units_close = False
                    break
            if not projected_units_close:
                raise _runtime_error(
                    "planning_scene",
                    self._projection.backend.alias,
                    "PLANNING_SCENE_INCOMPLETE",
                )
        geometry_by_id = {item.geometry_id: item for item in catalog.geometries}
        if len(geometry_by_id) != len(catalog.geometries):
            raise _runtime_error(
                "planning_scene",
                self._projection.backend.alias,
                "PLANNING_SCENE_INCOMPLETE",
            )
        self._planning_static_view = _PlanningStaticView(
            key=key,
            catalog=catalog,
            geometry_by_id=MappingProxyType(geometry_by_id),
        )

    def _planning_open_resource(
        self,
        geometry_id: str,
        representation: object,
        catalog: object,
        *,
        generation: int,
        catalog_revision: int,
        sha256: str,
    ) -> _PlanningResourceOpen:
        """Compatibility wrapper over the single-mailbox batch path."""

        batch = self._planning_open_resources(
            (_PlanningResourceRequest(geometry_id, representation, sha256),),
            catalog,
            generation=generation,
            catalog_revision=catalog_revision,
        )
        return batch.items[0]

    def _planning_open_resources(
        self,
        requests: tuple[_PlanningResourceRequest, ...],
        catalog: object,
        *,
        generation: int,
        catalog_revision: int,
    ) -> _PlanningResourceOpenBatch:
        """Open an ordered resource batch in one authority operation."""

        self._require_prepared("planning_geometry.open_many")
        api = _api()
        if (
            type(requests) is not tuple
            or type(catalog) is not api.PlanningSceneCatalog
            or type(generation) is not int
            or generation != self._generation
            or type(catalog_revision) is not int
            or catalog_revision <= 0
        ):
            raise _PlanningResourceFault("integrity", "planning resource batch request is invalid") from None
        catalog_value = cast(Any, catalog)
        if (
            catalog_value.provider_id != self._provider_id
            or catalog_value.world_id != self._projection.world_spec.world_id
            or catalog_value.environment_index != 0
            or catalog_value.generation != generation
            or catalog_value.catalog_revision != catalog_revision
        ):
            raise _PlanningResourceFault("stale_generation", "planning resource catalog is stale") from None
        static_view = self._planning_static_view
        if static_view is None or static_view.key != _planning_catalog_static_key(catalog_value):
            raise _PlanningResourceFault("stale_generation", "planning resource catalog changed") from None
        if not requests:
            return _PlanningResourceOpenBatch(())

        ordered_keys: list[tuple[str, object, str]] = []
        unique_requests: dict[tuple[str, object, str], _PlanningResourceRequest] = {}
        for request in requests:
            if (
                type(request) is not _PlanningResourceRequest
                or type(request.geometry_id) is not str
                or not request.geometry_id
                or type(request.representation) is not api.PlanningGeometryRepresentation
                or type(request.sha256) is not str
            ):
                raise _PlanningResourceFault("integrity", "planning resource batch item is invalid") from None
            geometry = static_view.geometry_by_id.get(request.geometry_id)
            if geometry is None:
                raise _PlanningResourceFault("lookup", "planning geometry is absent") from None
            if geometry.representation is not request.representation:
                raise _PlanningResourceFault(
                    "representation", "planning geometry representation differs"
                ) from None
            if geometry.sha256 != request.sha256 or geometry.resolution_key is None:
                raise _PlanningResourceFault(
                    "integrity", "planning geometry digest is inconsistent"
                ) from None
            key = (request.geometry_id, request.representation, request.sha256)
            ordered_keys.append(key)
            unique_requests.setdefault(key, request)

        world = cast(Any, self._required_world())
        pending = self._open_native_planning_leases(
            world,
            tuple(unique_requests.items()),
            generation=generation,
            catalog_revision=catalog_revision,
            api=api,
        )

        try:
            registry = cast(
                dict[str, _NativePlanningLease] | None,
                getattr(self, "_planning_resource_leases", None),
            )
            existing = {} if registry is None else registry
            next_registry = dict(existing)
            tokens = _planning_resource_batch_tokens(existing, len(pending))
            opened_by_key: dict[tuple[str, object, str], _PlanningResourceOpen] = {}
            committed: dict[str, _NativePlanningLease] = {}
            for token, (key, retained) in zip(tokens, pending, strict=True):
                committed[token] = retained
                if retained.group is not None:
                    retained.group.tokens.add(token)
                opened_by_key[key] = _PlanningResourceOpen(token=token, descriptor=retained.descriptor)
            groups = {retained.group for _, retained in pending if retained.group is not None}
            if len(groups) == 1:
                group = next(iter(groups))
                assert group is not None
                group.ordered_tokens = tokens
            ordered = tuple(opened_by_key[key] for key in ordered_keys)
            batch = _PlanningResourceOpenBatch(ordered)
            if committed:
                next_registry.update(committed)
                self._planning_resource_leases = next_registry
            return batch
        except BaseException as error:
            self._discard_unregistered_planning_leases(tuple(item for _, item in pending))
            if isinstance(error, _PlanningResourceFault):
                raise
            fault = _planning_resource_fault(error)
            _scrub_exception(error)
            raise fault from None

    def _planning_read_resource(
        self,
        token: str,
        offset: int,
        length: int | None,
        *,
        generation: int,
    ) -> bytes:
        """Read at most 64 MiB from an adapter-retained native lease."""

        self._require_prepared("planning_geometry.read")
        if type(token) is not str or not token or type(generation) is not int:
            raise _PlanningResourceFault("lookup", "planning resource token is invalid") from None
        registry = cast(dict[str, _NativePlanningLease] | None, getattr(self, "_planning_resource_leases", None))
        retained = None if registry is None else registry.get(token)
        if retained is None:
            raise _PlanningResourceFault("lookup", "planning resource token is unavailable") from None
        if generation != self._generation or retained.generation != generation:
            raise _PlanningResourceFault("stale_generation", "planning resource generation is stale") from None
        api = _api()
        try:
            descriptor = cast(Any, retained.descriptor)
            if type(descriptor) is not api.PlanningGeometryResourceDescriptor:
                raise _PlanningResourceFault("integrity", "planning resource descriptor is invalid") from None
            span_offset, span_length = descriptor.read_span(offset, length)
            if span_length > 64 * 1024 * 1024:
                raise _PlanningResourceFault("integrity", "planning resource read exceeds 64 MiB") from None
            payload = retained.read(span_offset, span_length)
            if type(payload) is not bytes or len(payload) != span_length:
                raise _PlanningResourceFault("integrity", "planning resource read length differs") from None
            return payload
        except _PlanningResourceFault:
            raise
        except BaseException as error:
            fault = _planning_resource_fault(error)
            _scrub_exception(error)
            raise fault from None

    def _planning_read_resources(
        self,
        requests: tuple[_PlanningResourceReadRequest, ...],
        *,
        generation: int,
    ) -> tuple[bytes, ...]:
        """Read bounded spans through one authority operation.

        Repeated exact spans preserve output order but execute only once.
        Native batch leases additionally collapse full-resource reads into one
        provider ``read_many`` call per lease group.
        """

        self._require_prepared("planning_geometry.read_many")
        if (
            type(requests) is not tuple
            or len(requests) > 100_000
            or type(generation) is not int
            or generation <= 0
            or any(
                type(request) is not _PlanningResourceReadRequest
                or type(request.token) is not str
                or not request.token
                or type(request.offset) is not int
                or type(request.length) is not int
                for request in requests
            )
        ):
            raise _PlanningResourceFault("integrity", "planning resource read batch is invalid") from None
        if not requests:
            return ()
        registry = cast(dict[str, _NativePlanningLease] | None, getattr(self, "_planning_resource_leases", None))
        if registry is None:
            raise _PlanningResourceFault("lookup", "planning resource token is unavailable") from None
        first = registry.get(requests[0].token)
        cached_group = None if first is None else first.group
        if (
            cached_group is not None
            and cached_group.payloads is not None
            and len(requests) == len(cached_group.ordered_tokens)
            and all(
                request.token == token
                and request.offset == 0
                and request.length == len(payload)
                for request, token, payload in zip(
                    requests,
                    cached_group.ordered_tokens,
                    cached_group.payloads,
                    strict=True,
                )
            )
        ):
            return cached_group.payloads
        api = _api()
        ordered_keys: list[tuple[str, int, int]] = []
        unique: dict[
            tuple[str, int, int],
            tuple[_NativePlanningLease, Any],
        ] = {}
        total = 0
        try:
            for request in requests:
                retained = registry.get(request.token)
                if retained is None:
                    raise _PlanningResourceFault("lookup", "planning resource token is unavailable") from None
                if generation != self._generation or retained.generation != generation:
                    raise _PlanningResourceFault(
                        "stale_generation", "planning resource generation is stale"
                    ) from None
                descriptor = cast(Any, retained.descriptor)
                if type(descriptor) is not api.PlanningGeometryResourceDescriptor:
                    raise _PlanningResourceFault("integrity", "planning resource descriptor is invalid") from None
                span_offset, span_length = descriptor.read_span(request.offset, request.length)
                if span_length > 64 * 1024 * 1024:
                    raise _PlanningResourceFault(
                        "integrity", "planning resource read exceeds 64 MiB"
                    ) from None
                key = request.token, span_offset, span_length
                ordered_keys.append(key)
                if key not in unique:
                    unique[key] = retained, descriptor
                total += span_length
            if total > _PLANNING_BATCH_READ_LIMIT_BYTES:
                raise _PlanningResourceFault(
                    "integrity", "planning resource read batch exceeds 512 MiB"
                ) from None

            payload_by_key: dict[tuple[str, int, int], bytes] = {}
            full_by_group: dict[
                _NativePlanningLeaseGroup,
                list[tuple[tuple[str, int, int], _NativePlanningLease, Any]],
            ] = {}
            direct: list[tuple[tuple[str, int, int], _NativePlanningLease]] = []
            for key, (retained, descriptor) in unique.items():
                group = retained.group
                if group is not None and key[1] == 0 and key[2] == descriptor.byte_size:
                    full_by_group.setdefault(group, []).append((key, retained, descriptor))
                else:
                    direct.append((key, retained))
            for group, grouped in full_by_group.items():
                if group.read_many is None:
                    direct.extend((key, retained) for key, retained, _ in grouped)
                    continue
                geometry_ids = tuple(descriptor.geometry_id for _, _, descriptor in grouped)
                native_payloads = (
                    group.read_many()
                    if geometry_ids == group.geometry_ids
                    else group.read_many(geometry_ids)
                )
                if type(native_payloads) is not tuple or len(native_payloads) != len(grouped):
                    raise _PlanningResourceFault(
                        "integrity", "planning native batch read result is invalid"
                    ) from None
                for (key, _, descriptor), native_item in zip(grouped, native_payloads, strict=True):
                    if type(native_item) is not tuple or len(native_item) != 2:
                        raise _PlanningResourceFault(
                            "integrity", "planning native batch read item is invalid"
                        ) from None
                    geometry_id, payload = native_item
                    if (
                        geometry_id != descriptor.geometry_id
                        or type(payload) is not bytes
                        or len(payload) != key[2]
                    ):
                        raise _PlanningResourceFault(
                            "integrity", "planning native batch read payload differs"
                        ) from None
                    payload_by_key[key] = payload
            for key, retained in direct:
                payload = retained.read(key[1], key[2])
                if type(payload) is not bytes or len(payload) != key[2]:
                    raise _PlanningResourceFault(
                        "integrity", "planning resource read length differs"
                    ) from None
                payload_by_key[key] = payload
            result = tuple(payload_by_key[key] for key in ordered_keys)
            if len(full_by_group) == 1 and not direct:
                group = next(iter(full_by_group))
                if tuple(key[0] for key in ordered_keys) == group.ordered_tokens:
                    group.payloads = result
            return result
        except _PlanningResourceFault:
            raise
        except BaseException as error:
            fault = _planning_resource_fault(error)
            _scrub_exception(error)
            raise fault from None

    def _planning_close_resource(self, token: str, *, generation: int) -> None:
        """Compatibility wrapper over the single-mailbox batch close path."""

        self._planning_close_resources((token,), generation=generation)

    def _planning_close_resources(self, tokens: tuple[str, ...], *, generation: int) -> None:
        """Close every retained token through one authority operation."""

        self._require_prepared("planning_geometry.close_many")
        if (
            type(tokens) is not tuple
            or type(generation) is not int
            or generation <= 0
            or any(type(token) is not str or not token for token in tokens)
        ):
            raise _PlanningResourceFault("lookup", "planning resource batch tokens are invalid") from None
        if not tokens:
            return
        registry = cast(dict[str, _NativePlanningLease] | None, getattr(self, "_planning_resource_leases", None))
        if registry is None:
            return
        unique_tokens = tuple(dict.fromkeys(tokens))
        retained = tuple((token, registry[token]) for token in unique_tokens if token in registry)
        if not retained:
            return
        if generation != self._generation or any(item.generation != generation for _, item in retained):
            raise _PlanningResourceFault("stale_generation", "planning resource generation is stale") from None
        failures: list[_PlanningResourceFault] = []
        grouped: dict[_NativePlanningLeaseGroup, list[str]] = {}
        singles: list[tuple[str, _NativePlanningLease]] = []
        for token, item in retained:
            if item.group is None:
                singles.append((token, item))
            else:
                grouped.setdefault(item.group, []).append(token)
        for token, item in singles:
            try:
                result = item.close()
                closed = cast(Any, item.lease).closed
                if result is not None or type(closed) is not bool or not closed:
                    raise _PlanningResourceFault(
                        "integrity", "planning resource close was incomplete"
                    ) from None
            except _PlanningResourceFault as error:
                failures.append(error)
            except BaseException as error:
                failures.append(_planning_resource_fault(error))
                _scrub_exception(error)
            else:
                registry.pop(token, None)
        for group, requested_tokens in grouped.items():
            requested = set(requested_tokens)
            remaining = group.tokens - requested
            if remaining:
                for token in requested:
                    registry.pop(token, None)
                group.tokens = remaining
                continue
            try:
                result = group.close()
                closed = cast(Any, group.lease).closed
                if result is not None or type(closed) is not bool or not closed:
                    raise _PlanningResourceFault(
                        "integrity", "planning resource batch close was incomplete"
                    ) from None
            except _PlanningResourceFault as error:
                failures.append(error)
            except BaseException as error:
                failures.append(_planning_resource_fault(error))
                _scrub_exception(error)
            else:
                for token in requested:
                    registry.pop(token, None)
                group.tokens.clear()
        if not registry:
            delattr(self, "_planning_resource_leases")
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise _PlanningResourceFault(
                "unavailable",
                f"planning resource batch close failed for {len(failures)} lease(s)",
            ) from None

    def _planning_revoke_resources(self) -> None:
        """Attempt every native lease close and aggregate a bounded failure."""

        self._assert_authority("planning_geometry.revoke")
        failures = self._close_planning_resources()
        if failures:
            raise _PlanningResourceFault(
                "unavailable",
                f"planning resource revoke failed for {len(failures)} lease(s)",
            ) from None

    def _open_native_planning_leases(
        self,
        world: Any,
        requests: tuple[tuple[tuple[str, object, str], _PlanningResourceRequest], ...],
        *,
        generation: int,
        catalog_revision: int,
        api: Any,
    ) -> list[tuple[tuple[str, object, str], _NativePlanningLease]]:
        """Prefer the optional native batch SPI and preserve old-provider fallback."""

        supported = self._planning_native_batch_supported
        if supported is None:
            request_type = getattr(api, "PlanningGeometryRequest", None)
            batch_protocol = getattr(api, "PlanningGeometryBatchWorld", None)
            try:
                supported = (
                    isinstance(request_type, type)
                    and isinstance(batch_protocol, type)
                    and isinstance(world, batch_protocol)
                )
            except BaseException as error:
                _scrub_exception(error)
                supported = False
            self._planning_native_batch_supported = supported
        if supported:
            return self._open_native_planning_batch(
                world,
                requests,
                generation=generation,
                catalog_revision=catalog_revision,
                api=api,
            )

        pending: list[tuple[tuple[str, object, str], _NativePlanningLease]] = []
        try:
            for key, request in requests:
                pending.append(
                    (
                        key,
                        self._open_native_planning_lease(
                            world,
                            request,
                            generation=generation,
                            catalog_revision=catalog_revision,
                            api=api,
                        ),
                    )
                )
            return pending
        except BaseException:
            self._discard_unregistered_planning_leases(tuple(item for _, item in pending))
            raise

    def _open_native_planning_batch(
        self,
        world: Any,
        requests: tuple[tuple[tuple[str, object, str], _PlanningResourceRequest], ...],
        *,
        generation: int,
        catalog_revision: int,
        api: Any,
    ) -> list[tuple[tuple[str, object, str], _NativePlanningLease]]:
        lease: object | None = None
        lease_close: Callable[[], object] | None = None
        try:
            request_type = api.PlanningGeometryRequest
            native_requests = tuple(
                _trusted_native_planning_request(
                    request_type,
                    request.geometry_id,
                    request.representation,
                )
                for _, request in requests
            )
            lease = world.resolve_planning_geometries(native_requests, 0)
            lease_value = cast(Any, lease)
            descriptors = lease_value.descriptors
            closed = lease_value.closed
            read = lease_value.read
            read_many = lease_value.read_many
            close = lease_value.close
            lease_close = close
            if (
                type(descriptors) is not tuple
                or len(descriptors) != len(requests)
                or type(closed) is not bool
                or not callable(read)
                or not callable(read_many)
                or not callable(close)
            ):
                raise _PlanningResourceFault("integrity", "planning resource batch lease is invalid") from None
            if closed:
                raise _PlanningResourceFault("unavailable", "planning resource batch lease is closed") from None
            geometry_ids = tuple(descriptor.geometry_id for descriptor in descriptors)
            group = _NativePlanningLeaseGroup(
                lease,
                generation,
                close,
                read_many,
                geometry_ids,
                set(),
            )
            pending: list[tuple[tuple[str, object, str], _NativePlanningLease]] = []
            for (key, request), descriptor in zip(requests, descriptors, strict=True):
                self._validate_native_planning_descriptor(
                    descriptor,
                    request,
                    generation=generation,
                    catalog_revision=catalog_revision,
                    api=api,
                )

                def read_span(
                    offset: int,
                    length: int,
                    geometry_id: str = request.geometry_id,
                    native_lease: Any = lease_value,
                ) -> object:
                    return native_lease.read(geometry_id, offset, length)

                pending.append(
                    (
                        key,
                        _NativePlanningLease(
                            lease,
                            descriptor,
                            generation,
                            read_span,
                            close,
                            group,
                        ),
                    )
                )
            return pending
        except _PlanningResourceFault:
            if lease is not None:
                self._close_or_retain_unregistered_planning_lease(lease, lease_close)
            raise
        except BaseException as error:
            if lease is not None:
                self._close_or_retain_unregistered_planning_lease(lease, lease_close)
            fault = _planning_resource_fault(error)
            _scrub_exception(error)
            raise fault from None

    @staticmethod
    def _validate_native_planning_descriptor(
        descriptor: object,
        request: _PlanningResourceRequest,
        *,
        generation: int,
        catalog_revision: int,
        api: Any,
    ) -> None:
        descriptor_value = cast(Any, descriptor)
        if type(descriptor_value) is not api.PlanningGeometryResourceDescriptor:
            raise _PlanningResourceFault("integrity", "planning resource descriptor is invalid") from None
        if (
            descriptor_value.geometry_id != request.geometry_id
            or descriptor_value.representation is not request.representation
            or descriptor_value.sha256 != request.sha256
            or descriptor_value.catalog_revision != catalog_revision
            or descriptor_value.generation != generation
            or descriptor_value.byte_size > 8 * 1024 * 1024 * 1024
        ):
            raise _PlanningResourceFault("integrity", "planning resource descriptor closure failed") from None

    def _open_native_planning_lease(
        self,
        world: Any,
        request: _PlanningResourceRequest,
        *,
        generation: int,
        catalog_revision: int,
        api: Any,
    ) -> _NativePlanningLease:
        lease: object | None = None
        lease_close: Callable[[], object] | None = None
        try:
            lease = world.resolve_planning_geometry(
                request.geometry_id,
                request.representation,
                0,
            )
            lease_value = cast(Any, lease)
            descriptor = lease_value.descriptor
            closed = lease_value.closed
            read = lease_value.read
            close = lease_value.close
            lease_close = close
            if type(closed) is not bool or not callable(read) or not callable(close):
                raise _PlanningResourceFault("integrity", "planning resource descriptor is invalid") from None
            if closed:
                raise _PlanningResourceFault("unavailable", "planning resource lease is closed") from None
            self._validate_native_planning_descriptor(
                descriptor,
                request,
                generation=generation,
                catalog_revision=catalog_revision,
                api=api,
            )
            return _NativePlanningLease(lease, descriptor, generation, read, close)
        except _PlanningResourceFault:
            if lease is not None:
                self._close_or_retain_unregistered_planning_lease(lease, lease_close)
            raise
        except BaseException as error:
            if lease is not None:
                self._close_or_retain_unregistered_planning_lease(lease, lease_close)
            fault = _planning_resource_fault(error)
            _scrub_exception(error)
            raise fault from None

    def _discard_unregistered_planning_leases(
        self,
        retained: tuple[_NativePlanningLease, ...],
    ) -> None:
        seen: set[int] = set()
        for item in reversed(retained):
            identity = id(item.lease)
            if identity in seen:
                continue
            seen.add(identity)
            self._close_or_retain_unregistered_planning_lease(item.lease, item.close)

    def _close_or_retain_unregistered_planning_lease(
        self,
        lease: object,
        close: Callable[[], object] | None,
    ) -> None:
        retained = _NativePlanningCleanupLease(lease, close)
        failure = self._close_unregistered_planning_lease(retained)
        if failure is None:
            return
        cleanup = cast(
            list[_NativePlanningCleanupLease] | None,
            getattr(self, "_planning_cleanup_leases", None),
        )
        if cleanup is None:
            cleanup = []
            self._planning_cleanup_leases = cleanup
        if all(item.lease is not lease for item in cleanup):
            cleanup.append(retained)

    def _close_unregistered_planning_lease(
        self,
        retained: _NativePlanningCleanupLease,
    ) -> _PlanningResourceFault | None:
        try:
            close = retained.close
            if close is None:
                close = cast(Any, retained.lease).close
            if not callable(close):
                raise _PlanningResourceFault("integrity", "planning resource close is unavailable") from None
            result = close()
            closed = cast(Any, retained.lease).closed
            if result is not None or type(closed) is not bool or not closed:
                raise _PlanningResourceFault("integrity", "planning resource close was incomplete") from None
        except _PlanningResourceFault as error:
            return error
        except BaseException as error:
            fault = _planning_resource_fault(error)
            _scrub_exception(error)
            return fault
        return None

    def _close_planning_resources(self) -> tuple[BaseException, ...]:
        registry = cast(dict[str, _NativePlanningLease] | None, getattr(self, "_planning_resource_leases", None))
        failures: list[BaseException] = []
        if registry:
            groups: dict[_NativePlanningLeaseGroup, list[str]] = {}
            singles: list[tuple[str, _NativePlanningLease]] = []
            for token, registered in tuple(registry.items()):
                if registered.group is None:
                    singles.append((token, registered))
                else:
                    groups.setdefault(registered.group, []).append(token)
            for token, registered in singles:
                try:
                    result = registered.close()
                    closed = cast(Any, registered.lease).closed
                    if result is not None or type(closed) is not bool or not closed:
                        raise _PlanningResourceFault("integrity", "planning resource close was incomplete") from None
                except _PlanningResourceFault as error:
                    failures.append(error)
                except BaseException as error:
                    failures.append(_planning_resource_fault(error))
                    _scrub_exception(error)
                else:
                    registry.pop(token, None)
            for group, tokens in groups.items():
                try:
                    result = group.close()
                    closed = cast(Any, group.lease).closed
                    if result is not None or type(closed) is not bool or not closed:
                        raise _PlanningResourceFault(
                            "integrity", "planning resource batch close was incomplete"
                        ) from None
                except _PlanningResourceFault as error:
                    failures.append(error)
                except BaseException as error:
                    failures.append(_planning_resource_fault(error))
                    _scrub_exception(error)
                else:
                    for token in tokens:
                        registry.pop(token, None)
                    group.tokens.clear()
        if registry is not None and not registry:
            delattr(self, "_planning_resource_leases")
        cleanup = cast(
            list[_NativePlanningCleanupLease] | None,
            getattr(self, "_planning_cleanup_leases", None),
        )
        if cleanup:
            for unregistered in tuple(cleanup):
                failure = self._close_unregistered_planning_lease(unregistered)
                if failure is None:
                    cleanup.remove(unregistered)
                else:
                    failures.append(failure)
        if cleanup is not None and not cleanup:
            delattr(self, "_planning_cleanup_leases")
        return tuple(failures)

    @property
    def diagnostics(self) -> Mapping[str, object]:
        """Return only portable evidence; lifecycle objects and handles stay private."""

        return MappingProxyType(
            _portable_diagnostics_mapping(
                {
                    "backend_alias": self._projection.backend.alias,
                    "launch_profile": self._projection.launch_profile,
                    "render_quality": {
                        "active": self._projection.launch_profile != "headless-physics",
                        "requested": dict(self._projection.render_quality_overrides),
                        "effective": self._render_quality_effective,
                        "first_apply": self._render_quality_first_apply,
                    },
                    "provider_id": self._provider_id,
                    "provider_version": self._provider_version,
                    "provider_open_entered": self._provider_open_entered,
                    "provider_descriptor": self._provider_descriptor,
                    "probe_report": self._probe_report,
                    "selected_entry_point": self._selected_entry_point,
                    "last_reset_seed": self._last_reset_seed,
                    "state": self._state,
                    "generation": self._generation,
                    "local_tick": self._local_tick,
                    "native_origin_step": self._native_origin_step,
                    "native_origin_time_s": self._native_origin_time,
                    "native_state_reads": self._native_state_reads,
                    "native_fluid_reads": self._native_fluid_reads,
                    "native_deformable_reads": self._native_deformable_reads,
                    "native_camera_reads": self._native_camera_reads,
                    "native_commands": self._native_commands,
                    "live_entity_count": len(self._live),
                    "live_fluid_count": len(self._live_fluids),
                    "live_deformable_count": len(self._live_deformables),
                    "live_camera_count": len(self._live_cameras),
                    "state_cache_entry_count": len(self._state_cache),
                    "persistent_target_count": len(self._persistent_targets),
                    "position_convergence_sample_count": len(self._position_convergence_samples),
                    "world_close_attempts": self._world_close_attempts,
                    "session_close_attempts": self._session_close_attempts,
                    "authority_thread_id": self._guard.owner_thread_id,
                    "trace": tuple(self._trace),
                    "trace_capacity": _LIFECYCLE_TRACE_CAPACITY,
                    "trace_retained": len(self._trace),
                    "trace_dropped": self._trace_dropped,
                    "applied_control_trace": tuple(self._applied_control_trace),
                    "applied_control_trace_capacity": _APPLIED_CONTROL_TRACE_CAPACITY,
                    "applied_control_trace_retained": len(self._applied_control_trace),
                    "applied_control_trace_dropped": self._applied_control_trace_dropped,
                    "authority_rejections": tuple(self._authority_rejections),
                    "authority_rejection_capacity": _AUTHORITY_REJECTION_CAPACITY,
                    "authority_rejection_retained": len(self._authority_rejections),
                    "authority_rejection_dropped": self._authority_rejections_dropped,
                    "runtime_diagnostics_required": self._runtime_diagnostics_required,
                    "runtime_diagnostics_last": self._runtime_diagnostics_trace[-1]
                    if self._runtime_diagnostics_trace
                    else None,
                    "runtime_diagnostics_trace": tuple(self._runtime_diagnostics_trace),
                    "runtime_diagnostics_trace_capacity": _RUNTIME_DIAGNOSTICS_TRACE_CAPACITY,
                    "runtime_diagnostics_trace_retained": len(self._runtime_diagnostics_trace),
                    "runtime_diagnostics_trace_dropped": self._runtime_diagnostics_trace_dropped,
                },
                max_nodes=_PUBLIC_DIAGNOSTICS_MAX_NODES,
            )
        )

    @property
    def _runtime_diagnostics_required(self) -> bool:
        return _RUNTIME_DIAGNOSTICS_CAPABILITY in self._projection.backend.required_capabilities

    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        self._bind_authority("prepare")
        if self._state != "new":
            raise _runtime_error("lifecycle", self._projection.backend.alias, "prepare may run exactly once")
        if not isinstance(plan, ExecutionPlan):
            raise _runtime_error("plan_lowering", self._projection.backend.alias, "Runtime supplied a non-Plan")
        portable_digest = content_digest(plan.to_dict(include_digest=False, portable=True))
        if (
            plan.digest != self._projection.plan_digest
            or portable_digest != self._projection.plan_content_digest
            or plan.backend != self._projection.backend.alias
        ):
            raise _runtime_error(
                "plan_lowering", self._projection.backend.alias, "Runtime Plan differs from projection"
            )
        if seed != self._projection.initial_generation_seed:
            raise _runtime_error(
                "plan_lowering",
                self._projection.backend.alias,
                "Runtime generation seed differs from projected provenance",
            )

        api = _api()
        try:
            entry_point = self._select_entry_point()
            self._record("discovery.selected")
            factory = _invoke("discovery.load", self._projection.backend.alias, entry_point.load)
            if not callable(factory):
                raise _runtime_error("discovery", self._projection.backend.alias, "entry point did not load a factory")
            provider = _invoke_provider_factory(
                self._projection.backend.alias,
                factory,
                launch_profile=self._projection.launch_profile,
            )
            if not _invoke(
                "provider.protocol", self._projection.backend.alias, lambda: isinstance(provider, api.Provider)
            ):
                raise _runtime_error("provider", self._projection.backend.alias, "factory result is not a Provider")
            # Provider construction is allocation-free by SPI contract.  Do not
            # retain a value that has not passed the Provider protocol: there is
            # no Provider cleanup surface that could make such a value releasable.
            self._provider = provider
            self._record("provider.created")
            report = _invoke("provider.probe", self._projection.backend.alias, provider.probe)
            if not isinstance(report, api.ProbeReport):
                raise _runtime_error(
                    "provider.probe", self._projection.backend.alias, "probe returned an invalid report"
                )
            descriptor = _invoke("provider.descriptor", self._projection.backend.alias, lambda: provider.descriptor)
            if report.descriptor != descriptor:
                raise _runtime_error(
                    "provider.probe", self._projection.backend.alias, "probe and Provider descriptors differ"
                )
            self._provider_descriptor = _portable_provider_descriptor(descriptor)
            self._declared_capabilities = frozenset(
                declaration.capability.value for declaration in descriptor.capabilities
            )
            drag_declaration = next(
                (
                    declaration
                    for declaration in descriptor.capabilities
                    if declaration.capability.value == SCENE_DRAG_COMMAND_CAPABILITY
                ),
                None,
            )
            drag_properties = {} if drag_declaration is None else drag_declaration.properties.to_dict()
            self._scene_drag_kinematic_rigid_supported = "kinematic" in drag_properties.get(
                "modes", ()
            ) and "rigid_body" in drag_properties.get("entity_kinds", ())
            self._probe_report = _portable_diagnostics_mapping(
                {
                    "available": report.available,
                    "reason": report.reason,
                    "details": report.details.to_dict(),
                }
            )
            self._verify_descriptor(descriptor)
            if not report.available:
                reason = self._probe_report["reason"] or "no reason reported"
                raise _runtime_error(
                    "provider.probe", self._projection.backend.alias, f"selected Provider is unavailable: {reason}"
                )
            self._provider_id = cast(str, self._provider_descriptor["provider_id"])
            self._provider_version = cast(str, self._provider_descriptor["version"])
            self._record("provider.probed")
            self._sample_runtime_diagnostics("provider.probed", live_worlds=0, native_clients=0)

            self._provider_open_entered = True
            session = _invoke("provider.open", self._projection.backend.alias, provider.open)
            session_closeable = _has_cleanup_contract(session)
            if session_closeable:
                self._session = session
            session_valid = _invoke(
                "session.protocol", self._projection.backend.alias, lambda: isinstance(session, api.Session)
            )
            if not session_closeable or not session_valid:
                raise _runtime_error(
                    "provider.open", self._projection.backend.alias, "Provider returned an invalid Session"
                )
            session_descriptor = _invoke(
                "session.descriptor", self._projection.backend.alias, lambda: session.descriptor
            )
            if session_descriptor != descriptor:
                raise _runtime_error("provider.open", self._projection.backend.alias, "Session descriptor differs")
            self._record("session.opened")
            self._sample_runtime_diagnostics("session.opened", live_worlds=0, native_clients=0)
            negotiation = _invoke(
                "session.negotiate",
                self._projection.backend.alias,
                lambda: session.negotiate(self._projection.world_spec.requirements),
            )
            if not isinstance(negotiation, api.NegotiationReport) or not negotiation.accepted:
                raise _runtime_error(
                    "negotiate", self._projection.backend.alias, "required World capabilities were rejected"
                )
            expected = tuple(item.capability for item in self._projection.world_spec.requirements)
            matched = tuple(negotiation.matched)
            if (
                len(matched) != len(expected)
                or len(set(matched)) != len(matched)
                or tuple(sorted(matched, key=lambda item: item.value))
                != tuple(sorted(expected, key=lambda item: item.value))
                or negotiation.required_issues
                or negotiation.optional_issues
            ):
                raise _runtime_error(
                    "negotiate", self._projection.backend.alias, "negotiation result did not match exact requirements"
                )
            self._record("session.negotiated")

            self._revalidate_assets()
            if self._projection.build_input is None:
                world = _invoke(
                    "build",
                    self._projection.backend.alias,
                    lambda: session.build(self._projection.world_spec),
                )
            else:
                world = _invoke(
                    "build",
                    self._projection.backend.alias,
                    lambda: session.build(
                        self._projection.world_spec,
                        build_input=self._projection.build_input,
                    ),
                )
            world_closeable = _has_cleanup_contract(world)
            if world_closeable:
                self._world = world
                # Effective settings belong to this native World, never a prior allocation.
                self._render_quality_effective = None
                self._render_quality_first_apply = None
            world_valid = _invoke(
                "world.protocol", self._projection.backend.alias, lambda: isinstance(world, api.World)
            )
            if not world_closeable or not world_valid:
                raise _runtime_error("build", self._projection.backend.alias, "Session returned an invalid World")
            report = _invoke("build.report", self._projection.backend.alias, lambda: world.build_report)
            self._verify_build_report(report, descriptor)
            world_identity = _invoke(
                "build.identity",
                self._projection.backend.alias,
                lambda: (world.world_id, world.generation, world.state, session.state),
            )
            if world_identity != (
                self._projection.world_spec.world_id,
                report.generation,
                api.WorldState.READY,
                api.SessionState.READY,
            ):
                raise _runtime_error(
                    "build", self._projection.backend.alias, "World/Session live identity differs from build report"
                )
            self._record("world.built")
            if self._projection.render_quality is not None:
                self._configure_render_quality(*self._projection.render_quality)
            elif self._projection.launch_profile == "headless-physics" and self._projection.render_quality_overrides:
                self._record("render.quality.inactive:headless-physics")
            expected_clients = self._projection.backend.native_clients_per_environment
            self._sample_runtime_diagnostics("world.built", live_worlds=1, native_clients=expected_clients)
            self._resolve_all()
            native_tick = self._native_tick("build")
            self._native_origin_step, self._native_origin_time = _portable_tick_fields(native_tick, "build")
            self._generation = 1
            self._render_state_revision = 0
            self._local_tick = 0
            self._reset_performance_counters()
            self._invalidate_caches()
            self._state = "prepared"
            startup_checkpoint = self._startup_checkpoint
            if startup_checkpoint is not None:
                self._restore_checkpoint(startup_checkpoint)
                self._startup_checkpoint = None
                self._record("checkpoint.startup_restored")
            self._record("prepare.complete")
            return BackendTick(0, 0.0)
        except BaseException as error:
            self._state = "failed"
            cleanup_errors = self._cleanup()
            for index, cleanup_error in enumerate(cleanup_errors, start=1):
                note = (
                    f"cleanup failure {index}: {bounded_type_name(cleanup_error, fallback='UnknownError')}: "
                    f"{bounded_exception_text(cleanup_error)}"
                )
                with suppress(BaseException):
                    error.add_note(note)
            raise

    def reset(self, *, seed: int) -> BackendTick:
        self._require_prepared("reset")
        if not isinstance(seed, int) or isinstance(seed, bool):
            raise _runtime_error("reset", self._projection.backend.alias, "FastSim reset seed must be an integer")
        try:
            self._last_reset_seed = canonical_int(seed, "UniRoboSim reset seed")
        except (TypeError, ValueError) as error:
            raise _runtime_error(
                "reset", self._projection.backend.alias, "FastSim reset seed must be an integer"
            ) from error
        self._live.clear()
        self._live_rigids.clear()
        self._live_fluids.clear()
        self._live_deformables.clear()
        self._live_cameras.clear()
        self._invalidate_caches()
        self._invalidate_planning_static_view()
        self._persistent_targets.clear()
        self._startup_checkpoint = None
        self._position_convergence_samples.clear()
        try:
            api = _api()
            world = self._required_world()
            result = _invoke("reset", self._projection.backend.alias, lambda: world.reset(None))
            if not isinstance(result, api.ResetResult) or result.environment_indices != (0,):
                raise _runtime_error("reset", self._projection.backend.alias, "World reset result is invalid")
            cleared_debug = _invoke("reset.debug", self._projection.backend.alias, lambda: world.clear_debug())
            if type(cleared_debug) is not int or cleared_debug < 0:
                raise _runtime_error(
                    "reset.debug",
                    self._projection.backend.alias,
                    "World debug reset result is invalid",
                )
            current = self._native_tick("reset")
            if result.tick != current:
                raise _runtime_error(
                    "reset", self._projection.backend.alias, "reset result tick differs from World tick"
                )
            self._resolve_all()
            self._native_origin_step, self._native_origin_time = _portable_tick_fields(current, "reset")
            self._generation += 1
            self._render_state_revision = 0
            self._scene_command_settlements.clear()
            self._local_tick = 0
            self._reset_performance_counters(disable=True)
            self._record("world.reset")
            expected_clients = self._projection.backend.native_clients_per_environment
            self._sample_runtime_diagnostics("world.reset", live_worlds=1, native_clients=expected_clients)
            return BackendTick(0, 0.0)
        except BaseException:
            self._state = "failed"
            self._live.clear()
            self._live_rigids.clear()
            self._live_fluids.clear()
            self._live_deformables.clear()
            self._live_cameras.clear()
            self._invalidate_caches()
            self._invalidate_planning_static_view()
            self._persistent_targets.clear()
            self._position_convergence_samples.clear()
            raise

    def step(self) -> BackendTick:
        """Time the complete successful adapter API, including IPC and combined reads."""

        counters = self._performance_counters
        if counters is not None:
            started = perf_counter_ns()
        self._require_prepared("step")
        world = self._required_world()
        before = self._native_tick("step")
        expected_before_step = self._native_origin_step + self._local_tick
        if before.step_index != expected_before_step:
            raise _runtime_error("step", self._projection.backend.alias, "native tick changed outside FastSim step")
        live_articulations = tuple(self._live.values())
        due_cameras = self._due_uncached_rgb_cameras(tick=self._local_tick + 1)
        due_media = self._due_uncached_encoded_media(tick=self._local_tick + 1)
        step_read_encoded = getattr(world, "step_and_read_articulations_and_encoded_sensors", None)
        step_read_sensors = getattr(world, "step_and_read_articulations_and_sensors", None)
        step_and_read = getattr(world, "step_and_read_articulations", None)
        state_reports: tuple[object, ...] | None = None
        sensor_samples: tuple[object, ...] | None = None
        encoded_frames: tuple[object, ...] | None = None
        if due_media:
            if not callable(step_read_encoded):
                raise _runtime_error(
                    "step",
                    self._projection.backend.alias,
                    "encoded media was locked but the UniRoboSim World lacks its optional media port",
                )
            api = _api()
            requests = tuple(
                api.EncodedSensorRequest(
                    handle=live.handle,
                    encoding=descriptor.encoding,
                    quality=descriptor.quality,
                    color_space=descriptor.color_space,
                    chroma_subsampling=descriptor.chroma_subsampling,
                )
                for descriptor, live in due_media
            )
            combined = _invoke(
                "step",
                self._projection.backend.alias,
                lambda: step_read_encoded(
                    tuple(live.handle for live in live_articulations),
                    requests,
                    1,
                ),
            )
            if (
                type(combined) is not tuple
                or len(combined) != 3
                or type(combined[1]) is not tuple
                or type(combined[2]) is not tuple
            ):
                raise _runtime_error(
                    "step", self._projection.backend.alias, "combined step/state/media result is invalid"
                )
            stepped = combined[0]
            state_reports = combined[1]
            encoded_frames = combined[2]
        elif due_cameras and callable(step_read_sensors):
            combined = _invoke(
                "step",
                self._projection.backend.alias,
                lambda: step_read_sensors(
                    tuple(live.handle for live in live_articulations),
                    tuple(live.handle for live in due_cameras),
                    1,
                ),
            )
            if (
                type(combined) is not tuple
                or len(combined) != 3
                or type(combined[1]) is not tuple
                or type(combined[2]) is not tuple
            ):
                raise _runtime_error(
                    "step", self._projection.backend.alias, "combined step/state/sensor result is invalid"
                )
            stepped = combined[0]
            state_reports = combined[1]
            sensor_samples = combined[2]
        elif live_articulations and callable(step_and_read):
            combined = _invoke(
                "step",
                self._projection.backend.alias,
                lambda: step_and_read(tuple(live.handle for live in live_articulations), 1),
            )
            if type(combined) is not tuple or len(combined) != 2 or type(combined[1]) is not tuple:
                raise _runtime_error(
                    "step", self._projection.backend.alias, "combined step/state result is invalid"
                )
            stepped = combined[0]
            state_reports = combined[1]
        else:
            stepped = _invoke("step", self._projection.backend.alias, lambda: world.step(1))
        api = _api()
        if not isinstance(stepped, api.Tick):
            raise _runtime_error("step", self._projection.backend.alias, "World.step returned an invalid Tick")
        after = self._native_tick("step")
        if stepped != after or after.step_index != before.step_index + 1:
            raise _runtime_error("step", self._projection.backend.alias, "native tick did not advance exactly once")
        delta = after.sim_time_seconds - before.sim_time_seconds
        if not math.isclose(delta, self._projection.physics_dt_seconds, rel_tol=1e-12, abs_tol=1e-12):
            raise _runtime_error("step", self._projection.backend.alias, "native time delta differs from Plan dt")
        self._local_tick += 1
        self._invalidate_caches()
        if state_reports is not None:
            self._native_state_reads += len(state_reports)
            self._cache_articulation_state_reports(state_reports, after, api=api)
        if sensor_samples is not None:
            self._native_camera_reads += 1
            self._cache_camera_rgb_samples(due_cameras, sensor_samples, expected_tick=after, api=api)
        if encoded_frames is not None:
            self._native_camera_reads += 1
            self._cache_encoded_media(due_media, encoded_frames, expected_tick=after, api=api)
        result = BackendTick(self._local_tick, self._local_tick * self._projection.physics_dt_seconds)
        if counters is not None:
            counters.record("frame", perf_counter_ns() - started)
        return result

    def _reset_performance_counters(self, *, disable: bool = False) -> None:
        self._performance_epoch += 1
        counters = self._performance_counters
        if counters is not None:
            if disable:
                self._performance_counters = None
                self._performance_provider_reason = "disable_pending"
                try:
                    self._performance_provider_reason = _set_provider_performance(
                        self._required_world(), _api(), False
                    )
                except Exception as error:
                    # The owner-loop lease manager retries the public disable
                    # port; an optional profiler must not make reset fail.
                    _scrub_exception(error)
            else:
                counters.clear()

    def _set_performance_enabled(self, enabled: bool, context: RuntimeSnapshot) -> None:
        self._validate_performance_context(context)
        was_enabled = self._performance_counters is not None
        if enabled == was_enabled and self._performance_provider_reason != "disable_pending":
            return
        # Discard Core hot-path instrumentation even when native disable needs retry.
        if not enabled:
            self._performance_counters = None
        self._performance_provider_reason = "disable_pending"
        try:
            reason = _set_provider_performance(self._required_world(), _api(), enabled)
        except Exception as error:
            _scrub_exception(error)
            raise _SimulationQueryFault("unavailable", "provider performance control is unavailable") from None
        self._performance_epoch += 1
        self._performance_provider_reason = reason
        if enabled:
            self._performance_counters = _TimingCounters(("frame",))

    def _validate_performance_context(self, context: RuntimeSnapshot) -> None:
        self._require_prepared("simulation.performance")
        self._assert_authority("simulation.performance")
        if type(context) is not RuntimeSnapshot or context.generation != self._generation:
            raise _SimulationQueryFault("stale_generation", "simulation performance generation is stale") from None
        if context.tick != self._local_tick or not math.isclose(
            context.sim_time_seconds,
            self._local_tick * self._projection.physics_dt_seconds,
            rel_tol=1e-12,
            abs_tol=1e-12,
        ):
            raise _SimulationQueryFault("integrity", "simulation performance Runtime tick is inconsistent") from None

    def _simulation_articulation_diagnostics(self, payload: object, context: RuntimeSnapshot) -> object:
        from fastsim.runtime.articulation_diagnostics import SimulationArticulationDiagnosticsRequest
        from fastsim.runtime.observations import freeze_observation_value

        self._require_prepared("simulation.articulation_diagnostics")
        self._assert_authority("simulation.articulation_diagnostics")
        if context.generation != self._generation or context.tick != self._local_tick:
            raise _SimulationQueryFault("stale_generation", "drive diagnostics context is stale")
        if type(payload) is not SimulationArticulationDiagnosticsRequest:
            raise _SimulationQueryFault("lookup", "invalid drive diagnostics request")
        api, world = _api(), self._required_world()
        protocol = getattr(api, "ArticulationDiagnosticsWorld", None)
        if protocol is None or not isinstance(world, protocol):
            raise _SimulationQueryFault("unsupported", "provider does not expose drive diagnostics")
        live = self._live.get(payload.entity_id)
        if live is None:
            raise _SimulationQueryFault("lookup", "articulation is absent from the active Plan")
        before = self._simulation_query_native_tick("simulation.articulation_diagnostics")
        try:
            result = world.articulation_diagnostics(api.ArticulationDiagnosticsRequest(
                live.projected.path, payload.joint_names,
            ))
            if (type(result) is not api.ArticulationDiagnosticsSnapshot or result.world_id != world.world_id
                    or result.generation != world.generation or result.world_step != getattr(before, "step_index")
                    or result.entity_path != live.projected.path
                    or tuple(d.joint_name for d in result.drives) != payload.joint_names):
                raise ValueError("drive evidence identity or selection mismatch")
            if self._simulation_query_native_tick("simulation.articulation_diagnostics") != before:
                raise ValueError("drive diagnostics advanced physics")
            return freeze_observation_value({**result.to_dict(), "run_id": context.run_id,
                "runtime_generation": context.generation, "sim_tick": context.tick})
        except api.UnsupportedCapabilityError as error:
            _scrub_exception(error)
            raise _SimulationQueryFault("unsupported", "native drive diagnostics is unsupported") from None
        except Exception as error:
            _scrub_exception(error)
            raise _SimulationQueryFault("integrity", "native drive diagnostics failed") from None

    def _simulation_contact_diagnostics(self, action: str, payload: object, context: RuntimeSnapshot) -> object:
        from fastsim.runtime.contact_diagnostics import SimulationContactDiagnosticsRequest
        from fastsim.runtime.observations import freeze_observation_value

        self._require_prepared("simulation.contact_diagnostics")
        self._assert_authority("simulation.contact_diagnostics")
        if context.generation != self._generation or context.tick != self._local_tick:
            raise _SimulationQueryFault("stale_generation", "contact diagnostics context is stale")
        api, world = _api(), self._required_world()
        protocol = getattr(api, "ContactDiagnosticsWorld", None)
        if protocol is None or not isinstance(world, protocol):
            raise _SimulationQueryFault("unsupported", "provider does not expose contact.diagnostics@1")
        before = self._simulation_query_native_tick("simulation.contact_diagnostics")
        try:
            if action == "start":
                if type(payload) is not SimulationContactDiagnosticsRequest:
                    raise ValueError("invalid contact diagnostics selection")
                ids = (payload.subject_entity_id, *(p[0] for p in payload.partners))
                paths = {key: live.projected.path for key, live in self._live_rigids.items()}
                paths.update((key, live.projected.path) for key, live in self._live.items())
                if any(entity_id not in paths for entity_id in ids):
                    raise _SimulationQueryFault("lookup", "contact target is absent from the active Plan")
                request = api.ContactDiagnosticsRequest(
                    api.KinematicTarget("subject", paths[payload.subject_entity_id], payload.subject_link_name),
                    tuple(api.KinematicTarget(f"partner-{i}", paths[entity_id], link)
                          for i, (entity_id, link) in enumerate(payload.partners))
                    + tuple(api.StaticContactTarget(f"static-{i}", geometry_id)
                            for i, geometry_id in enumerate(payload.static_geometry_ids)),
                    payload.capacity_substeps, payload.max_contact_points,
                )
                result = world.start_contact_diagnostics(request)
            elif action == "read":
                epoch, after = cast(tuple[int, int], payload)
                batch = world.contact_diagnostics(epoch, after)
                if (type(batch) is not api.ContactDiagnosticsBatch or batch.epoch != epoch
                        or batch.generation != world.generation or batch.world_id != world.world_id):
                    raise ValueError("provider contact evidence identity is invalid")
                if batch.samples and batch.samples[0].sequence != after+1:
                    raise ValueError("provider contact evidence has a sequence gap")
                if batch.last_sequence < after or any(s.world_step > before.step_index for s in batch.samples):
                    raise ValueError("provider contact evidence has invalid time/cursor")
                result = freeze_observation_value({
                    **batch.to_dict(), "run_id": context.run_id, "runtime_generation": context.generation,
                    "sim_tick": context.tick, "native_origin_step": self._native_origin_step,
                })
            elif action == "stop":
                result = world.stop_contact_diagnostics()
            else:
                raise ValueError("unknown contact diagnostics operation")
        except _SimulationQueryFault:
            raise
        except api.UnsupportedCapabilityError as error:
            _scrub_exception(error)
            raise _SimulationQueryFault("unsupported", "provider contact diagnostics is unsupported") from None
        except Exception as error:
            _scrub_exception(error)
            raise _SimulationQueryFault(
                "integrity", "contact diagnostics failed; evidence is unavailable or incomplete",
            ) from None
        if world.tick != before:
            raise _SimulationQueryFault("integrity", "contact diagnostics unexpectedly advanced physics")
        return result

    def _simulation_performance(self, context: RuntimeSnapshot) -> SimulationPerformanceSnapshot:
        """Read the optional public provider port only on simulation authority."""

        self._validate_performance_context(context)
        local_counters = self._performance_counters
        if local_counters is None:
            return SimulationPerformanceSnapshot(
                run_id=context.run_id,
                generation=context.generation,
                sim_tick=context.tick,
                sim_time_s=context.sim_time_seconds,
                epoch=f"{self._generation}:{self._performance_epoch}:inactive",
                captured_monotonic_ns=0,
                counters=(),
                provider_supported=False,
                unavailable_reason="performance observation is inactive",
                enabled=False,
            )
        reason = self._performance_provider_reason
        if reason is not None:
            return SimulationPerformanceSnapshot(
                run_id=context.run_id,
                generation=context.generation,
                sim_tick=context.tick,
                sim_time_s=context.sim_time_seconds,
                epoch=f"{self._generation}:{self._performance_epoch}:unsupported",
                captured_monotonic_ns=monotonic_ns(),
                counters=local_counters.snapshot(),
                provider_supported=False,
                unavailable_reason=reason,
                enabled=True,
            )
        before = self._simulation_query_native_tick("simulation.performance")
        try:
            counters, provider_epoch, reason = _provider_performance(
                self._required_world(),
                _api(),
                expected_tick=before,
                world_id=self._projection.world_spec.world_id,
            )
        except (ValueError, TypeError) as error:
            _scrub_exception(error)
            raise _SimulationQueryFault("integrity", "provider performance snapshot is invalid") from None
        except Exception as error:
            _scrub_exception(error)
            raise _SimulationQueryFault("unavailable", "provider performance query is unavailable") from None
        return SimulationPerformanceSnapshot(
            run_id=context.run_id,
            generation=context.generation,
            sim_tick=context.tick,
            sim_time_s=context.sim_time_seconds,
            epoch=f"{self._generation}:{self._performance_epoch}:{provider_epoch}",
            captured_monotonic_ns=monotonic_ns(),
            counters=local_counters.snapshot() + counters,
            provider_supported=reason is None,
            unavailable_reason=reason,
            enabled=True,
        )

    def read_world_state(self) -> Mapping[str, WorldStateValue]:
        self._require_prepared("read_world_state")
        self._capture_state()
        assert self._provider_id is not None and self._provider_version is not None
        result: dict[str, WorldStateValue] = {}
        for entity_id, state in self._state_cache.items():
            projected = self._projection.articulation(entity_id)
            fields = self._world_state_schema_cache.get(entity_id)
            if fields is None:
                if len(set(state.joint_position_units)) == 1:
                    declarations = (
                        (
                            "joint_position",
                            "position",
                            None,
                            state.joint_position_units[0],
                            state.joint_positions.shape,
                        ),
                        (
                            "joint_velocity",
                            "velocity",
                            None,
                            state.joint_velocity_units[0],
                            state.joint_velocities.shape,
                        ),
                    )
                else:
                    declarations = tuple(
                        declaration
                        for index, joint in enumerate(projected.joint_names)
                        for declaration in (
                            (f"joint_position.{joint}", "position", index, state.joint_position_units[index], (1,)),
                            (f"joint_velocity.{joint}", "velocity", index, state.joint_velocity_units[index], (1,)),
                        )
                    )
                fields = tuple(
                    (
                        suffix,
                        source,
                        index,
                        WorldStateFieldSchema(
                            path=f"{entity_id}.{suffix}",
                            dtype="float64",
                            shape=shape,
                            unit=unit,
                            frame="none",
                            provider=self._provider_id,
                            provider_version=self._provider_version,
                            schema_version="1",
                            max_age_ticks=0,
                        ),
                    )
                    for suffix, source, index, unit, shape in declarations
                )
                self._world_state_schema_cache[entity_id] = fields
            for _suffix, source, index, schema in fields:
                source_values = state.joint_positions if source == "position" else state.joint_velocities
                values = source_values if index is None else source_values[index : index + 1]
                result[schema.path] = _trusted_world_state_value(schema, values)
        return result

    def read_observation(self, entity_id: str, provider_key: str) -> object:
        self._require_prepared("read_observation")
        if any(
            frame.entity_id == entity_id
            and provider_key in {f"{frame.prefix}.position", f"{frame.prefix}.quaternion_xyzw"}
            for frame in self._projection.frame_observations
        ):
            return self._read_frame_observation(provider_key)
        live_camera = self._live_cameras.get(entity_id)
        if live_camera is not None:
            return self._read_camera_observation(live_camera, provider_key)
        if entity_id != self._projection.default_entity_id:
            raise ObservationMissingError(f"no UniRoboSim observation for {entity_id}:{provider_key}")
        projected = self._projection.articulation(entity_id)
        homogeneous = len(set(projected.joint_position_units)) == 1
        value_name: str | None = None
        axis_index: int | None = None
        if homogeneous and provider_key in {"robot.joint_position", "robot.joint_velocity"}:
            value_name = "position" if provider_key.endswith("joint_position") else "velocity"
        elif not homogeneous:
            for candidate, name in (
                ("robot.joint_position.", "position"),
                ("robot.joint_velocity.", "velocity"),
            ):
                if provider_key.startswith(candidate):
                    joint = provider_key.removeprefix(candidate)
                    axis_index = projected.joint_indices.get(joint)
                    value_name = name if axis_index is not None else None
                    break
        if value_name is None:
            raise ObservationMissingError(f"no UniRoboSim observation for {entity_id}:{provider_key}")
        self._capture_state()
        state = self._state_cache[entity_id]
        values = state.joint_positions if value_name == "position" else state.joint_velocities
        if axis_index is None:
            return values.copy()
        return values[axis_index : axis_index + 1].copy()

    def _read_frame_observation(self, provider_key: str) -> np.ndarray[Any, Any]:
        """Read fixed native EE frames through selected owner links, never per-frame geometry."""
        if self._frame_observation_generation != self._generation:
            self._frame_observation_offsets.clear()
            self._frame_observation_cache.clear()
            self._frame_observation_generation = self._generation
        if provider_key in self._frame_observation_cache:
            return self._frame_observation_cache[provider_key].copy()
        frames = tuple(frame for frame in self._projection.frame_observations if frame.reference_name is None)
        if not self._frame_observation_offsets:
            capture = self._planning_capture()
            offsets = {}
            for frame in frames:
                path = self._live[frame.entity_id].projected.path.value
                entities = [entity for entity in capture.catalog.entities if entity.path == path]
                if len(entities) != 1:
                    raise RuntimeInvariantError("EE observation entity is missing or ambiguous")
                links = [
                    link
                    for link in capture.catalog.links
                    if link.entity_id == entities[0].entity_id and link.authored_name == frame.owner_link
                ]
                if len(links) != 1:
                    raise RuntimeInvariantError("EE observation owner link is missing or ambiguous")
                named = [
                    item
                    for item in capture.catalog.frames
                    if item.owner_entity_id == entities[0].entity_id
                    and item.owner_link_id == links[0].link_id
                    and item.name == frame.name
                ]
                if len(named) != 1:
                    raise RuntimeInvariantError("EE observation named frame is missing or ambiguous")
                owner = next(item.pose for item in capture.state.links if item.link_id == links[0].link_id)
                tcp = next(item.world_pose for item in capture.state.frames if item.frame_id == named[0].frame_id)
                inverse = (*(-v for v in owner.orientation_xyzw[:3]), owner.orientation_xyzw[3])
                offset = _rotate_vector(inverse, tuple(tcp.position_m[i] - owner.position_m[i] for i in range(3)))
                rotation = _quaternion_multiply(inverse, tcp.orientation_xyzw)
                offsets[frame.prefix] = (offset, rotation)
            self._frame_observation_offsets.update(offsets)
        api = _api()
        world = cast(Any, self._required_world())
        # A single owner link can supply several named TCPs.
        owners = tuple(dict.fromkeys((frame.entity_id, frame.owner_link) for frame in frames))
        targets = tuple(
            api.KinematicTarget(f"ee-{index}", self._live[entity].projected.path, link)
            for index, (entity, link) in enumerate(owners)
        )
        before = self._native_tick("frame.observation")
        states = _invoke(
            "frame.observation.read_selected_kinematics",
            self._projection.backend.alias,
            lambda: world.read_selected_kinematics(targets, 0),
        )
        if type(states) is not tuple or len(states) != len(targets):
            raise RuntimeInvariantError("EE observation selected state batch is invalid")
        poses = {}
        for owner_key, target, state in zip(owners, targets, states, strict=True):
            if (
                type(state) is not api.KinematicState
                or state.tick != before
                or state.target_id != target.target_id
                or state.entity_path != target.entity_path
                or state.link_name != target.link_name
            ):
                raise RuntimeInvariantError("EE observation owner state is invalid or stale")
            poses[owner_key] = state.pose
        if self._native_tick("frame.observation") != before:
            raise RuntimeInvariantError("EE observation changed tick during capture")
        staged = {}
        for frame in frames:
            pose = poses[(frame.entity_id, frame.owner_link)]
            offset, rotation = self._frame_observation_offsets[frame.prefix]
            rotated = _rotate_vector(pose.orientation_xyzw, offset)
            staged[f"{frame.prefix}.position"] = np.asarray(
                tuple(pose.position[i] + rotated[i] for i in range(3)), dtype=np.float64
            )
            staged[f"{frame.prefix}.quaternion_xyzw"] = np.asarray(
                _quaternion_multiply(pose.orientation_xyzw, rotation), dtype=np.float64
            )
        for frame in self._projection.frame_observations:
            if frame.reference_name is None:
                continue
            source = f"{frame.entity_id}.frames.{frame.name}"
            reference = f"{frame.entity_id}.frames.{frame.reference_name}"
            root_q = staged[f"{reference}.quaternion_xyzw"]
            inverse = tuple(-v for v in root_q[:3]) + (float(root_q[3]),)
            delta = tuple(staged[f"{source}.position"] - staged[f"{reference}.position"])
            staged[f"{frame.prefix}.position"] = np.asarray(_rotate_vector(inverse, delta), dtype=np.float64)
            staged[f"{frame.prefix}.quaternion_xyzw"] = np.asarray(
                _quaternion_multiply(inverse, tuple(staged[f"{source}.quaternion_xyzw"])), dtype=np.float64)
        self._frame_observation_cache.update(staged)
        return self._frame_observation_cache[provider_key].copy()

    def _read_camera_observation(self, live: _LiveCamera, provider_key: str) -> np.ndarray[Any, Any]:
        prefix = f"{live.projected.entity_id}."
        if not provider_key.startswith(prefix):
            raise ObservationMissingError(f"no UniRoboSim observation for {live.projected.entity_id}:{provider_key}")
        local_key = provider_key.removeprefix(prefix)
        if local_key not in {channel.key for channel in live.projected.channels}:
            raise ObservationMissingError(f"no UniRoboSim observation for {live.projected.entity_id}:{provider_key}")
        if local_key in {"rgb", "camera.rgb"}:
            return self._camera_rgb_array(live)
        if local_key == "camera.intrinsics":
            if live.projected.calibration is not None:
                return np.asarray(live.projected.calibration.intrinsics, dtype=np.float64).reshape(3, 3)
            focal = live.projected.width_px / (
                2.0 * math.tan(math.radians(live.projected.horizontal_fov_degrees) / 2.0)
            )
            return np.asarray(
                (
                    (focal, 0.0, live.projected.width_px / 2.0),
                    (0.0, focal, live.projected.height_px / 2.0),
                    (0.0, 0.0, 1.0),
                ),
                dtype=np.float64,
            )
        if live.projected.parent_entity_id is not None:
            position, orientation = self._mounted_camera_world_pose(live)
        else:
            position, orientation = live.projected.pose.position, live.projected.pose.orientation_xyzw
        if local_key == "camera.extrinsics.translation":
            return np.asarray(position, dtype=np.float64)
        if local_key == "camera.extrinsics.quaternion_xyzw":
            x, y, z, w = orientation
            optical = np.asarray((w, z, -y, -x), dtype=np.float64)
            norm = float(np.linalg.norm(optical))
            if not math.isfinite(norm) or norm <= 0.0:
                raise RuntimeInvariantError("camera pose quaternion is invalid")
            optical /= norm
            if optical[3] < 0.0:
                optical *= -1.0
            return optical
        raise ObservationMissingError(f"no UniRoboSim observation for {live.projected.entity_id}:{provider_key}")

    def _mounted_camera_world_pose(self, live: _LiveCamera) -> tuple[tuple[float, ...], tuple[float, ...]]:
        key = (self._generation, self._local_tick, live.projected.entity_id)
        cached = self._camera_pose_cache.get(key)
        if cached is not None:
            return cached
        if "state.kinematics.selected@1" not in self._declared_capabilities:
            raise RuntimeInvariantError("mounted-camera extrinsics require state.kinematics.selected@1")
        api = _api()
        world = cast(Any, self._required_world())
        cameras = tuple(
            camera for camera in self._live_cameras.values() if camera.projected.parent_entity_id is not None
        )
        targets = tuple(
            api.KinematicTarget(
                camera.projected.entity_id,
                self._live[camera.projected.parent_entity_id].projected.path,
                camera.projected.parent_link_name,
            )
            for camera in cameras
        )
        before = self._native_tick("camera.extrinsics")
        states = _invoke(
            "camera.extrinsics.read_selected_kinematics",
            self._projection.backend.alias,
            lambda: world.read_selected_kinematics(targets, 0),
        )
        if type(states) is not tuple or len(states) != len(targets):
            raise RuntimeInvariantError("mounted-camera parent state batch is invalid")
        staged = {}
        for camera, target, state in zip(cameras, targets, states, strict=True):
            if (
                type(state) is not api.KinematicState
                or state.tick != before
                or state.target_id != target.target_id
                or state.entity_path != target.entity_path
                or state.link_name != target.link_name
            ):
                raise RuntimeInvariantError("mounted-camera parent state is invalid or stale")
            pose = camera.projected.pose
            offset = _rotate_vector(state.pose.orientation_xyzw, pose.position)
            position = tuple(state.pose.position[index] + offset[index] for index in range(3))
            orientation = _quaternion_multiply(state.pose.orientation_xyzw, pose.orientation_xyzw)
            staged[(self._generation, self._local_tick, camera.projected.entity_id)] = (position, orientation)
        if self._native_tick("camera.extrinsics") != before:
            raise RuntimeInvariantError("mounted-camera parent read advanced the native clock")
        self._camera_pose_cache.update(staged)
        return self._camera_pose_cache[key]

    def _camera_rgb_array(self, live: _LiveCamera) -> np.ndarray[Any, Any]:
        key = (self._generation, self._local_tick, live.projected.entity_id)
        cached = self._camera_rgb_cache.get(key)
        if cached is not None:
            return cached
        due = self._due_uncached_rgb_cameras()
        if live not in due:
            due = (live,)
        world = cast(Any, self._required_world())
        try:
            batch_reader = world.read_sensors
        except AttributeError:
            return self._read_one_camera_rgb(live)
        if not callable(batch_reader):
            raise RuntimeInvariantError("camera batch reader is not callable")
        return self._read_camera_rgb_batch(due, batch_reader=batch_reader)[live.projected.entity_id]

    def _due_uncached_rgb_cameras(self, *, tick: int | None = None) -> tuple[_LiveCamera, ...]:
        selected_tick = self._local_tick if tick is None else tick
        demanded = frozenset(self._projection.observation_demand)
        due: list[_LiveCamera] = []
        for projected in self._projection.cameras:
            rgb_key = next(
                (
                    f"{projected.entity_id}.{channel.key}"
                    for channel in projected.channels
                    if channel.key in {"rgb", "camera.rgb"}
                ),
                None,
            )
            if (
                rgb_key is None
                or rgb_key not in demanded
                or not self._sensor_channel_is_due(rgb_key, tick=selected_tick)
                or (self._generation, selected_tick, projected.entity_id) in self._camera_rgb_cache
            ):
                continue
            live = self._live_cameras.get(projected.entity_id)
            if live is not None:
                due.append(live)
        return tuple(due)

    def _sensor_channel_is_due(self, key: str, *, tick: int | None = None) -> bool:
        tick = self._local_tick if tick is None else tick
        if tick == 0:
            return True
        rate = self._projection.sensor_hz.get(key)
        if rate is None:
            return True
        physics_hz = self._projection.physics_hz
        if self._projection.rate_policy == "exact":
            divisor = round(physics_hz / rate)
            return tick % divisor == 0
        physics = Fraction(str(physics_hz))
        sensor = Fraction(str(rate))
        return (tick * sensor) // physics > ((tick - 1) * sensor) // physics

    def _due_uncached_encoded_media(
        self,
        *,
        tick: int | None = None,
    ) -> tuple[tuple[object, _LiveCamera], ...]:
        selected_tick = self._local_tick if tick is None else tick
        due: list[tuple[object, _LiveCamera]] = []
        for descriptor in self._projection.media_demand:
            if (
                descriptor.source_channel in self._encoded_media_cache
                or not self._sensor_channel_is_due(descriptor.source_channel, tick=selected_tick)
            ):
                continue
            live = self._live_cameras.get(descriptor.entity_id)
            if live is None:
                raise RuntimeInvariantError("encoded media camera is unresolved")
            due.append((descriptor, live))
        return tuple(due)

    def _cache_encoded_media(
        self,
        due: tuple[tuple[object, _LiveCamera], ...],
        frames: tuple[object, ...],
        *,
        expected_tick: object,
        api: Any,
    ) -> None:
        if len(due) != len(frames):
            raise RuntimeInvariantError("encoded media batch size differs from locked demand")
        for (descriptor, live), frame in zip(due, frames, strict=True):
            if (
                not isinstance(frame, api.EncodedSensorFrame)
                or frame.handle != live.handle
                or frame.tick != expected_tick
                or frame.width_px != descriptor.width_px
                or frame.height_px != descriptor.height_px
                or frame.encoding != descriptor.encoding
                or frame.quality != descriptor.quality
                or frame.color_space != descriptor.color_space
                or frame.chroma_subsampling != descriptor.chroma_subsampling
            ):
                raise RuntimeInvariantError("encoded media frame differs from locked demand")
            self._encoded_media_cache[descriptor.source_channel] = frame

    def _capture_encoded_media(self, *, tick: int | None = None) -> tuple[EncodedMediaPayload, ...]:
        """Return due compressed frames for the current tick on the authority thread."""

        self._require_prepared("media.capture")
        due = self._due_uncached_encoded_media(tick=tick)
        if due:
            api = _api()
            world = cast(Any, self._required_world())
            reader = getattr(world, "read_encoded_sensors", None)
            if not callable(reader):
                raise RuntimeInvariantError("encoded media reader is unavailable")
            before = self._native_tick("media.capture")
            frames = _invoke(
                "media.capture",
                self._projection.backend.alias,
                lambda: reader(
                    tuple(
                        api.EncodedSensorRequest(
                            handle=live.handle,
                            encoding=descriptor.encoding,
                            quality=descriptor.quality,
                            color_space=descriptor.color_space,
                            chroma_subsampling=descriptor.chroma_subsampling,
                        )
                        for descriptor, live in due
                    )
                ),
            )
            after = self._native_tick("media.capture")
            if type(frames) is not tuple or after != before:
                raise RuntimeInvariantError("encoded media read changed the native tick")
            self._native_camera_reads += 1
            self._cache_encoded_media(due, frames, expected_tick=before, api=api)
        result = tuple(
            EncodedMediaPayload(descriptor, cast(Any, self._encoded_media_cache[descriptor.source_channel]).payload)
            for descriptor in self._projection.media_demand
            if descriptor.source_channel in self._encoded_media_cache
        )
        self._encoded_media_cache.clear()
        return result

    def _read_camera_rgb_batch(
        self,
        lives: tuple[_LiveCamera, ...],
        *,
        batch_reader: Callable[[Iterable[object]], object],
    ) -> Mapping[str, np.ndarray[Any, Any]]:
        api = _api()
        before = self._native_tick("camera.observation")
        try:
            samples = batch_reader(tuple(live.handle for live in lives))
        except BaseException as error:
            raise _runtime_error(
                "camera.observation",
                self._projection.backend.alias,
                "camera batch read failed",
            ) from error
        self._native_camera_reads += 1
        after = self._native_tick("camera.observation")
        if type(samples) is not tuple or len(samples) != len(lives) or after != before:
            raise RuntimeInvariantError("camera batch sample envelope is invalid")
        return self._cache_camera_rgb_samples(lives, samples, expected_tick=before, api=api)

    def _cache_camera_rgb_samples(
        self,
        lives: tuple[_LiveCamera, ...],
        samples: tuple[object, ...],
        *,
        expected_tick: object,
        api: Any,
    ) -> Mapping[str, np.ndarray[Any, Any]]:
        if len(samples) != len(lives):
            raise RuntimeInvariantError("camera batch sample envelope is invalid")
        staged: dict[str, np.ndarray[Any, Any]] = {}
        for live, sample in zip(lives, samples, strict=True):
            staged[live.projected.entity_id] = self._validated_camera_rgb_array(
                live,
                sample,
                expected_tick=expected_tick,
                api=api,
            )
        self._camera_rgb_cache.update(
            {
                (self._generation, self._local_tick, entity_id): array
                for entity_id, array in staged.items()
            }
        )
        return MappingProxyType(staged)

    def _read_one_camera_rgb(self, live: _LiveCamera) -> np.ndarray[Any, Any]:
        api = _api()
        world = cast(Any, self._required_world())
        before = self._native_tick("camera.observation")
        try:
            sample = world.read_sensor(live.handle)
        except BaseException as error:
            raise _runtime_error(
                "camera.observation",
                self._projection.backend.alias,
                "camera read failed",
            ) from error
        self._native_camera_reads += 1
        after = self._native_tick("camera.observation")
        if after != before:
            raise RuntimeInvariantError("camera sample envelope is invalid")
        array = self._validated_camera_rgb_array(live, sample, expected_tick=before, api=api)
        self._camera_rgb_cache[(self._generation, self._local_tick, live.projected.entity_id)] = array
        return array

    @staticmethod
    def _validated_camera_rgb_array(
        live: _LiveCamera,
        sample: object,
        *,
        expected_tick: object,
        api: Any,
    ) -> np.ndarray[Any, Any]:
        expected_modalities = tuple(api.CameraModality(value) for value in live.projected.modalities)
        if (
            not isinstance(sample, api.SensorSample)
            or sample.handle != live.handle
            or sample.tick != expected_tick
            or tuple(channel.modality for channel in sample.channels) != expected_modalities
        ):
            raise RuntimeInvariantError("camera sample envelope is invalid")
        channel = next(
            (item for item in sample.channels if item.modality is api.CameraModality.RGB),
            None,
        )
        if channel is None:
            raise ObservationMissingError("camera sample has no RGB channel")
        data = channel.data
        expected_shape = (1, live.projected.height_px, live.projected.width_px, 3)
        if (
            not isinstance(data, api.ArrayValue)
            or data.shape != expected_shape
            or data.dtype != "uint8"
            or data.device != "cpu"
            or data.is_packed is not True
        ):
            raise RuntimeInvariantError("camera RGB channel is invalid or unpacked")
        expected_bytes = live.projected.width_px * live.projected.height_px * 3
        payload = data.to_bytes()
        if type(payload) is not bytes or len(payload) != expected_bytes:
            raise RuntimeInvariantError("camera RGB byte payload is invalid")
        array = np.frombuffer(payload, dtype=np.uint8).reshape(
            live.projected.height_px,
            live.projected.width_px,
            3,
        )
        array.setflags(write=False)
        return array

    def _simulation_camera_rgb(self, entity_id: str, context: RuntimeSnapshot) -> CameraRgbFrame:
        """Read one packed RGB frame on authority without advancing physics."""

        self._validate_simulation_query_context(entity_id, context, group="sensors")
        live = self._live_cameras.get(entity_id)
        if live is None or "rgb" not in live.projected.modalities:
            raise _SimulationQueryFault("lookup", "RGB camera entity is not represented by the active Plan") from None
        cached = self._camera_rgb_cache.get((self._generation, self._local_tick, entity_id))
        if cached is not None:
            return CameraRgbFrame(
                run_id=context.run_id,
                generation=context.generation,
                sim_tick=context.tick,
                sim_time_s=context.sim_time_seconds,
                entity_id=entity_id,
                width_px=live.projected.width_px,
                height_px=live.projected.height_px,
                data=cached.tobytes(),
            )
        api = _api()
        world = cast(Any, self._required_world())
        before = self._simulation_query_native_tick("simulation.camera_rgb")
        try:
            sample = world.read_sensor(live.handle)
        except BaseException as error:
            _scrub_exception(error)
            raise _SimulationQueryFault("unavailable", "camera read failed") from None
        self._native_camera_reads += 1
        after = self._simulation_query_native_tick("simulation.camera_rgb")
        try:
            expected_modalities = tuple(api.CameraModality(value) for value in live.projected.modalities)
            if (
                not isinstance(sample, api.SensorSample)
                or sample.handle != live.handle
                or sample.tick != before
                or after != before
                or tuple(channel.modality for channel in sample.channels) != expected_modalities
            ):
                raise _SimulationQueryFault("integrity", "camera sample envelope is invalid")
            channel = next(channel for channel in sample.channels if channel.modality is api.CameraModality.RGB)
            data = channel.data
            expected_shape = (1, live.projected.height_px, live.projected.width_px, 3)
            if (
                channel.modality is not api.CameraModality.RGB
                or not isinstance(data, api.ArrayValue)
                or data.shape != expected_shape
                or data.dtype != "uint8"
                or data.device != "cpu"
                or data.is_packed is not True
            ):
                raise _SimulationQueryFault("integrity", "camera RGB channel is invalid or unpacked")
            expected_bytes = live.projected.width_px * live.projected.height_px * 3
            if expected_bytes > SIMULATION_QUERY_PAYLOAD_LIMIT_BYTES:
                raise _SimulationQueryFault("payload_too_large", "camera RGB payload exceeds 64 MiB")
            payload = data.to_bytes()
            if type(payload) is not bytes or len(payload) != expected_bytes:
                raise _SimulationQueryFault("integrity", "camera RGB byte payload is invalid")
            cached_array = np.frombuffer(payload, dtype=np.uint8).reshape(
                live.projected.height_px,
                live.projected.width_px,
                3,
            )
            cached_array.setflags(write=False)
            self._camera_rgb_cache[(self._generation, self._local_tick, entity_id)] = cached_array
            return CameraRgbFrame(
                run_id=context.run_id,
                generation=context.generation,
                sim_tick=context.tick,
                sim_time_s=context.sim_time_seconds,
                entity_id=entity_id,
                width_px=live.projected.width_px,
                height_px=live.projected.height_px,
                data=payload,
            )
        except _SimulationQueryFault:
            raise
        except BaseException as error:
            _scrub_exception(error)
            raise _SimulationQueryFault("integrity", "camera sample validation failed") from None

    def _simulation_particle_fluid(
        self,
        entity_id: str,
        context: RuntimeSnapshot,
    ) -> ParticleFluidSnapshot:
        """Read one detached fluid snapshot on authority without advancing physics."""

        self._validate_simulation_query_context(entity_id, context, group="fluids")
        live = self._live_fluids.get(entity_id)
        if live is None:
            raise _SimulationQueryFault(
                "lookup", "particle-fluid entity is not represented by the active Plan"
            ) from None
        api = _api()
        world = cast(Any, self._required_world())
        before = self._simulation_query_native_tick("simulation.particle_fluid")
        try:
            state = world.read_particle_fluid(live.handle)
        except BaseException as error:
            _scrub_exception(error)
            raise _SimulationQueryFault("unavailable", "particle-fluid read failed") from None
        self._native_fluid_reads += 1
        after = self._simulation_query_native_tick("simulation.particle_fluid")
        try:
            if not isinstance(state, api.ParticleFluidState):
                raise _SimulationQueryFault("integrity", "particle-fluid state envelope is invalid")
            particle_count = live.projected.particle_count
            expected_shape = (1, particle_count, 3)
            positions = state.particle_positions_m
            velocities = state.particle_velocities_m_s
            if (
                state.tick != before
                or after != before
                or not isinstance(positions, api.ArrayValue)
                or not isinstance(velocities, api.ArrayValue)
                or positions.shape != expected_shape
                or velocities.shape != expected_shape
                or positions.dtype not in {"float32", "float64"}
                or velocities.dtype not in {"float32", "float64"}
                or positions.device != "cpu"
                or velocities.device != "cpu"
            ):
                raise _SimulationQueryFault("integrity", "particle-fluid state envelope is invalid")
            byte_count = particle_count * 3 * 8 * 2
            if byte_count > SIMULATION_QUERY_PAYLOAD_LIMIT_BYTES:
                raise _SimulationQueryFault("payload_too_large", "particle-fluid payload exceeds 64 MiB")
            position_array = np.asarray(positions.values, dtype=np.float64).reshape(expected_shape)[0]
            velocity_array = np.asarray(velocities.values, dtype=np.float64).reshape(expected_shape)[0]
            return ParticleFluidSnapshot(
                run_id=context.run_id,
                generation=context.generation,
                sim_tick=context.tick,
                sim_time_s=context.sim_time_seconds,
                entity_id=entity_id,
                particle_count=particle_count,
                positions_m=position_array,
                velocities_m_s=velocity_array,
            )
        except _SimulationQueryFault:
            raise
        except BaseException as error:
            _scrub_exception(error)
            raise _SimulationQueryFault("integrity", "particle-fluid state validation failed") from None

    def _capture_recorded_render_state(
        self,
        context: RuntimeSnapshot,
    ) -> tuple[
        tuple[ArticulationRenderState, ...],
        tuple[RigidRenderState, ...],
        tuple[ParticleFluidRenderState, ...],
        tuple[DeformableRenderState, ...],
    ]:
        """Capture only the backend-neutral visual state demanded by Record."""

        self._require_prepared("render.state.capture")
        if type(context) is not RuntimeSnapshot or context.generation != self._generation:
            raise RuntimeInvariantError("render-state capture Runtime identity is stale")
        self._capture_state()
        articulations = tuple(
            ArticulationRenderState(
                entity_id=entity_id,
                joint_names=live.projected.joint_names,
                joint_positions=tuple(float(value) for value in self._state_cache[entity_id].joint_positions),
                joint_velocities=tuple(float(value) for value in self._state_cache[entity_id].joint_velocities),
                joint_position_units=self._state_cache[entity_id].joint_position_units,
                joint_velocity_units=self._state_cache[entity_id].joint_velocity_units,
            )
            for entity_id, live in self._live.items()
        )
        api = _api()
        world = cast(Any, self._required_world())
        before = self._native_tick("render.state.capture")
        rigids: list[RigidRenderState] = []
        for entity_id, live_rigid in self._live_rigids.items():
            rigid_state = _invoke(
                "render.state.capture.rigid",
                self._projection.backend.alias,
                lambda live_rigid=live_rigid: world.read_rigid_body(live_rigid.handle),
            )
            if (
                not isinstance(rigid_state, api.RigidBodyState)
                or rigid_state.tick != before
                or rigid_state.positions_m.shape != (1, 3)
                or rigid_state.orientations_xyzw.shape != (1, 4)
            ):
                raise RuntimeInvariantError("recorded rigid render-state is invalid or stale")
            rigids.append(
                RigidRenderState(
                    entity_id=entity_id,
                    position_m=cast(
                        tuple[float, float, float],
                        tuple(float(value) for value in rigid_state.positions_m.rows()[0]),
                    ),
                    orientation_xyzw=cast(
                        tuple[float, float, float, float],
                        tuple(float(value) for value in rigid_state.orientations_xyzw.rows()[0]),
                    ),
                    linear_velocity_m_s=cast(
                        tuple[float, float, float],
                        tuple(float(value) for value in rigid_state.linear_velocities_m_s.rows()[0]),
                    ),
                    angular_velocity_rad_s=cast(
                        tuple[float, float, float],
                        tuple(float(value) for value in rigid_state.angular_velocities_rad_s.rows()[0]),
                    ),
                )
            )
        particle_fluids: list[ParticleFluidRenderState] = []
        for entity_id, live_fluid in self._live_fluids.items():
            fluid_state = _invoke(
                "render.state.capture.fluid",
                self._projection.backend.alias,
                lambda live_fluid=live_fluid: world.read_particle_fluid(live_fluid.handle),
            )
            positions = getattr(fluid_state, "particle_positions_m", None)
            count = live_fluid.projected.particle_count
            if (
                not isinstance(fluid_state, api.ParticleFluidState)
                or fluid_state.tick != before
                or not isinstance(positions, api.ArrayValue)
                or positions.shape != (1, count, 3)
                or positions.dtype not in {"float32", "float64"}
                or positions.device != "cpu"
            ):
                raise RuntimeInvariantError("recorded particle-fluid render-state is invalid or stale")
            try:
                packed = np.asarray(positions.values, dtype="<f4").reshape(count, 3).tobytes(order="C")
            except (OverflowError, TypeError, ValueError) as error:
                raise RuntimeInvariantError("recorded particle-fluid positions cannot be packed") from error
            colors = getattr(fluid_state, "particle_colors_rgba", None)
            packed_colors = None
            if colors is not None:
                if not isinstance(colors, api.ArrayValue) or colors.shape != (1, count, 4) or colors.dtype != "float32" or colors.device != "cpu":
                    raise RuntimeInvariantError("recorded fluid colors must be native CPU float32 RGBA matching particles")
                packed_colors = np.asarray(colors.values, dtype="<f4").reshape(count, 4).tobytes(order="C")
            particle_fluids.append(ParticleFluidRenderState(entity_id, count, packed, packed_colors))
        deformables: list[DeformableRenderState] = []
        for entity_id, live_soft in self._live_deformables.items():
            soft_state = world.read_deformable(live_soft.handle)
            positions = soft_state.node_positions_m
            count = len(next(item for item in self._capture_deformable_topologies() if item.entity_id == entity_id).rest_positions_m)
            if soft_state.tick != before or positions.shape != (1, count, 3):
                raise RuntimeInvariantError("recorded deformable topology or tick differs from the active Plan")
            if positions.dtype != "float32":
                raise RuntimeInvariantError("deformable render capture requires native float32; refusing precision loss")
            packed = np.asarray(positions.values, dtype="<f4").reshape(count, 3).tobytes(order="C")
            deformables.append(DeformableRenderState(entity_id, count, packed))
        if self._native_tick("render.state.capture") != before:
            raise RuntimeInvariantError("render-state capture advanced the native physics clock")
        return articulations, tuple(rigids), tuple(particle_fluids), tuple(deformables)

    def _capture_deformable_topologies(self):
        world = self._required_world()
        cache_key = (id(world), self._generation)
        cached = getattr(self, "_recorded_deformable_topology_cache", None)
        if cached is not None and cached[0] == cache_key:
            return cached[1]
        result = []
        for entity_id, live in self._live_deformables.items():
            value = world.read_deformable_topology(live.handle)
            def rows(array, width, kind):
                if array is None:
                    return ()
                return tuple(tuple(kind(x) for x in row) for row in np.asarray(array.values).reshape(-1, width))
            result.append(DeformableRenderTopology(entity_id, value.topology.value,
                rows(value.rest_positions_m, 3, float), rows(value.surface_triangles, 3, int),
                rows(value.tetrahedra, 4, int)))
        result = tuple(result)
        self._recorded_deformable_topology_cache = (cache_key, result)
        return result

    def _capture_recorded_geometry(
        self,
        context: RuntimeSnapshot,
        geometry_ids: tuple[str, ...],
        rigids: tuple[RigidRenderState, ...],
        *,
        applied_frame: RecordedRenderStateEnvelope | None = None,
    ) -> tuple[GeometryRenderState, ...]:
        """Project selected actual body poses in the render capture transaction.

        The immutable planning catalog supplies ownership/local geometry only.
        No planning state is read, mapped, published or revalidated here.
        """
        self._require_prepared("render.state.capture.geometry")
        if type(context) is not RuntimeSnapshot or context.generation != self._generation:
            raise RuntimeInvariantError("recorded geometry Runtime identity is stale")
        if applied_frame is None:
            expected_tick = self._local_tick
            expected_time = self._local_tick * self._projection.physics_dt_seconds
        else:
            # Replay commits use the source visual clock without stepping physics.
            # Only the root's immutable applied frame supplies this alternate clock.
            if type(applied_frame) is not RecordedRenderStateEnvelope or rigids != applied_frame.rigids:
                raise RuntimeInvariantError("recorded geometry applied frame is invalid")
            expected_tick, expected_time = applied_frame.sim_tick, applied_frame.sim_time_s
        if context.tick != expected_tick or not math.isclose(
            context.sim_time_seconds,
            expected_time,
            rel_tol=1e-12,
            abs_tol=1e-12,
        ):
            raise RuntimeInvariantError("recorded geometry Runtime identity is stale")
        if not geometry_ids:
            return ()
        api = _api()
        world = cast(Any, self._required_world())
        static = self._planning_static_view
        if static is None:
            raise RuntimeInvariantError("recorded geometry requires an admitted scene.geometry catalog")
        current_catalog = _invoke(
            "render.state.capture.geometry.catalog",
            self._projection.backend.alias,
            lambda: cast(Any, world).planning_scene_catalog(0),
        )
        if world.generation != static.key[0] or (
            current_catalog is not static.catalog
            and (
                type(current_catalog) is not api.PlanningSceneCatalog
                or _planning_catalog_static_key(current_catalog) != static.key
            )
        ):
            self._invalidate_planning_static_view()
            raise RuntimeInvariantError("recorded geometry catalog is stale; admission must be refreshed")
        cached = self._recorded_geometry_layout
        if cached is None or cached.static_key != static.key or cached.geometry_ids != geometry_ids:
            entities = {item.entity_id: item for item in static.catalog.entities}
            links = {item.link_id: item for item in static.catalog.links}
            projected_by_path = {item.path.value: item.entity_id for item in self._projection.entities}
            targets_by_link: dict[str, Any] = {}
            rigid_by_link: dict[str, str] = {}
            selected_entries: list[Any] = []
            for geometry_id in geometry_ids:
                entry = static.geometry_by_id.get(geometry_id)
                if entry is None or entry.owner_link_id is None:
                    raise RuntimeInvariantError("recorded geometry must name a catalogued physical-link geometry")
                link = links[entry.owner_link_id]
                entity = entities[link.entity_id]
                logical_id = projected_by_path.get(entity.path)
                if logical_id is not None and logical_id in self._live_rigids:
                    if entity.link_ids != (link.link_id,):
                        raise RuntimeInvariantError("recorded rigid geometry must have one physical body")
                    rigid_by_link[link.link_id] = logical_id
                elif logical_id is not None and logical_id in self._live:
                    targets_by_link[link.link_id] = api.KinematicTarget(
                        link.link_id, self._live[logical_id].projected.path, link.authored_name
                    )
                else:
                    raise RuntimeInvariantError("recorded geometry body is absent from the active render-state scope")
                selected_entries.append(entry)
            if targets_by_link and "state.kinematics.selected@1" not in self._declared_capabilities:
                raise RuntimeInvariantError("recorded geometry requires state.kinematics.selected@1")
            cached = _RecordedGeometryLayout(
                static.key,
                geometry_ids,
                tuple(selected_entries),
                tuple(targets_by_link.values()),
                MappingProxyType(rigid_by_link),
            )
            self._recorded_geometry_layout = cached
        targets = cached.targets
        before = self._native_tick("render.state.capture.geometry")
        expected_time = self._native_origin_time + self._local_tick * self._projection.physics_dt_seconds
        if before.step_index != self._native_origin_step + self._local_tick or not math.isclose(
            before.sim_time_seconds,
            expected_time,
            rel_tol=1e-12,
            abs_tol=1e-12,
        ):
            raise RuntimeInvariantError("recorded geometry native tick is outside the FastSim envelope")
        states = (
            ()
            if not targets
            else _invoke(
                "render.state.capture.geometry",
                self._projection.backend.alias,
                lambda: cast(Any, world).read_selected_kinematics(targets, 0),
            )
        )
        if type(states) is not tuple or len(states) != len(targets):
            raise RuntimeInvariantError("recorded geometry selected body batch is invalid")
        poses: dict[str, tuple[tuple[float, ...], tuple[float, ...]]] = {}
        for target, state in zip(targets, states, strict=True):
            if (
                type(state) is not api.KinematicState
                or state.tick != before
                or state.target_id != target.target_id
                or state.entity_path != target.entity_path
                or state.link_name != target.link_name
            ):
                raise RuntimeInvariantError("recorded geometry selected body is invalid or stale")
            poses[target.target_id] = (state.pose.position, state.pose.orientation_xyzw)
        rigid_states = {item.entity_id: item for item in rigids}
        for link_id, logical_id in cached.rigid_by_link.items():
            rigid = rigid_states.get(logical_id)
            if type(rigid) is not RigidRenderState:
                raise RuntimeInvariantError("recorded geometry rigid is missing from the source frame")
            poses[link_id] = (rigid.position_m, rigid.orientation_xyzw)
        if self._native_tick("render.state.capture.geometry") != before:
            raise RuntimeInvariantError("recorded geometry capture advanced the native physics clock")
        result: list[GeometryRenderState] = []
        for entry in cached.entries:
            position, orientation = poses[entry.owner_link_id]
            local = entry.parent_frame_T_geometry
            offset = _rotate_vector(orientation, local.position_m)
            result.append(
                GeometryRenderState(
                    entry.geometry_id,
                    cast(tuple[float, float, float], tuple(position[i] + offset[i] for i in range(3))),
                    _quaternion_multiply(orientation, local.orientation_xyzw),
                )
            )
        return tuple(result)

    def _supports_render_visibility(self) -> bool:
        return "render.visibility.apply@1" in self._declared_capabilities and callable(getattr(self._world, "apply_render_visibility", None))

    def _apply_render_visibility(self, overrides):
        from unirobosim import RenderVisibilityOverride, RenderVisibilityReceipt
        from fastsim.runtime.render_state import _render_visibility_options
        if not self._supports_render_visibility():
            raise RuntimeError("backend does not support render visibility")
        requests = _render_visibility_options(overrides)
        entity = self._projection.entity("environment")
        if entity.entity_kind != "environment":
            raise RuntimeError("render visibility target must be the environment")
        typed = tuple(RenderVisibilityOverride(entity.path, item["relative_prim_path"], item["expected_visibility"], item["visibility"]) for item in requests)
        world = self._required_world()
        before = world.tick
        applied = world.apply_render_visibility(typed)
        if world.tick != before or type(applied) is not tuple or len(applied) != len(typed):
            raise RuntimeError("invalid render visibility settlement")
        receipts = []
        for request, expected, actual in zip(requests, typed, applied, strict=True):
            if type(actual) is not RenderVisibilityReceipt or actual.override != expected:
                raise RuntimeError("render visibility receipt differs from request")
            receipts.append({**dict(request), "native_prim_path": actual.native_prim_path, "before_visibility": actual.before_visibility, "before_effective_visibility": actual.before_effective_visibility, "visibility": actual.visibility, "effective_visibility": actual.effective_visibility})
        return tuple(receipts)

    def _supports_render_quality(self) -> bool:
        return "render.quality@1" in self._declared_capabilities and callable(
            getattr(self._world, "configure_render_quality", None)
        )

    def _configure_render_quality(self, gi: bool, ao: bool) -> None:
        if not self._supports_render_quality():
            raise _runtime_error(
                "render.quality", self._projection.backend.alias,
                "requested render quality requires render.quality@1 and configure_render_quality",
            )
        requested = (gi, ao)
        if self._render_quality_effective == requested:
            return
        world = cast(Any, self._required_world())
        before = world.tick
        effective = _invoke(
            "render.quality", self._projection.backend.alias,
            lambda: world.configure_render_quality(enable_global_illumination=gi, enable_ambient_occlusion=ao),
        )
        if (
            type(effective) is not tuple
            or len(effective) != 2
            or any(type(value) is not bool for value in effective)
            or effective != requested
            or world.tick != before
        ):
            raise _runtime_error(
                "render.quality", self._projection.backend.alias,
                "render quality readback differs or configuration advanced the physics clock",
            )
        self._render_quality_effective = requested
        if self._render_quality_first_apply is None:
            self._render_quality_first_apply = {
                "native_camera_reads": self._native_camera_reads,
                "step_index": before.step_index,
                "sim_time_seconds": before.sim_time_seconds,
            }
        self._record(f"render.quality.applied:gi={gi},ao={ao}")

    def _apply_recorded_render_state(
        self,
        frame: RecordedRenderStateEnvelope,
        context: RuntimeSnapshot,
        target_generation: int,
        *,
        enable_global_illumination: bool | None = None,
        enable_ambient_occlusion: bool | None = None,
        appearance: object = None,
        structural_compatibility: bool = False,
        visibility_overrides: tuple = (),
    ) -> RenderStateApplyResult:
        """Restore one visual frame directly, without stepping or planning updates."""

        self._require_prepared("render.state.apply")
        if visibility_overrides and structural_compatibility:
            raise ValueError("visibility overrides require strict replay compatibility")
        if (
            type(frame) is not RecordedRenderStateEnvelope
            or type(context) is not RuntimeSnapshot
            or target_generation != self._generation
            or context.generation != self._generation
        ):
            return self._render_state_rejected(
                frame,
                context,
                RenderStateErrorCode.STALE_GENERATION,
                "target generation changed",
            )
        if frame.sim_tick <= context.tick or frame.sim_time_s <= context.sim_time_seconds:
            return self._render_state_rejected(
                frame,
                context,
                RenderStateErrorCode.INVALID_REQUEST,
                "render frames must advance the committed replay clock strictly",
            )
        world = cast(Any, self._required_world())
        if enable_global_illumination is not None or enable_ambient_occlusion is not None:
            if type(enable_global_illumination) is not bool or type(enable_ambient_occlusion) is not bool:
                raise RuntimeError("render quality options must both be booleans")
            if self._projection.launch_profile != "headless-physics":
                overrides = self._projection.render_quality_overrides
                self._configure_render_quality(
                    overrides.get("enable_global_illumination", enable_global_illumination),
                    overrides.get("enable_ambient_occlusion", enable_ambient_occlusion),
                )
        api = _api()
        frame_writer = getattr(world, "apply_render_state", None)
        render_types = tuple(
            getattr(api, name, None)
            for name in (
                "PackedFloat32Array",
                "RenderArticulationState",
                "RenderParticleFluidState",
                "RenderRigidBodyState",
                "RenderStateFrame",
                "RenderStateResult",
            )
        )
        if (
            RENDER_STATE_WRITE_CAPABILITY not in self._declared_capabilities
            or not callable(frame_writer)
            or any(not isinstance(value, type) for value in render_types)
        ):
            return self._render_state_rejected(
                frame,
                context,
                RenderStateErrorCode.UNSUPPORTED,
                "backend lacks render.state.apply@1 / World.apply_render_state",
            )
        live_articulations: list[tuple[ArticulationRenderState, _LiveArticulation]] = []
        live_rigids: list[tuple[RigidRenderState, _LiveRigid]] = []
        live_fluids: list[tuple[ParticleFluidRenderState, _LiveParticleFluid]] = []
        for articulation_state in frame.articulations:
            live_articulation = self._live.get(articulation_state.entity_id)
            if (
                live_articulation is None
                or articulation_state.joint_names != live_articulation.projected.joint_names
                or articulation_state.joint_position_units != live_articulation.projected.joint_position_units
            ):
                return self._render_state_rejected(
                    frame,
                    context,
                    RenderStateErrorCode.INVALID_REQUEST,
                    f"articulation {articulation_state.entity_id!r} differs from the active Plan",
                )
            live_articulations.append((articulation_state, live_articulation))
        for rigid_state in frame.rigids:
            live_rigid = self._live_rigids.get(rigid_state.entity_id)
            if live_rigid is None:
                return self._render_state_rejected(
                    frame,
                    context,
                    RenderStateErrorCode.INVALID_REQUEST,
                    f"rigid {rigid_state.entity_id!r} differs from the active Plan",
                )
            live_rigids.append((rigid_state, live_rigid))
        for fluid_state in frame.particle_fluids:
            live_fluid = self._live_fluids.get(fluid_state.entity_id)
            if live_fluid is None or fluid_state.particle_count != live_fluid.projected.particle_count:
                return self._render_state_rejected(
                    frame,
                    context,
                    RenderStateErrorCode.INVALID_REQUEST,
                    f"fluid {fluid_state.entity_id!r} differs from the active Plan",
                )
            live_fluids.append((fluid_state, live_fluid))
        live_deformables = []
        for soft_state in frame.deformables:
            live_soft = self._live_deformables.get(soft_state.entity_id)
            if live_soft is None or soft_state.node_count != world.read_deformable_topology(live_soft.handle).node_count:
                return self._render_state_rejected(frame, context, RenderStateErrorCode.INVALID_REQUEST,
                    f"deformable {soft_state.entity_id!r} differs from the active Plan")
            live_deformables.append((soft_state, live_soft))
        if structural_compatibility:
            try:
                self._validate_structural_render(frame, appearance, context)
            except (ValueError, RuntimeError) as error:
                return self._render_state_rejected(frame, context, RenderStateErrorCode.INVALID_REQUEST,
                    "structural render rejected: " + str(error)[:512])
        try:
            assert callable(frame_writer)
            (
                packed_float32_array,
                render_articulation_state,
                render_particle_fluid_state,
                render_rigid_body_state,
                render_state_frame,
                render_state_result,
            ) = cast(tuple[type, type, type, type, type, type], render_types)
            native_frame = render_state_frame(
                articulations=tuple(
                    render_articulation_state(
                        handle=live_articulation.handle,
                        joint_positions=api.ArrayValue(
                            shape=(1, len(articulation_state.joint_positions)),
                            values=articulation_state.joint_positions,
                            dtype="float64",
                        ),
                        joint_velocities=api.ArrayValue(
                            shape=(1, len(articulation_state.joint_velocities)),
                            values=articulation_state.joint_velocities,
                            dtype="float64",
                        ),
                        environment_indices=(0,),
                        degree_of_freedom_indices=tuple(range(len(articulation_state.joint_positions))),
                        root_positions_m=(
                            None
                            if articulation_state.root_position_m is None
                            else api.ArrayValue((1, 3), articulation_state.root_position_m, dtype="float64")
                        ),
                        root_orientations_xyzw=(
                            None
                            if articulation_state.root_orientation_xyzw is None
                            else api.ArrayValue((1, 4), articulation_state.root_orientation_xyzw, dtype="float64")
                        ),
                        root_linear_velocities_m_s=(
                            None
                            if articulation_state.root_linear_velocity_m_s is None
                            else api.ArrayValue((1, 3), articulation_state.root_linear_velocity_m_s, dtype="float64")
                        ),
                        root_angular_velocities_rad_s=(
                            None
                            if articulation_state.root_angular_velocity_rad_s is None
                            else api.ArrayValue((1, 3), articulation_state.root_angular_velocity_rad_s, dtype="float64")
                        ),
                    )
                    for articulation_state, live_articulation in live_articulations
                ),
                rigid_bodies=tuple(
                    render_rigid_body_state(
                        handle=live_rigid.handle,
                        positions_m=api.ArrayValue((1, 3), rigid_state.position_m, dtype="float64"),
                        orientations_xyzw=api.ArrayValue(
                            (1, 4),
                            rigid_state.orientation_xyzw,
                            dtype="float64",
                        ),
                        linear_velocities_m_s=api.ArrayValue(
                            (1, 3),
                            rigid_state.linear_velocity_m_s,
                            dtype="float64",
                        ),
                        angular_velocities_rad_s=api.ArrayValue(
                            (1, 3),
                            rigid_state.angular_velocity_rad_s,
                            dtype="float64",
                        ),
                        environment_indices=(0,),
                    )
                    for rigid_state, live_rigid in live_rigids
                ),
                deformables=tuple(
                    api.RenderDeformableState(handle=live_soft.handle,
                        positions_m=packed_float32_array(shape=(1, soft_state.node_count, 3), data=soft_state.positions_f32le),
                        environment_indices=(0,))
                    for soft_state, live_soft in live_deformables
                ),
                particle_fluids=tuple(
                    render_particle_fluid_state(
                        handle=live_fluid.handle,
                        positions_m=packed_float32_array(
                            shape=(1, fluid_state.particle_count, 3),
                            data=fluid_state.positions_f32le,
                        ),
                        velocities_m_s=None,
                        environment_indices=(0,),
                        first_particle_index=0,
                        colors_rgba=None if fluid_state.colors_rgba_f32le is None else packed_float32_array(
                            shape=(1, fluid_state.particle_count, 4), data=fluid_state.colors_rgba_f32le),
                    )
                    for fluid_state, live_fluid in live_fluids
                ),
            )
            appearance_notes = self._apply_appearance(appearance) if appearance is not None else ()
            visibility_receipts = self._apply_render_visibility(visibility_overrides) if visibility_overrides else ()
            before = self._native_tick("render.state.apply")
            settlement = frame_writer(native_frame)
            after = self._native_tick("render.state.apply")
            expected_count = len(live_articulations) + len(live_rigids) + len(live_fluids) + len(live_deformables)
            if (
                type(settlement) is not render_state_result
                or after != before
                or settlement.tick != after
                or settlement.generation != self._generation
                or settlement.articulation_count != len(live_articulations)
                or settlement.rigid_body_count != len(live_rigids)
                or settlement.particle_fluid_count != len(live_fluids)
                or getattr(settlement, "deformable_count", 0) != len(live_deformables)
                or settlement.state_revision <= self._render_state_revision
                or expected_count <= 0
            ):
                raise RuntimeInvariantError("atomic render-state apply returned an invalid settlement")
            self._render_state_revision = settlement.state_revision
            self._native_commands += 1
        except BaseException as error:
            detail = render_failure_detail(error)
            _scrub_exception(error)
            raise RuntimeInvariantError("backend rejected direct recorded render-state application: " + detail) from None
        self._invalidate_caches()
        self._record("render.state.applied")
        return RenderStateApplyResult(
            status=RenderStateApplyStatus.APPLIED,
            source_run_id=frame.run_id,
            source_generation=frame.generation,
            source_sim_tick=frame.sim_tick,
            target_run_id=context.run_id,
            target_generation=context.generation,
            target_sim_tick=frame.sim_tick,
            applied_entity_count=len(frame.articulations) + len(frame.rigids) + len(frame.particle_fluids) + len(frame.deformables),
            appearance_conversion_notes=appearance_notes,
            render_visibility_overrides=visibility_receipts,
        )

    def _render_state_rejected(
        self,
        frame: RecordedRenderStateEnvelope,
        context: RuntimeSnapshot,
        code: RenderStateErrorCode,
        message: str,
    ) -> RenderStateApplyResult:
        return RenderStateApplyResult(
            status=RenderStateApplyStatus.REJECTED,
            source_run_id=frame.run_id,
            source_generation=frame.generation,
            source_sim_tick=frame.sim_tick,
            target_run_id=context.run_id,
            target_generation=context.generation,
            target_sim_tick=context.tick,
            applied_entity_count=0,
            error_code=code,
            message=message,
        )

    def _simulation_deformable(
        self,
        entity_id: str,
        context: RuntimeSnapshot,
    ) -> DeformableSnapshot:
        """Read one detached deformable-node snapshot without advancing physics."""

        self._validate_simulation_query_context(entity_id, context, group="deformables")
        live = self._live_deformables.get(entity_id)
        if live is None:
            raise _SimulationQueryFault(
                "lookup", "deformable entity is not represented by the active Plan"
            ) from None
        api = _api()
        world = cast(Any, self._required_world())
        before = self._simulation_query_native_tick("simulation.deformable")
        try:
            state = world.read_deformable(live.handle)
        except BaseException as error:
            _scrub_exception(error)
            raise _SimulationQueryFault("unavailable", "deformable read failed") from None
        self._native_deformable_reads += 1
        after = self._simulation_query_native_tick("simulation.deformable")
        try:
            if not isinstance(state, api.DeformableState):
                raise _SimulationQueryFault("integrity", "deformable state envelope is invalid")
            node_count = live.projected.node_count
            if "deformable.topology.read@1" in self._declared_capabilities:
                node_count = len(next(item for item in self._capture_deformable_topologies()
                    if item.entity_id == entity_id).rest_positions_m)
            expected_shape = (1, node_count, 3)
            positions = state.node_positions_m
            velocities = state.node_velocities_m_s
            if (
                state.tick != before
                or after != before
                or not isinstance(positions, api.ArrayValue)
                or not isinstance(velocities, api.ArrayValue)
                or positions.shape != expected_shape
                or velocities.shape != expected_shape
                or positions.dtype not in {"float32", "float64"}
                or velocities.dtype not in {"float32", "float64"}
                or positions.device != "cpu"
                or velocities.device != "cpu"
            ):
                raise _SimulationQueryFault("integrity", "deformable state envelope is invalid")
            byte_count = node_count * 3 * 8 * 2
            if byte_count > SIMULATION_QUERY_PAYLOAD_LIMIT_BYTES:
                raise _SimulationQueryFault("payload_too_large", "deformable payload exceeds 64 MiB")
            position_array = np.asarray(positions.values, dtype=np.float64).reshape(expected_shape)[0]
            velocity_array = np.asarray(velocities.values, dtype=np.float64).reshape(expected_shape)[0]
            return DeformableSnapshot(
                run_id=context.run_id,
                generation=context.generation,
                sim_tick=context.tick,
                sim_time_s=context.sim_time_seconds,
                entity_id=entity_id,
                node_count=node_count,
                positions_m=position_array,
                velocities_m_s=velocity_array,
            )
        except _SimulationQueryFault:
            raise
        except BaseException as error:
            _scrub_exception(error)
            raise _SimulationQueryFault("integrity", "deformable state validation failed") from None

    def _emit_particle_fluid(
        self,
        entity_id: str,
        particle_indices: tuple[int, ...],
        positions_m: tuple[tuple[float, float, float], ...],
        velocities_m_s: tuple[tuple[float, float, float], ...],
    ) -> None:
        """Re-seed selected particles on simulation authority before physics."""

        self._require_prepared("fluid.emitters")
        live = self._live_fluids.get(entity_id)
        if live is None:
            raise RuntimeInvariantError(f"fluid emitter entity {entity_id!r} is unavailable")
        if (
            not particle_indices
            or len(positions_m) != len(particle_indices)
            or len(velocities_m_s) != len(particle_indices)
        ):
            raise RuntimeInvariantError("fluid emitter batch shape is invalid")
        if particle_indices[0] < 0 or particle_indices[-1] >= live.projected.particle_count:
            raise RuntimeInvariantError("fluid emitter particle selection is out of bounds")
        api = _api()
        world = cast(Any, self._required_world())

        def command(mode: object, values: tuple[tuple[float, float, float], ...]) -> object:
            flattened = tuple(component for vector in values for component in vector)
            return api.ParticleFluidCommand(
                handle=live.handle,
                mode=mode,
                targets=api.ArrayValue(
                    shape=(1, len(particle_indices), 3),
                    values=flattened,
                    dtype="float64",
                ),
                environment_indices=(0,),
                particle_indices=particle_indices,
            )

        try:
            world.apply_particle_fluid_command(command(api.PointCommandMode.POSITION, positions_m))
            world.apply_particle_fluid_command(command(api.PointCommandMode.VELOCITY, velocities_m_s))
        except BaseException as error:
            raise _runtime_error(
                "fluid.emitters",
                self._projection.backend.alias,
                "particle emission failed",
            ) from error
        self._native_commands += 2

    def _fluid_attachment_states(
        self,
        parent_keys: tuple[tuple[str, str | None], ...],
    ) -> dict[
        tuple[str, str | None],
        tuple[
            tuple[float, float, float],
            tuple[float, float, float, float],
            tuple[float, float, float],
            tuple[float, float, float],
        ],
    ]:
        """Resolve only selected parents; link reads never open geometry."""

        if (
            type(parent_keys) is not tuple
            or any(
                type(item) is not tuple
                or len(item) != 2
                or type(item[0]) is not str
                or (item[1] is not None and type(item[1]) is not str)
                for item in parent_keys
            )
        ):
            raise RuntimeInvariantError("fluid attachment parent selection is invalid")
        if not parent_keys:
            return {}
        result = self._fluid_direct_attachment_states(parent_keys)
        unresolved = tuple(key for key in parent_keys if key not in result)
        if not unresolved:
            return result
        planning_available = any(
            requirement.capability.value == "planning.scene@2"
            for requirement in self._projection.world_spec.requirements
        )
        if not planning_available:
            parent_id, link_name = unresolved[0]
            raise RuntimeInvariantError(
                f"fluid attachment parent {parent_id!r} link {link_name!r} is unavailable; "
                "use a scene entity plus authored link_name"
            )
        capture = self._planning_capture()
        catalog = capture.catalog
        state = capture.state
        frame_descriptors = {item.frame_id: item for item in catalog.frames}
        entity_descriptors = {item.entity_id: item for item in catalog.entities}
        link_descriptors = {item.link_id: item for item in catalog.links}
        frame_states = {item.frame_id: item.world_pose for item in state.frames}
        entity_states = {item.entity_id: item for item in state.entities}
        link_states = {item.link_id: item for item in state.links}
        for key in unresolved:
            parent_id, link_name = key
            if link_name is not None:
                raise RuntimeInvariantError(
                    f"fluid attachment entity {parent_id!r} link {link_name!r} is absent from the active Plan"
                )
            frame_id = parent_id
            twist = None
            frame = frame_descriptors.get(parent_id)
            if frame is not None:
                if frame.owner_link_id is not None:
                    twist = link_states.get(frame.owner_link_id)
                elif frame.owner_entity_id is not None:
                    twist = entity_states.get(frame.owner_entity_id)
            else:
                entity = entity_descriptors.get(parent_id)
                if entity is None:
                    # UniRoboSim providers own raw entity IDs. FastSim public
                    # entity IDs are closed against their immutable projected
                    # EntityPath, exactly as the planning mapper does.
                    projected = next(
                        (item for item in self._projection.entities if item.entity_id == parent_id),
                        None,
                    )
                    if projected is not None:
                        matches = tuple(
                            item for item in catalog.entities if item.path == projected.path.value
                        )
                        if len(matches) == 1:
                            entity = matches[0]
                if entity is not None:
                    frame_id = entity.root_frame_id
                    twist = entity_states.get(entity.entity_id)
                else:
                    link = link_descriptors.get(parent_id)
                    if link is not None:
                        frame_id = link.frame_id
                        twist = link_states.get(parent_id)
            pose = frame_states.get(frame_id)
            if pose is None:
                raise RuntimeInvariantError(
                    f"fluid attachment parent {parent_id!r} is absent from the committed planning scene"
                )
            if twist is None:
                linear = (0.0, 0.0, 0.0)
                angular = (0.0, 0.0, 0.0)
            else:
                linear = tuple(float(value) for value in twist.twist.linear_m_s)
                angular = tuple(float(value) for value in twist.twist.angular_rad_s)
            result[key] = (
                tuple(float(value) for value in pose.position_m),
                tuple(float(value) for value in pose.orientation_xyzw),
                linear,
                angular,
            )
        return result

    def _fluid_direct_attachment_states(
        self,
        parent_keys: tuple[tuple[str, str | None], ...],
    ) -> dict[
        tuple[str, str | None],
        tuple[
            tuple[float, float, float],
            tuple[float, float, float, float],
            tuple[float, float, float],
            tuple[float, float, float],
        ],
    ]:
        """Read free-rigid roots and selected articulation links directly."""

        api = _api()
        world = self._required_world()
        result: dict[
            tuple[str, str | None],
            tuple[
                tuple[float, float, float],
                tuple[float, float, float, float],
                tuple[float, float, float],
                tuple[float, float, float],
            ],
        ] = {}
        articulation_keys: list[tuple[str, str | None]] = []
        for key in parent_keys:
            parent_id, link_name = key
            live = self._live_rigids.get(parent_id)
            if live is None or link_name is not None:
                if parent_id in self._live:
                    articulation_keys.append(key)
                continue
            state = _invoke(
                "fluid.attachment.read_rigid_body",
                self._projection.backend.alias,
                lambda live=live: world.read_rigid_body(live.handle),
            )
            if not isinstance(state, api.RigidBodyState) or state.tick != world.tick:
                raise RuntimeInvariantError("fluid attachment rigid state is invalid or stale")
            result[key] = (
                tuple(float(value) for value in state.positions_m.rows()[0]),
                tuple(float(value) for value in state.orientations_xyzw.rows()[0]),
                tuple(float(value) for value in state.linear_velocities_m_s.rows()[0]),
                tuple(float(value) for value in state.angular_velocities_rad_s.rows()[0]),
            )
        if not articulation_keys:
            return result
        if "state.kinematics.selected@1" not in self._declared_capabilities:
            raise RuntimeInvariantError(
                "the selected backend does not declare state.kinematics.selected@1 for bound liquid outlets"
            )
        targets = tuple(
            api.KinematicTarget(
                f"fluid-attachment-{index}",
                self._live[parent_id].projected.path,
                link_name,
            )
            for index, (parent_id, link_name) in enumerate(articulation_keys)
        )
        states = _invoke(
            "fluid.attachment.read_selected_kinematics",
            self._projection.backend.alias,
            lambda: world.read_selected_kinematics(targets, 0),
        )
        if type(states) is not tuple or len(states) != len(targets):
            raise RuntimeInvariantError("selected fluid attachment state batch is invalid")
        for key, target, state in zip(articulation_keys, targets, states, strict=True):
            if (
                not isinstance(state, api.KinematicState)
                or state.target_id != target.target_id
                or state.entity_path != target.entity_path
                or state.link_name != target.link_name
                or state.tick != world.tick
            ):
                raise RuntimeInvariantError("selected fluid attachment state is invalid or stale")
            result[key] = (
                tuple(float(value) for value in state.pose.position),
                tuple(float(value) for value in state.pose.orientation_xyzw),
                tuple(float(value) for value in state.linear_velocity_m_s),
                tuple(float(value) for value in state.angular_velocity_rad_s),
            )
        return result

    def _validate_simulation_query_context(
        self,
        entity_id: str,
        context: RuntimeSnapshot,
        *,
        group: str,
    ) -> None:
        self._require_prepared(f"simulation.{group}")
        if type(entity_id) is not str or not entity_id.startswith(f"{group}."):
            raise _SimulationQueryFault("lookup", "simulation query entity identifier is invalid") from None
        if type(context) is not RuntimeSnapshot or context.generation != self._generation:
            raise _SimulationQueryFault("stale_generation", "simulation query generation is stale") from None
        expected_time = self._local_tick * self._projection.physics_dt_seconds
        if context.tick != self._local_tick or not math.isclose(
            context.sim_time_seconds, expected_time, rel_tol=1e-12, abs_tol=1e-12
        ):
            raise _SimulationQueryFault("integrity", "simulation query Runtime tick is inconsistent") from None

    def _simulation_query_native_tick(self, operation: str) -> object:
        try:
            tick = self._native_tick(operation)
            expected_step = self._native_origin_step + self._local_tick
            expected_time = self._native_origin_time + self._local_tick * self._projection.physics_dt_seconds
            if tick.step_index != expected_step or not math.isclose(
                tick.sim_time_seconds,
                expected_time,
                rel_tol=1e-12,
                abs_tol=1e-12,
            ):
                raise _SimulationQueryFault("integrity", "native query tick is outside the FastSim envelope")
            return tick
        except _SimulationQueryFault:
            raise
        except BaseException as error:
            _scrub_exception(error)
            raise _SimulationQueryFault("unavailable", "native query tick is unavailable") from None

    def _apply_scene_command(
        self,
        command: SceneCommand,
        context: RuntimeSnapshot,
    ) -> SceneCommandResult:
        """Apply one validated scene mutation on simulation authority."""

        self._require_prepared("scene.command")
        if type(command) is not SceneCommand or type(context) is not RuntimeSnapshot:
            raise _runtime_error("scene.command", self._projection.backend.alias, "command envelope is invalid")
        if context.generation != self._generation:
            raise _runtime_error("scene.command", self._projection.backend.alias, "Runtime generation is stale")
        expected_time = self._local_tick * self._projection.physics_dt_seconds
        if context.tick != self._local_tick or not math.isclose(
            context.sim_time_seconds,
            expected_time,
            rel_tol=1e-12,
            abs_tol=1e-12,
        ):
            raise _runtime_error("scene.command", self._projection.backend.alias, "Runtime tick is inconsistent")

        expected_generation = command.expected_generation
        if type(expected_generation) is not int:
            raise _runtime_error(
                "scene.command",
                self._projection.backend.alias,
                "scene command generation was not pinned before authority execution",
            )
        if expected_generation != self._generation:
            return SceneCommandResult(
                command_id=command.command_id,
                entity_id=command.entity_id,
                kind=command.kind,
                status=SceneCommandStatus.REJECTED,
                run_id=context.run_id,
                generation=context.generation,
                scene_sequence=0,
                sim_tick=context.tick,
                sim_time_s=context.sim_time_seconds,
                drag_id=command.drag_id,
                attachment_id=command.attachment_id,
                error_code="stale_generation",
                message="command generation does not match the live FastSim Run",
            )

        settlement_key = (expected_generation, command.command_id)
        previous = self._scene_command_settlements.get(settlement_key)
        if previous is not None:
            if command != previous.command:
                return SceneCommandResult(
                    command_id=command.command_id,
                    entity_id=command.entity_id,
                    kind=command.kind,
                    status=SceneCommandStatus.REJECTED,
                    run_id=context.run_id,
                    generation=context.generation,
                    scene_sequence=previous.result.scene_sequence,
                    sim_tick=context.tick,
                    sim_time_s=context.sim_time_seconds,
                    drag_id=command.drag_id,
                    attachment_id=command.attachment_id,
                    error_code="command_id_conflict",
                    message="command_id is already bound to a different scene command",
                )
            return replace(
                previous.result,
                status=SceneCommandStatus.DUPLICATE,
                error_code=None,
                message="original scene command settlement already recorded",
            )

        capability = (
            SCENE_POSE_COMMAND_CAPABILITY
            if command.kind is SceneCommandKind.SET_POSE
            else SCENE_ATTACHMENT_COMMAND_CAPABILITY
            if command.kind in {SceneCommandKind.ATTACH, SceneCommandKind.DETACH}
            else SCENE_DRAG_COMMAND_CAPABILITY
        )
        if capability not in self._declared_capabilities:
            return SceneCommandResult(
                command_id=command.command_id,
                entity_id=command.entity_id,
                kind=command.kind,
                status=SceneCommandStatus.REJECTED,
                run_id=context.run_id,
                generation=context.generation,
                scene_sequence=0,
                sim_tick=context.tick,
                sim_time_s=context.sim_time_seconds,
                drag_id=command.drag_id,
                attachment_id=command.attachment_id,
                error_code="unsupported_capability",
                message=f"backend does not declare {capability}",
            )
        if command.kind in {
            SceneCommandKind.DRAG_BEGIN,
            SceneCommandKind.DRAG_UPDATE,
            SceneCommandKind.DRAG_END,
            SceneCommandKind.DRAG_CANCEL,
        } and not self._scene_drag_kinematic_rigid_supported:
            return SceneCommandResult(
                command_id=command.command_id,
                entity_id=command.entity_id,
                kind=command.kind,
                status=SceneCommandStatus.REJECTED,
                run_id=context.run_id,
                generation=context.generation,
                scene_sequence=0,
                sim_tick=context.tick,
                sim_time_s=context.sim_time_seconds,
                drag_id=command.drag_id,
                attachment_id=command.attachment_id,
                error_code="unsupported_capability",
                message="backend does not declare kinematic rigid-body drag support",
            )

        api = _api()
        world = cast(Any, self._required_world())
        protocol = getattr(api, "SceneControlWorld", None)
        if not isinstance(protocol, type) or not isinstance(world, protocol):
            raise _runtime_error(
                "scene.command",
                self._projection.backend.alias,
                f"backend declares {capability} without implementing SceneControlWorld",
            )
        entity_path = self._scene_command_entity_path(command.entity_id, api)
        parent_entity_path = (
            None
            if command.parent_entity_id is None
            else self._scene_command_entity_path(command.parent_entity_id, api)
        )
        native_generation = world.generation
        if type(native_generation) is not int or native_generation <= 0:
            raise _runtime_error(
                "scene.command",
                self._projection.backend.alias,
                "backend returned an invalid native World generation",
            )
        native_command_id = _native_scene_identifier("command", expected_generation, command.command_id)
        native_drag_id = (
            None if command.drag_id is None else _native_scene_identifier("drag", expected_generation, command.drag_id)
        )
        target_pose = None
        if command.target_pose is not None:
            target_pose = api.Pose(command.target_pose.xyz_m, command.target_pose.quat_xyzw)
        parent_T_child = None
        if command.parent_T_child is not None:
            parent_T_child = api.Pose(
                command.parent_T_child.xyz_m,
                command.parent_T_child.quat_xyzw,
            )
        native_kind = api.SceneCommandKind(command.kind.value)
        native = api.SceneCommand(
            command_id=native_command_id,
            client_id="fastsim.scene-command",
            lease_id="fastsim.scene-command",
            expected_generation=native_generation,
            kind=native_kind,
            entity_path=entity_path,
            environment_index=0,
            target_pose=target_pose,
            drag_id=native_drag_id,
            drag_mode=(api.SceneDragMode.KINEMATIC if native_kind is api.SceneCommandKind.DRAG_BEGIN else None),
            grab_point_world_m=command.grab_point_world_m,
            attachment_id=command.attachment_id,
            parent_entity_path=parent_entity_path,
            parent_link_name=command.parent_link_name,
            child_link_name=command.child_link_name,
            parent_T_child=parent_T_child,
        )
        before = self._simulation_query_native_tick("scene.command")
        native_result = world.apply_scene_command(native)
        after = self._simulation_query_native_tick("scene.command")
        if (
            type(native_result) is not api.SceneCommandResult
            or after != before
            or native_result.tick != after
            or native_result.command_id != native_command_id
            or native_result.generation != native_generation
            or native_result.attachment_id != command.attachment_id
        ):
            raise _runtime_error(
                "scene.command",
                self._projection.backend.alias,
                "backend returned an invalid scene command settlement",
            )
        try:
            status = SceneCommandStatus(native_result.status.value)
        except (AttributeError, ValueError):
            raise _runtime_error(
                "scene.command",
                self._projection.backend.alias,
                "backend returned an unknown scene command status",
            ) from None
        if status is SceneCommandStatus.DUPLICATE:
            return SceneCommandResult(
                command_id=command.command_id,
                entity_id=command.entity_id,
                kind=command.kind,
                status=SceneCommandStatus.REJECTED,
                run_id=context.run_id,
                generation=context.generation,
                scene_sequence=native_result.scene_sequence,
                sim_tick=context.tick,
                sim_time_s=context.sim_time_seconds,
                drag_id=command.drag_id,
                attachment_id=command.attachment_id,
                error_code="idempotency_history_unavailable",
                message="native duplicate settlement has no matching FastSim history",
            )
        result = SceneCommandResult(
            command_id=command.command_id,
            entity_id=command.entity_id,
            kind=command.kind,
            status=status,
            run_id=context.run_id,
            generation=context.generation,
            scene_sequence=native_result.scene_sequence,
            sim_tick=context.tick,
            sim_time_s=context.sim_time_seconds,
            drag_id=command.drag_id,
            attachment_id=command.attachment_id,
            error_code=native_result.error_code,
            message=native_result.message,
        )
        self._scene_command_settlements[settlement_key] = _SceneCommandSettlement(command, result)
        if len(self._scene_command_settlements) > _SCENE_COMMAND_SETTLEMENT_LIMIT:
            del self._scene_command_settlements[next(iter(self._scene_command_settlements))]
        if status is SceneCommandStatus.APPLIED:
            self._invalidate_caches()
            self._record("scene.command.applied")
        return result

    def _publish_visualization(
        self,
        primitives: tuple[VisualizationPrimitive, ...],
        mesh_resources: tuple[VisualizationMeshResource, ...],
        event_id: str | None,
        expected_generation: int,
        context: RuntimeSnapshot,
    ) -> VisualizationPublishResult:
        """Publish one portable overlay batch on simulation authority."""

        self._require_prepared("visualization.publish")
        self._validate_visualization_context(expected_generation, context, "visualization.publish")
        api = _api()
        world = cast(Any, self._required_world())
        if not isinstance(world, api.World):
            raise _runtime_error(
                "visualization.publish",
                self._projection.backend.alias,
                "provider World does not implement the public debug sink",
            )
        resolved = self._resolve_visualization_frames(primitives, api)
        batch = api.DebugBatch(
            resolved,
            step_index=context.tick,
            sim_time_s=context.sim_time_seconds,
            world_generation=context.generation,
            event_id=event_id,
            mesh_resources=mesh_resources,
        )
        report = _invoke(
            "visualization.publish",
            self._projection.backend.alias,
            lambda: world.publish_debug(batch),
        )
        if not isinstance(report, api.DebugPublishReport):
            raise _runtime_error(
                "visualization.publish",
                self._projection.backend.alias,
                "provider returned an invalid DebugPublishReport",
            )
        return VisualizationPublishResult(
            run_id=context.run_id,
            generation=context.generation,
            sim_tick=context.tick,
            sim_time_s=context.sim_time_seconds,
            accepted_count=report.accepted_count,
            dropped_count=report.dropped_count,
            active_count=report.active_count,
            filtered_count=report.filtered_count,
            elapsed_ms=report.elapsed_ms,
            budget_exceeded=report.budget_exceeded,
            sink_failures=report.sink_failures,
        )

    def _clear_visualization(
        self,
        layer: str | None,
        group: str | None,
        primitive_id: str | None,
        expected_generation: int,
        context: RuntimeSnapshot,
    ) -> VisualizationClearResult:
        """Clear selected portable overlays on simulation authority."""

        self._require_prepared("visualization.clear")
        self._validate_visualization_context(expected_generation, context, "visualization.clear")
        api = _api()
        world = cast(Any, self._required_world())
        if not isinstance(world, api.World):
            raise _runtime_error(
                "visualization.clear",
                self._projection.backend.alias,
                "provider World does not implement the public debug sink",
            )
        cleared = _invoke(
            "visualization.clear",
            self._projection.backend.alias,
            lambda: world.clear_debug(layer=layer, group=group, primitive_id=primitive_id),
        )
        if type(cleared) is not int or cleared < 0:
            raise _runtime_error(
                "visualization.clear",
                self._projection.backend.alias,
                "provider returned an invalid clear count",
            )
        return VisualizationClearResult(
            run_id=context.run_id,
            generation=context.generation,
            sim_tick=context.tick,
            sim_time_s=context.sim_time_seconds,
            cleared_count=cleared,
        )

    def _validate_visualization_context(
        self,
        expected_generation: int,
        context: RuntimeSnapshot,
        operation: str,
    ) -> None:
        if type(context) is not RuntimeSnapshot or type(expected_generation) is not int:
            raise _runtime_error(operation, self._projection.backend.alias, "visualization envelope is invalid")
        expected_time = self._local_tick * self._projection.physics_dt_seconds
        if (
            context.generation != self._generation
            or expected_generation != self._generation
            or context.tick != self._local_tick
            or not math.isclose(context.sim_time_seconds, expected_time, rel_tol=1e-12, abs_tol=1e-12)
        ):
            raise _runtime_error(operation, self._projection.backend.alias, "visualization Runtime context is stale")

    def _resolve_visualization_frames(
        self,
        primitives: tuple[VisualizationPrimitive, ...],
        api: Any,
    ) -> tuple[VisualizationPrimitive, ...]:
        frame_ids = tuple(str(item.metadata.get("fastsim.frame_id", "world")) for item in primitives)
        if all(frame_id == "world" for frame_id in frame_ids):
            return primitives
        capture = self._planning_capture()
        world_frame_id = capture.state.world_frame_id
        states = {item.frame_id: item.world_pose for item in capture.state.frames}
        result: list[VisualizationPrimitive] = []
        for primitive, frame_id in zip(primitives, frame_ids, strict=True):
            if frame_id in {"world", world_frame_id}:
                result.append(primitive)
                continue
            pose = states.get(frame_id)
            if pose is None:
                raise _runtime_error(
                    "visualization.publish",
                    self._projection.backend.alias,
                    f"visualization source frame {frame_id!r} is absent from the committed frame graph",
                )
            result.append(_transform_visualization_primitive(primitive, pose, api, world_frame_id))
        return tuple(result)

    def _scene_command_entity_path(self, entity_id: str, api: Any) -> object:
        paths = self._scene_command_paths
        if paths is None:
            paths = {projected.entity_id: projected.path for projected in self._projection.entities}
            self._scene_command_paths = paths
        projected_path = paths.get(entity_id)
        if projected_path is not None:
            return projected_path
        if entity_id == "environment":
            path = "/environment"
        else:
            group, name = entity_id.split(".", maxsplit=1)
            path = f"/{group}/{name}"
        try:
            return api.EntityPath(path)
        except BaseException as error:
            _scrub_exception(error)
            raise _runtime_error(
                "scene.command",
                self._projection.backend.alias,
                "entity identifier cannot map to a native path",
            ) from None

    def apply_control(self, frame: AppliedControlFrame) -> None:
        self._require_control_ready("apply_control")
        if not isinstance(frame, AppliedControlFrame):
            raise _control_error(self._projection.backend.alias, "frame must be AppliedControlFrame")
        if frame.generation != self._generation:
            raise _control_error(self._projection.backend.alias, "frame generation is stale")
        if frame.apply_tick != self._local_tick + 1:
            raise _control_error(self._projection.backend.alias, "frame apply_tick is not the next physics tick")
        expected_time = frame.apply_tick * self._projection.physics_dt_seconds
        if not math.isclose(frame.apply_sim_time_s, expected_time, rel_tol=1e-12, abs_tol=1e-12):
            raise _control_error(self._projection.backend.alias, "frame apply time differs from Plan clock")
        api = _api()
        prepared: list[tuple[AppliedTrackCommand, _LiveArticulation, object]] = []
        claimed_degrees: set[tuple[str, int]] = set()
        # Validate and materialize the complete frame before the first World
        # call.  A later invalid command must never leave an earlier command
        # queued in a provider.
        for command in frame.commands:
            live, joint_indices = self._validate_command(command)
            command_degrees = {(command.resource.entity_id.value, index) for index in joint_indices}
            if claimed_degrees.intersection(command_degrees):
                raise _control_error(
                    self._projection.backend.alias,
                    "atomic frame commands overlap physical articulation degrees of freedom",
                )
            claimed_degrees.update(command_degrees)
            prepared.append(
                (
                    command,
                    live,
                    api.ArticulationCommand(
                        handle=live.handle,
                        mode=api.CommandMode.POSITION,
                        targets=api.ArrayValue(
                            shape=(1, len(command.values)),
                            values=command.values,
                            dtype="float64",
                        ),
                        environment_indices=(0,),
                        degree_of_freedom_indices=joint_indices,
                        target_units=tuple(command.units),
                    ),
                )
            )

        submitted = 0
        world = self._required_world()
        for _, _, native in prepared:
            try:
                world.apply_articulation_command(native)
            except api.CommandError as error:
                self._native_commands += submitted
                if submitted:
                    # The World protocol has no rollback operation.  Some
                    # providers queue commands until step while others update
                    # controller buffers immediately, so continuing could
                    # execute a partial frame.  Fail the adapter closed and do
                    # not claim the frame in persistent state or traces.
                    self._state = "failed"
                    self._record("control.partial_native_submission")
                    raise _control_error(
                        self._projection.backend.alias,
                        f"native articulation command failed after {submitted} of {len(prepared)} submissions; "
                        "rollback is unavailable and adapter is failed",
                    ) from error
                raise _control_error(self._projection.backend.alias, "native articulation command failed") from error
            submitted += 1

        self._native_commands += submitted
        for command, live, _ in prepared:
            self._remember_position_target(
                command.resource,
                group_axes=tuple(live.projected.group(command.resource.group.value)),
                axes=tuple(command.axes),
                values=tuple(command.values),
                units=tuple(command.units),
            )
            self._append_applied_control_trace(
                {
                    "generation": frame.generation,
                    "apply_tick": frame.apply_tick,
                    "apply_sim_time_s": frame.apply_sim_time_s,
                    "chunk_id": frame.chunk_id,
                    "session_id": frame.session_id,
                    "resource": str(command.resource),
                    "controller": command.controller.value,
                    "command_space": command.command_space.value,
                    "axes": tuple(command.axes),
                    "values": tuple(command.values),
                    "units": tuple(command.units),
                }
            )
        self._record("control.applied")

    def apply_terminal(self, resources: ResourceSet, policy: TerminalPolicy) -> None:
        self._require_control_ready("apply_terminal")
        if not isinstance(resources, ResourceSet) or not isinstance(policy, TerminalPolicy):
            raise _control_error(self._projection.backend.alias, "terminal request is invalid")
        if policy is TerminalPolicy.HOLD:
            for resource in resources:
                self._resource_binding(resource)
            self._record("terminal.hold")
            return
        if policy is TerminalPolicy.CONTROLLER_DEFAULT:
            raise _control_error(self._projection.backend.alias, "controller_default is unsupported")
        if len(resources) != 1:
            raise _control_error(
                self._projection.backend.alias,
                "atomic zero terminal requires exactly one resource in the first integrated slice",
            )
        commands: list[tuple[ActuatorResource, object]] = []
        api = _api()
        for resource in resources:
            live, axes = self._resource_binding(resource)
            indices = tuple(live.projected.joint_indices[axis] for axis in axes)
            commands.append(
                (
                    resource,
                    api.ArticulationCommand(
                        handle=live.handle,
                        mode=api.CommandMode.POSITION,
                        targets=api.ArrayValue(shape=(1, len(axes)), values=(0.0,) * len(axes)),
                        environment_indices=(0,),
                        degree_of_freedom_indices=indices,
                        target_units=tuple(live.projected.joint_units[axis] for axis in axes),
                    ),
                )
            )
        for resource, command in commands:
            try:
                self._required_world().apply_articulation_command(command)
            except api.CommandError as error:
                raise _control_error(self._projection.backend.alias, "native zero terminal failed") from error
            live, axes = self._resource_binding(resource)
            self._persistent_targets[resource] = _PersistentPositionTarget(
                axes=axes,
                values=tuple(0.0 for _ in axes),
                units=tuple(live.projected.joint_units[axis] for axis in axes),
            )
            self._position_convergence_samples.pop(resource, None)
            self._native_commands += 1
        self._record("terminal.zero")

    def controller_converged(self, controller: ControllerId, resource: ActuatorResource) -> bool:
        self._require_control_ready("controller_converged")
        live, group_axes = self._resource_binding(resource)
        if not isinstance(controller, ControllerId) or controller.value != _POSITION_CONTROLLER:
            raise _control_error(self._projection.backend.alias, "controller is unsupported")
        target = self._persistent_targets.get(resource)
        if target is None:
            return False
        if (
            not target.axes
            or any(axis not in group_axes for axis in target.axes)
            or len(target.axes) != len(target.values)
            or len(target.axes) != len(target.units)
        ):
            raise _control_error(self._projection.backend.alias, "persistent controller target is invalid")
        self._capture_state()
        state = self._state_cache[live.projected.entity_id]
        positions: list[float] = []
        velocity_tolerances: list[float] = []
        for axis, desired, unit in zip(target.axes, target.values, target.units, strict=True):
            index = live.projected.joint_indices[axis]
            if state.joint_position_units[index] != unit:
                raise _control_error(self._projection.backend.alias, "persistent controller target unit changed")
            try:
                position_tolerance = _POSITION_CONVERGENCE_TOLERANCE[unit]
                velocity_tolerance = _FINITE_DIFFERENCE_VELOCITY_TOLERANCE[unit]
            except KeyError:
                raise _control_error(
                    self._projection.backend.alias,
                    "controller convergence unit is unsupported",
                ) from None
            position = float(state.joint_positions[index])
            if abs(position - desired) > position_tolerance:
                self._position_convergence_samples.pop(resource, None)
                return False
            positions.append(position)
            velocity_tolerances.append(velocity_tolerance)

        current_positions = tuple(positions)
        previous = self._position_convergence_samples.get(resource)
        if previous is not None and previous.tick == self._local_tick:
            # Convergence queries are idempotent within one authority tick.
            # They must neither manufacture additional evidence nor erase an
            # already-complete streak.
            if previous.positions != current_positions:
                self._position_convergence_samples[resource] = _PositionConvergenceSample(
                    tick=self._local_tick,
                    positions=current_positions,
                    stable_ticks=0,
                )
                return False
            return previous.stable_ticks >= _CONVERGENCE_STABLE_TICKS
        if previous is None or previous.tick + 1 != self._local_tick:
            # The first in-tolerance sample is a baseline, not evidence of
            # zero velocity.  A skipped authority tick also breaks the streak.
            self._position_convergence_samples[resource] = _PositionConvergenceSample(
                tick=self._local_tick,
                positions=current_positions,
                stable_ticks=0,
            )
            return False

        inverse_dt = 1.0 / self._projection.physics_dt_seconds
        stable = all(
            abs(position - old_position) * inverse_dt <= velocity_tolerance
            for position, old_position, velocity_tolerance in zip(
                current_positions,
                previous.positions,
                velocity_tolerances,
                strict=True,
            )
        )
        stable_ticks = previous.stable_ticks + 1 if stable else 0
        self._position_convergence_samples[resource] = _PositionConvergenceSample(
            tick=self._local_tick,
            positions=current_positions,
            stable_ticks=stable_ticks,
        )
        return stable_ticks >= _CONVERGENCE_STABLE_TICKS

    def _remember_position_target(
        self,
        resource: ActuatorResource,
        *,
        group_axes: tuple[str, ...],
        axes: tuple[str, ...],
        values: tuple[float, ...],
        units: tuple[str, ...],
    ) -> None:
        previous = self._persistent_targets.get(resource)
        target_by_axis: dict[str, tuple[float, str]] = {}
        if previous is not None:
            target_by_axis.update(zip(previous.axes, zip(previous.values, previous.units, strict=True), strict=True))
        target_by_axis.update(zip(axes, zip(values, units, strict=True), strict=True))
        ordered_axes = tuple(axis for axis in group_axes if axis in target_by_axis)
        target = _PersistentPositionTarget(
            axes=ordered_axes,
            values=tuple(target_by_axis[axis][0] for axis in ordered_axes),
            units=tuple(target_by_axis[axis][1] for axis in ordered_axes),
        )
        self._persistent_targets[resource] = target
        if target != previous:
            self._position_convergence_samples.pop(resource, None)

    def close(self) -> None:
        if self._state == "closed":
            return
        if self._guard.owner_thread_id is not None:
            self._assert_authority("close")
        errors = self._cleanup()
        if errors:
            self._state = "failed"
            self._record("close.incomplete")
            failure = _runtime_error("cleanup", self._projection.backend.alias, "cleanup failed")
            for index, extra in enumerate(errors[1:], start=2):
                note = (
                    f"cleanup failure {index}: {bounded_type_name(extra, fallback='UnknownError')}: "
                    f"{bounded_exception_text(extra)}"
                )
                with suppress(BaseException):
                    failure.add_note(note)
            raise failure from errors[0]
        self._state = "closed"
        self._record("close.complete")

    def _select_entry_point(self) -> ProviderEntryPoint:
        try:
            entries = tuple(self._entry_points())
        except BaseException as error:
            raise _runtime_error(
                "discovery", self._projection.backend.alias, "entry-point enumeration failed"
            ) from error
        matches = tuple(entry for entry in entries if getattr(entry, "name", None) == self._projection.backend.alias)
        if not matches:
            raise _runtime_error(
                "discovery",
                self._projection.backend.alias,
                f"adapter is not installed; install {self._projection.backend.distribution!r}",
            )
        if len(matches) != 1:
            raise _runtime_error("discovery", self._projection.backend.alias, "adapter installation is ambiguous")
        entry_point = cast(ProviderEntryPoint, matches[0])
        group = _invoke(
            "discovery.group",
            self._projection.backend.alias,
            lambda: entry_point.group,
        )
        if type(group) is not str or group != PROVIDER_ENTRY_POINT_GROUP:
            raise _runtime_error(
                "discovery",
                self._projection.backend.alias,
                f"entry-point group must equal {PROVIDER_ENTRY_POINT_GROUP!r}",
            )
        value, distribution_metadata = _invoke(
            "discovery.metadata",
            self._projection.backend.alias,
            lambda: (entry_point.value, entry_point.dist),
        )
        if distribution_metadata is None:
            raise _runtime_error(
                "discovery",
                self._projection.backend.alias,
                "entry point has no installed distribution metadata",
            )
        distribution, version = _invoke(
            "discovery.metadata",
            self._projection.backend.alias,
            lambda: (distribution_metadata.name, distribution_metadata.version),
        )
        expected = self._projection.backend
        self._selected_entry_point = _portable_diagnostics_mapping(
            {
                "name": expected.alias,
                "group": group,
                "value": value,
                "distribution": distribution,
                "version": version,
            }
        )
        if (
            value != expected.entry_point_value
            or _normalized_distribution_name(distribution) != _normalized_distribution_name(expected.distribution)
            or version != expected.provider_version
        ):
            raise _runtime_error(
                "discovery",
                self._projection.backend.alias,
                "entry-point value/distribution/version differs from frozen alias metadata",
            )
        return entry_point

    def _verify_descriptor(self, descriptor: object) -> None:
        expected = self._projection.backend
        actual = (
            getattr(descriptor, "provider_id", None),
            getattr(descriptor, "version", None),
            getattr(descriptor, "contract_version", None),
        )
        if actual != (expected.provider_id, expected.provider_version, expected.contract_version):
            raise _runtime_error("provider", expected.alias, "Provider descriptor differs from pinned alias metadata")
        required = BACKEND_COMPILER_CAPABILITIES.get(expected.alias, frozenset())
        advertised = frozenset(item.capability.value for item in descriptor.capabilities)
        if not required <= advertised:
            raise _runtime_error(
                "provider", expected.alias, "Provider descriptor lacks pinned compilation capabilities"
            )

    def _verify_build_report(self, report: object, descriptor: object) -> None:
        api = _api()
        if not isinstance(report, api.BuildReport):
            raise _runtime_error("build", self._projection.backend.alias, "World has no valid build report")
        fingerprint = report.fingerprint
        expected = (
            descriptor.provider_id,
            descriptor.version,
            descriptor.contract_version,
            self._projection.world_spec.digest,
            descriptor.capabilities.digest,
        )
        actual = (
            fingerprint.provider_id,
            fingerprint.provider_version,
            fingerprint.contract_version,
            fingerprint.world_digest,
            fingerprint.capability_digest,
        )
        if actual != expected:
            raise _runtime_error("build", self._projection.backend.alias, "build fingerprint differs from projection")
        if (
            report.world_id != self._projection.world_spec.world_id
            or report.environment_count != 1
            or report.entity_count != len(self._projection.world_spec.entities)
        ):
            raise _runtime_error("build", self._projection.backend.alias, "build report counts or identity differ")

    def _revalidate_assets(self) -> None:
        """Close the projection-to-build mutation window before native loading."""

        articulation_paths = frozenset(articulation.path for articulation in self._projection.articulations)
        for entity in self._projection.entities:
            if entity.path in articulation_paths:
                continue
            if entity.entity_kind == "object" and entity.simulation_resource_name is None:
                specs = tuple(candidate for candidate in self._projection.world_spec.entities
                              if candidate.path == entity.path)
                if (len(specs) != 1 or specs[0].kind.value != "rigid_body" or entity.resources
                        or specs[0].asset_uri is not None or specs[0].embedded_binding is None):
                    raise _runtime_error(
                        "asset_revalidation", self._projection.backend.alias,
                        "embedded rigid body must remain asset-free and bound to its composite container",
                    )
                # The actual USD bytes belong to the independently revalidated
                # composite container. No second asset may be loaded here.
                continue
            selected = tuple(
                resource for resource in entity.resources if resource.name == entity.simulation_resource_name
            )
            if len(selected) != 1:
                raise _runtime_error(
                    "asset_revalidation",
                    self._projection.backend.alias,
                    "projected physical simulation asset is missing or ambiguous",
                )
            resource = selected[0]
            try:
                validate_local_articulation_asset(
                    self._projection.backend,
                    media_type=resource.media_type,
                    local_path=resource.local_path,
                    sha256=resource.sha256,
                    requested_uri=resource.requested_uri,
                    resolved_uri=resource.resolved_uri,
                    cache_hit=resource.cache_hit,
                )
            except LocalArticulationAssetError as error:
                messages = {
                    "media_type": "projected asset media type changed",
                    "path": "projected asset path is invalid",
                    "canonical": f"projected asset is not a canonical regular {error.detail}",
                    "hash": "projected asset could not be hashed",
                    "digest": "projected asset digest changed before build",
                    "provenance": "projected asset provenance changed before build",
                }
                raise _runtime_error(
                    "asset_revalidation",
                    self._projection.backend.alias,
                    messages[error.code],
                ) from error
            entity_specs = tuple(
                candidate for candidate in self._projection.world_spec.entities if candidate.path == entity.path
            )
            if len(entity_specs) != 1 or entity_specs[0].asset_uri != resource.resolved_uri:
                raise _runtime_error(
                    "asset_revalidation",
                    self._projection.backend.alias,
                    "projected asset URI differs from the WorldSpec",
                )

        for articulation in self._projection.articulations:
            if articulation.embedded:
                entity_specs = tuple(
                    entity for entity in self._projection.world_spec.entities if entity.path == articulation.path
                )
                if (
                    len(entity_specs) != 1
                    or entity_specs[0].asset_uri is not None
                    or getattr(entity_specs[0], "embedded_binding", None) is None
                    or any(
                        value is not None
                        for value in (
                            articulation.asset_path,
                            articulation.asset_sha256,
                            articulation.asset_media_type,
                            articulation.asset_requested_uri,
                            articulation.asset_resolved_uri,
                            articulation.asset_cache_hit,
                        )
                    )
                ):
                    raise _runtime_error(
                        "asset_revalidation",
                        self._projection.backend.alias,
                        "embedded articulation must remain asset-free and bound to its composite container",
                    )
                continue
            assert articulation.asset_path is not None
            assert articulation.asset_sha256 is not None
            assert articulation.asset_media_type is not None
            assert articulation.asset_requested_uri is not None
            assert articulation.asset_resolved_uri is not None
            assert articulation.asset_cache_hit is not None
            try:
                validate_local_articulation_asset(
                    self._projection.backend,
                    media_type=articulation.asset_media_type,
                    local_path=articulation.asset_path,
                    sha256=articulation.asset_sha256,
                    requested_uri=articulation.asset_requested_uri,
                    resolved_uri=articulation.asset_resolved_uri,
                    cache_hit=articulation.asset_cache_hit,
                )
            except LocalArticulationAssetError as error:
                messages = {
                    "media_type": "projected asset media type changed",
                    "path": "projected asset path is invalid",
                    "canonical": f"projected asset is not a canonical regular {error.detail}",
                    "hash": "projected asset could not be hashed",
                    "digest": "projected asset digest changed before build",
                    "provenance": "projected asset provenance changed before build",
                }
                raise _runtime_error(
                    "asset_revalidation",
                    self._projection.backend.alias,
                    messages[error.code],
                ) from error
            entity_specs = tuple(
                entity for entity in self._projection.world_spec.entities if entity.path == articulation.path
            )
            if len(entity_specs) != 1 or entity_specs[0].asset_uri != articulation.asset_resolved_uri:
                raise _runtime_error(
                    "asset_revalidation",
                    self._projection.backend.alias,
                    "projected asset URI differs from the WorldSpec",
                )
        self._record("assets.revalidated")

    def _resolve_all(self) -> None:
        api = _api()
        resolved: dict[str, _LiveArticulation] = {}
        for projected in self._projection.articulations:
            handle = self._resolve_one(projected.path, api.EntityKind.ARTICULATION)
            resolved[projected.entity_id] = _LiveArticulation(projected, handle)
            self._record(f"entity.resolved:{projected.entity_id}")
        resolved_rigids: dict[str, _LiveRigid] = {}
        for projected in self._projection.entities:
            if projected.entity_kind != "object":
                continue
            handle = self._resolve_one(projected.path, api.EntityKind.RIGID_BODY)
            resolved_rigids[projected.entity_id] = _LiveRigid(projected, handle)
            self._record(f"entity.resolved:{projected.entity_id}")
        resolved_fluids: dict[str, _LiveParticleFluid] = {}
        for projected in self._projection.fluids:
            handle = self._resolve_one(projected.path, api.EntityKind.PARTICLE_FLUID)
            resolved_fluids[projected.entity_id] = _LiveParticleFluid(projected, handle)
            self._record(f"entity.resolved:{projected.entity_id}")
        resolved_deformables: dict[str, _LiveDeformable] = {}
        for projected in self._projection.deformables:
            kind = next(entity.kind for entity in self._projection.world_spec.entities if entity.path == projected.path)
            handle = self._resolve_one(projected.path, kind)
            resolved_deformables[projected.entity_id] = _LiveDeformable(projected, handle)
            self._record(f"entity.resolved:{projected.entity_id}")
        resolved_cameras: dict[str, _LiveCamera] = {}
        for projected in self._projection.cameras:
            handle = self._resolve_one(projected.path, api.EntityKind.CAMERA_SENSOR)
            resolved_cameras[projected.entity_id] = _LiveCamera(projected, handle)
            self._record(f"entity.resolved:{projected.entity_id}")
        self._live = resolved
        self._live_rigids = resolved_rigids
        self._live_fluids = resolved_fluids
        self._live_deformables = resolved_deformables
        self._live_cameras = resolved_cameras

    def _resolve_one(self, path: object, expected_kind: object) -> object:
        api = _api()
        world = self._required_world()
        handle = _invoke("resolve", self._projection.backend.alias, lambda: world.resolve(path))
        if not isinstance(handle, api.EntityHandle):
            raise _runtime_error("resolve", self._projection.backend.alias, "World returned an invalid handle")
        identity = _invoke(
            "resolve.identity",
            self._projection.backend.alias,
            lambda handle=handle, world=world, session=self._session: (
                handle.provider_id,
                handle.world_id,
                handle.generation,
                handle.path,
                handle.entity_kind,
                handle.session_id,
                world.world_id,
                world.generation,
                session.session_id,
            ),
        )
        handle_identity = identity[:6]
        world_id, world_generation, session_id = identity[6:]
        expected = (
            self._provider_id,
            world_id,
            world_generation,
            path,
            expected_kind,
            session_id,
        )
        if handle_identity != expected:
            raise _runtime_error("resolve", self._projection.backend.alias, "resolved handle has foreign identity")
        return handle

    def _capture_state(self) -> None:
        key = (self._generation, self._local_tick)
        if self._state_cache_key == key:
            return
        api = _api()
        world = self._required_world()
        native_tick = self._native_tick("state")
        expected_step = self._native_origin_step + self._local_tick
        expected_time = self._native_origin_time + self._local_tick * self._projection.physics_dt_seconds
        if native_tick.step_index != expected_step or not math.isclose(
            native_tick.sim_time_seconds, expected_time, rel_tol=1e-12, abs_tol=1e-12
        ):
            raise _runtime_error(
                "state", self._projection.backend.alias, "native state tick is outside FastSim envelope"
            )
        reports: list[object] = []
        for live in self._live.values():
            state = _invoke(
                "state",
                self._projection.backend.alias,
                lambda live=live: world.read_articulation(live.handle),
            )
            self._native_state_reads += 1
            reports.append(state)
        self._cache_articulation_state_reports(tuple(reports), native_tick, api=api)

    def _cache_articulation_state_reports(
        self,
        reports: tuple[object, ...],
        native_tick: object,
        *,
        api: Any,
    ) -> None:
        lives = tuple(self._live.items())
        if len(reports) != len(lives):
            raise _runtime_error("state", self._projection.backend.alias, "articulation state batch size is invalid")
        captured: dict[str, _CapturedArticulationState] = {}
        for (entity_id, live), state in zip(lives, reports, strict=True):
            if (
                not isinstance(state, api.ArticulationState)
                or state.tick != native_tick
                or state.entity_id != live.projected.path.value
                or state.generation != live.handle.generation
                or state.joint_names != live.projected.joint_names
            ):
                raise _runtime_error("state", self._projection.backend.alias, "articulation state envelope is invalid")
            expected_position_units = live.projected.joint_position_units
            expected_velocity_units = tuple(_velocity_unit(unit) for unit in expected_position_units)
            if (
                state.joint_position_units != expected_position_units
                or state.joint_velocity_units != expected_velocity_units
            ):
                raise _runtime_error("state", self._projection.backend.alias, "articulation state units are invalid")
            expected_shape = (1, len(live.projected.joint_names))
            if state.joint_positions.shape != expected_shape or state.joint_velocities.shape != expected_shape:
                raise _runtime_error("state", self._projection.backend.alias, "articulation state shape is invalid")
            try:
                positions = np.asarray(state.joint_positions.rows()[0], dtype=np.float64).copy()
                velocities = np.asarray(state.joint_velocities.rows()[0], dtype=np.float64).copy()
            except (OverflowError, TypeError, ValueError) as error:
                raise _runtime_error(
                    "state", self._projection.backend.alias, "articulation state cannot be converted to float64"
                ) from error
            if not bool(np.isfinite(positions).all()) or not bool(np.isfinite(velocities).all()):
                raise _runtime_error("state", self._projection.backend.alias, "articulation state is non-finite")
            positions.flags.writeable = False
            velocities.flags.writeable = False
            captured[entity_id] = _CapturedArticulationState(
                positions,
                velocities,
                state.joint_position_units,
                state.joint_velocity_units,
            )
        self._state_cache = captured
        self._state_cache_key = (self._generation, self._local_tick)

    def _validate_command(self, command: object) -> tuple[_LiveArticulation, tuple[int, ...]]:
        resource = getattr(command, "resource", None)
        live, group_axes = self._resource_binding(resource)
        if getattr(getattr(command, "controller", None), "value", None) != _POSITION_CONTROLLER:
            raise _control_error(self._projection.backend.alias, "controller is unsupported")
        if getattr(getattr(command, "command_space", None), "value", None) not in _PHYSICAL_POSITION_SPACES:
            raise _control_error(self._projection.backend.alias, "command space is unsupported")
        axes = getattr(command, "axes", ())
        values = getattr(command, "values", ())
        units = getattr(command, "units", ())
        if (
            getattr(command, "dtype", None) != "float64"
            or getattr(command, "frame", object()) is not None
            or not axes
            or len(set(axes)) != len(axes)
            or any(axis not in group_axes for axis in axes)
            or len(values) != len(axes)
            or tuple(units) != tuple(live.projected.joint_units[axis] for axis in axes)
            or not _all_finite_numbers(values)
        ):
            raise _control_error(self._projection.backend.alias, "command axes/values/units/frame are invalid")
        return live, tuple(live.projected.joint_indices[axis] for axis in axes)

    def _resource_binding(self, resource: object) -> tuple[_LiveArticulation, tuple[str, ...]]:
        if not isinstance(resource, ActuatorResource):
            raise _control_error(self._projection.backend.alias, "resource is invalid")
        live = self._live.get(resource.entity_id.value)
        if live is None:
            raise _control_error(self._projection.backend.alias, "resource entity is unknown")
        try:
            axes = live.projected.group(resource.group.value)
        except KeyError:
            raise _control_error(self._projection.backend.alias, "resource group is unknown") from None
        return live, axes

    def _native_tick(self, stage: str) -> object:
        api = _api()
        tick = _invoke(stage, self._projection.backend.alias, lambda: self._required_world().tick)
        if not isinstance(tick, api.Tick):
            raise _runtime_error(stage, self._projection.backend.alias, "World tick is invalid")
        return tick

    def _validate_structural_render(self, source, appearance, context) -> None:
        """Require native state identity and per-mesh geometry proof before mutation."""
        if not isinstance(appearance, dict):
            raise RuntimeError("structural render requires native appearance")
        current = self._capture_recorded_render_state(context)
        for old, new in zip((source.articulations, source.rigids, source.particle_fluids, source.deformables), current, strict=True):
            old_by_id = {item.entity_id: item for item in old}
            new_by_id = {item.entity_id: item for item in new}
            if old_by_id.keys() != new_by_id.keys():
                raise RuntimeError("structural render entity identities/types differ")
            for entity_id, state in old_by_id.items():
                target = new_by_id[entity_id]
                for field in ("joint_names", "joint_position_units", "joint_velocity_units", "particle_count", "node_count"):
                    if getattr(state, field, None) != getattr(target, field, None):
                        raise RuntimeError("structural render topology/DOF differs: " + entity_id)
        native = self._capture_appearance(allow_limitations=True)
        if not isinstance(native, dict) or "bindings" not in native:
            raise RuntimeError("target has no native appearance geometry evidence")
        def bindings(snapshot):
            result = {}
            for item in snapshot["bindings"]:
                key = (item["entity_path"], item["mesh_key"])
                if key in result:
                    raise RuntimeError("structural render binding is ambiguous")
                result[key] = item
            return result
        original, target = bindings(appearance), bindings(native)
        if original.keys() != target.keys():
            raise RuntimeError("structural render stable mesh bindings differ")
        for key, old in original.items():
            if key[1] == "particles":
                continue  # exact particle counts + immutable component provenance checked separately
            digest = old.get("uv_topology_sha256")
            if not digest or digest != target[key].get("uv_topology_sha256"):
                raise RuntimeError("structural render requires matching native geometry SHA256: " + str(key))
        if source.deformables:
            old = {item.entity_id: item for item in source.deformable_topologies}
            new = {item.entity_id: item for item in self._capture_deformable_topologies()}
            if old != new:
                raise RuntimeError("structural render native deformable topology differs")

    def _capture_appearance(self, *, establish: bool = False, allow_limitations: bool = False) -> object:
        """Read effective native appearance; never infer it from authoring input."""
        self._require_prepared("appearance.capture")
        world = self._required_world()
        capture = getattr(world, "capture_appearance", None)
        if not callable(capture):
            return None
        from unirobosim import UnsupportedCapabilityError
        try:
            snapshot = capture()
        except UnsupportedCapabilityError as error:
            return {"unsupported_reason": str(error)}
        payload = snapshot.to_dict()
        if payload.get("limitations") and not allow_limitations:
            return {"unsupported_reason": "; ".join(payload["limitations"])}
        type(snapshot).from_dict(payload)
        if establish:
            self._recorded_appearance = (self._generation, payload)
        return payload

    def _check_recorded_appearance(self) -> None:
        baseline = getattr(self, "_recorded_appearance", None)
        if baseline is not None and baseline[0] == self._generation:
            if self._capture_appearance() != baseline[1]:
                raise RuntimeError("appearance changed during recording; dynamic appearance is not supported")

    def _apply_appearance(self, payload: object) -> tuple[str, ...]:
        self._require_prepared("appearance.apply")
        from unirobosim import AppearanceSnapshot
        world = self._required_world()
        apply = getattr(world, "apply_appearance", None)
        if not callable(apply):
            raise RuntimeError("target backend cannot restore recorded appearance")
        before = world.tick
        snapshot = AppearanceSnapshot.from_dict(payload)
        result = apply(snapshot)
        if (result.material_count != len(snapshot.materials)
                or result.binding_count != len(snapshot.bindings)
                or result.light_count != len(snapshot.lights) or result.limitations):
            raise RuntimeError("appearance restoration is incomplete")
        if world.tick != before:
            raise RuntimeError("appearance restoration advanced physics")
        notes = getattr(result, "conversion_notes", ())
        if type(notes) is not tuple or any(type(note) is not str for note in notes):
            raise RuntimeError("appearance conversion notes must be strings")
        return notes

    def _required_world(self) -> object:
        if self._world is None:
            raise _runtime_error("lifecycle", self._projection.backend.alias, "World is unavailable")
        return self._world

    def _require_prepared(self, stage: str) -> None:
        self._assert_authority(stage)
        if self._state != "prepared":
            raise _runtime_error(stage, self._projection.backend.alias, "adapter is not prepared")

    def _require_control_ready(self, operation: str) -> None:
        self._assert_authority(operation, control=True)
        if self._state != "prepared":
            raise _control_error(self._projection.backend.alias, f"operation={operation}: adapter is not prepared")

    def _bind_authority(self, operation: str) -> None:
        try:
            self._guard.bind()
        except ThreadAffinityError as error:
            self._record_authority_rejection(operation, error)
            raise _runtime_error(
                f"{operation}.authority",
                self._projection.backend.alias,
                f"operation={operation}: authority thread rejected the call",
            ) from error

    def _assert_authority(self, operation: str, *, control: bool = False) -> None:
        try:
            self._guard.assert_current()
        except ThreadAffinityError as error:
            self._record_authority_rejection(operation, error)
            if control:
                raise ControlBackendError(
                    f"unirobosim.control.authority: backend={self._projection.backend.alias}: "
                    f"operation={operation}: authority thread rejected the call"
                ) from error
            raise _runtime_error(
                f"{operation}.authority",
                self._projection.backend.alias,
                f"operation={operation}: authority thread rejected the call",
            ) from error

    def _invalidate_caches(self) -> None:
        self._state_cache_key = None
        self._state_cache.clear()
        self._camera_rgb_cache.clear()
        self._camera_pose_cache.clear()
        self._frame_observation_cache.clear()
        self._encoded_media_cache.clear()

    def _invalidate_planning_static_view(self) -> None:
        self._planning_static_view = None
        self._frame_observation_offsets.clear()
        self._frame_observation_cache.clear()
        self._recorded_geometry_layout = None

    def _attest_planning_world(self, world: Any, api: Any) -> None:
        if self._planning_world_attested:
            return
        if not _invoke(
            "planning_scene.protocol",
            self._projection.backend.alias,
            lambda: isinstance(world, api.PlanningSceneWorld),
        ):
            raise _runtime_error(
                "planning_scene",
                self._projection.backend.alias,
                "PLANNING_SCENE_INCOMPLETE",
            )
        self._planning_world_attested = True

    def _cleanup(self) -> tuple[BaseException, ...]:
        """Release owned resources in reverse order without losing retry handles."""

        self._performance_counters = None
        errors: list[BaseException] = list(self._close_planning_resources())
        world, session = self._world, self._session
        diagnostics_confirmed = False
        if world is not None:
            self._world_close_attempts += 1
            try:
                world.close()
            except BaseException as error:
                errors.append(error)
            else:
                self._world = None
            self._record("world.close_attempted")
            try:
                self._sample_runtime_diagnostics("world.close_attempted", live_worlds=0, native_clients=0)
            except BaseException as error:
                errors.append(error)
            else:
                diagnostics_confirmed = True
        if session is not None:
            self._session_close_attempts += 1
            try:
                session.close()
            except BaseException as error:
                errors.append(error)
            else:
                self._session = None
            self._record("session.close_attempted")
            try:
                self._sample_runtime_diagnostics("session.close_attempted", live_worlds=0, native_clients=0)
            except BaseException as error:
                errors.append(error)
            else:
                diagnostics_confirmed = True
        if (
            self._provider is not None
            and self._provider_open_entered
            and self._world is None
            and self._session is None
            and not diagnostics_confirmed
        ):
            try:
                self._sample_runtime_diagnostics("provider.cleanup", live_worlds=0, native_clients=0)
            except BaseException as error:
                errors.append(error)
            else:
                diagnostics_confirmed = True
        if (
            not errors
            and self._world is None
            and self._session is None
            and (diagnostics_confirmed or not self._runtime_diagnostics_required or not self._provider_open_entered)
        ):
            self._provider = None
            self._provider_open_entered = False
        if self._world is None:
            for name in ("_planning_resource_leases", "_planning_cleanup_leases"):
                if hasattr(self, name):
                    delattr(self, name)
        self._live.clear()
        self._live_rigids.clear()
        self._live_fluids.clear()
        self._live_deformables.clear()
        self._live_cameras.clear()
        self._invalidate_caches()
        self._invalidate_planning_static_view()
        self._planning_world_attested = False
        self._planning_native_batch_supported = None
        self._planning_native_update_supported = None
        self._declared_capabilities = frozenset()
        self._scene_drag_kinematic_rigid_supported = False
        self._scene_command_paths = None
        self._scene_command_settlements.clear()
        self._persistent_targets.clear()
        self._position_convergence_samples.clear()
        return tuple(errors)

    def _sample_runtime_diagnostics(
        self,
        stage: str,
        *,
        live_worlds: int,
        native_clients: int | None,
    ) -> None:
        if not self._runtime_diagnostics_required:
            return
        provider = self._provider
        if provider is None:
            raise _runtime_error(
                "runtime_diagnostics",
                self._projection.backend.alias,
                "required Provider diagnostics are unavailable",
            )
        api = _api()
        snapshot = _invoke(
            "runtime_diagnostics",
            self._projection.backend.alias,
            lambda: api.read_runtime_diagnostics(provider),
        )
        if not isinstance(snapshot, api.RuntimeDiagnostics):
            raise _runtime_error(
                "runtime_diagnostics",
                self._projection.backend.alias,
                "Provider returned an invalid runtime diagnostics snapshot",
            )
        expected_mode = self._projection.backend.runtime_connection_mode
        portable = _portable_diagnostics_mapping(snapshot.to_dict())
        if portable.get("provider_id") != self._provider_id:
            raise _runtime_error(
                "runtime_diagnostics",
                self._projection.backend.alias,
                "Provider diagnostics identity differs from the selected Provider",
            )
        if expected_mode is not None and portable.get("connection_mode") != expected_mode:
            raise _runtime_error(
                "runtime_diagnostics",
                self._projection.backend.alias,
                "Provider connection mode differs from pinned backend metadata",
            )
        if portable.get("live_worlds") != live_worlds:
            raise _runtime_error(
                "runtime_diagnostics",
                self._projection.backend.alias,
                f"Provider reported {portable.get('live_worlds')} live Worlds; expected {live_worlds}",
            )
        if native_clients is not None and portable.get("native_clients") != native_clients:
            raise _runtime_error(
                "runtime_diagnostics",
                self._projection.backend.alias,
                f"Provider reported {portable.get('native_clients')} native clients; expected {native_clients}",
            )
        if len(self._runtime_diagnostics_trace) == _RUNTIME_DIAGNOSTICS_TRACE_CAPACITY:
            self._runtime_diagnostics_trace_dropped += 1
        self._runtime_diagnostics_trace.append(_portable_diagnostics_mapping({"stage": stage, **portable}))

    def _record(self, value: str) -> None:
        if len(self._trace) == _LIFECYCLE_TRACE_CAPACITY:
            self._trace_dropped += 1
        try:
            portable = canonical_string(value, "UniRoboSim lifecycle trace")
        except (TypeError, ValueError) as error:
            raise RuntimeInvariantError("UniRoboSim lifecycle trace is not portable") from error
        self._trace.append(portable)

    def _append_applied_control_trace(self, item: dict[str, object]) -> None:
        if len(self._applied_control_trace) == _APPLIED_CONTROL_TRACE_CAPACITY:
            self._applied_control_trace_dropped += 1
        self._applied_control_trace.append(_portable_diagnostics_mapping(item))

    def _record_authority_rejection(self, operation: str, error: ThreadAffinityError) -> None:
        if len(self._authority_rejections) == _AUTHORITY_REJECTION_CAPACITY:
            self._authority_rejections_dropped += 1
        self._authority_rejections.append(
            {
                "operation": operation,
                "backend": self._projection.backend.alias,
                "owner_thread_id": self._guard.owner_thread_id,
                "caller_thread_id": threading.get_ident(),
                "error_type": bounded_type_name(error, fallback="UnknownError"),
                "message": bounded_exception_text(error),
            }
        )
        self._record(f"authority.rejected:{operation}")


def _api() -> Any:
    return import_module("unirobosim.api")


def _transform_visualization_primitive(
    primitive: VisualizationPrimitive,
    world_T_frame: object,
    api: Any,
    world_frame_id: str,
) -> VisualizationPrimitive:
    position = tuple(float(value) for value in cast(Any, world_T_frame).position_m)
    orientation = tuple(float(value) for value in cast(Any, world_T_frame).orientation_xyzw)
    source_frame_id = str(primitive.metadata.get("fastsim.frame_id", "world"))
    values = primitive.geometry_m.values
    transformed: tuple[float, ...]
    if primitive.kind in {
        VisualizationPrimitiveKind.POINT_SET,
        VisualizationPrimitiveKind.TEXT,
        VisualizationPrimitiveKind.TRAJECTORY,
        VisualizationPrimitiveKind.LINE_LIST,
    }:
        transformed = tuple(
            coordinate
            for offset in range(0, len(values), 3)
            for coordinate in _transform_point(
                position,
                orientation,
                cast(tuple[float, float, float], values[offset : offset + 3]),
            )
        )
    elif primitive.kind is VisualizationPrimitiveKind.COORDINATE_AXES:
        rows: list[float] = []
        for offset in range(0, len(values), 7):
            rows.extend(
                _transform_point(
                    position,
                    orientation,
                    cast(tuple[float, float, float], values[offset : offset + 3]),
                )
            )
            rows.extend(
                _quaternion_multiply(
                    orientation,
                    cast(tuple[float, float, float, float], values[offset + 3 : offset + 7]),
                )
            )
        transformed = tuple(rows)
    elif primitive.kind is VisualizationPrimitiveKind.BOUNDING_BOX:
        rows = []
        for offset in range(0, len(values), 10):
            rows.extend(
                _transform_point(
                    position,
                    orientation,
                    cast(tuple[float, float, float], values[offset : offset + 3]),
                )
            )
            rows.extend(float(value) for value in values[offset + 3 : offset + 6])
            rows.extend(
                _quaternion_multiply(
                    orientation,
                    cast(tuple[float, float, float, float], values[offset + 6 : offset + 10]),
                )
            )
        transformed = tuple(rows)
    elif primitive.kind is VisualizationPrimitiveKind.MESH_INSTANCE:
        rows = []
        for offset in range(0, len(values), 10):
            rows.extend(
                _transform_point(
                    position,
                    orientation,
                    cast(tuple[float, float, float], values[offset : offset + 3]),
                )
            )
            rows.extend(
                _quaternion_multiply(
                    orientation,
                    cast(tuple[float, float, float, float], values[offset + 3 : offset + 7]),
                )
            )
            rows.extend(float(value) for value in values[offset + 7 : offset + 10])
        transformed = tuple(rows)
    else:  # pragma: no cover - the public enum is closed and validated upstream
        raise _runtime_error("visualization.publish", "unirobosim", "visualization primitive kind is unknown")
    metadata = primitive.metadata.to_dict()
    metadata["fastsim.source_frame_id"] = source_frame_id
    metadata["fastsim.frame_id"] = world_frame_id
    return replace(
        primitive,
        geometry_m=ArrayValue(primitive.geometry_m.shape, transformed, dtype=primitive.geometry_m.dtype),
        metadata=FrozenMap(metadata),
    )


def _transform_point(
    translation: tuple[float, ...],
    orientation: tuple[float, ...],
    point: tuple[float, float, float],
) -> tuple[float, float, float]:
    rotated = _rotate_vector(orientation, point)
    return cast(tuple[float, float, float], tuple(rotated[index] + translation[index] for index in range(3)))


def _rotate_vector(
    orientation: tuple[float, ...],
    vector: tuple[float, float, float],
) -> tuple[float, float, float]:
    qx, qy, qz, qw = orientation
    vx, vy, vz = vector
    tx = 2.0 * (qy * vz - qz * vy)
    ty = 2.0 * (qz * vx - qx * vz)
    tz = 2.0 * (qx * vy - qy * vx)
    return (
        vx + qw * tx + qy * tz - qz * ty,
        vy + qw * ty + qz * tx - qx * tz,
        vz + qw * tz + qx * ty - qy * tx,
    )


def _quaternion_multiply(
    left: tuple[float, ...],
    right: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    lx, ly, lz, lw = left
    rx, ry, rz, rw = right
    value = (
        lw * rx + lx * rw + ly * rz - lz * ry,
        lw * ry - lx * rz + ly * rw + lz * rx,
        lw * rz + lx * ry - ly * rx + lz * rw,
        lw * rw - lx * rx - ly * ry - lz * rz,
    )
    norm = math.sqrt(sum(item * item for item in value))
    if norm <= 0.0 or not math.isfinite(norm):
        raise _runtime_error("visualization.publish", "unirobosim", "visualization orientation is invalid")
    return cast(tuple[float, float, float, float], tuple(item / norm for item in value))


def _planning_resource_fault(error: BaseException) -> _PlanningResourceFault:
    """Detach an upstream resource error into one bounded stable category."""

    api = _api()
    exact = type(error)
    if exact is api.PlanningSceneNotFoundError:
        kind = "lookup"
    elif exact is api.PlanningSceneRepresentationError:
        kind = "representation"
    elif exact is api.PlanningSceneStaleGenerationError:
        kind = "stale_generation"
    elif exact in {api.PlanningSceneHashMismatchError, api.PlanningSceneContractError}:
        kind = "integrity"
    else:
        kind = "unavailable"
    messages = {
        "lookup": "planning resource was not found",
        "representation": "planning resource representation is unavailable",
        "stale_generation": "planning resource generation is stale",
        "integrity": "planning resource integrity validation failed",
        "unavailable": "planning resource operation failed",
    }
    return _PlanningResourceFault(kind, messages[kind])


def _scrub_exception(error: BaseException) -> None:
    try:
        error.__traceback__ = None
        error.__cause__ = None
        error.__context__ = None
    except BaseException:
        return


def _has_cleanup_contract(value: object) -> bool:
    """Return whether a pre-validation child can be retried through ``close``."""

    try:
        close = value.close  # type: ignore[attr-defined]
    except BaseException:
        return False
    return callable(close)


def _all_finite_numbers(values: Iterable[object]) -> bool:
    try:
        return all(math.isfinite(float(value)) for value in values)
    except (OverflowError, TypeError, ValueError):
        return False


def _velocity_unit(position_unit: str) -> str:
    return "rad/s" if position_unit == "rad" else "m/s"


def _portable_diagnostics(
    value: object,
    *,
    max_nodes: int = _PROVIDER_DIAGNOSTICS_MAX_NODES,
) -> object:
    """Detach one bounded diagnostics graph into exact portable builtins."""

    node_count = [0]
    active: set[int] = set()

    def lower(item: object, *, depth: int, path: str) -> object:
        node_count[0] += 1
        if node_count[0] > max_nodes:
            raise RuntimeInvariantError("UniRoboSim diagnostics exceed the portable node limit")
        if depth > _DIAGNOSTICS_MAX_DEPTH:
            raise RuntimeInvariantError("UniRoboSim diagnostics exceed the portable depth limit")
        if item is None:
            return None
        if isinstance(item, bool):
            return bool(item)
        if isinstance(item, str):
            text = canonical_string(item, f"diagnostics value at {path}", allow_empty=True)
            if len(text) > _DIAGNOSTICS_MAX_TEXT:
                return f"{text[:_DIAGNOSTICS_MAX_TEXT]}…"
            return text
        if isinstance(item, int):
            integer = canonical_int(item, f"diagnostics value at {path}")
            if integer.bit_length() > _DIAGNOSTICS_MAX_INT_BITS:
                raise RuntimeInvariantError("UniRoboSim diagnostics integer exceeds the portable limit")
            return integer
        if isinstance(item, float):
            number = canonical_float(item, f"diagnostics value at {path}")
            if not math.isfinite(number):
                raise RuntimeInvariantError("UniRoboSim diagnostics contain a non-finite float")
            return number
        if isinstance(item, np.generic):
            return lower(item.item(), depth=depth + 1, path=path)
        if isinstance(item, Mapping):
            identity = id(item)
            if identity in active:
                raise RuntimeInvariantError("UniRoboSim diagnostics contain a cycle")
            if len(item) > _DIAGNOSTICS_MAX_CONTAINER_ITEMS:
                raise RuntimeInvariantError("UniRoboSim diagnostics mapping exceeds the item limit")
            active.add(identity)
            try:
                result: dict[str, object] = {}
                for key, child in item.items():
                    if not isinstance(key, str):
                        raise RuntimeInvariantError("UniRoboSim diagnostics mapping keys must be strings")
                    portable_key = canonical_string(key, f"diagnostics key at {path}")
                    if len(portable_key) > _DIAGNOSTICS_MAX_KEY_TEXT:
                        raise RuntimeInvariantError("UniRoboSim diagnostics mapping key exceeds the text limit")
                    if portable_key in result:
                        raise RuntimeInvariantError("UniRoboSim diagnostics key normalization collided")
                    result[portable_key] = lower(
                        child,
                        depth=depth + 1,
                        path=f"{path}.{portable_key}",
                    )
                return result
            finally:
                active.remove(identity)
        if isinstance(item, (list, tuple)):
            identity = id(item)
            if identity in active:
                raise RuntimeInvariantError("UniRoboSim diagnostics contain a cycle")
            if len(item) > _DIAGNOSTICS_MAX_CONTAINER_ITEMS:
                raise RuntimeInvariantError("UniRoboSim diagnostics sequence exceeds the item limit")
            active.add(identity)
            try:
                lowered = tuple(
                    lower(child, depth=depth + 1, path=f"{path}[{index}]") for index, child in enumerate(item)
                )
                return list(lowered) if isinstance(item, list) else lowered
            finally:
                active.remove(identity)
        raise RuntimeInvariantError(f"UniRoboSim diagnostics contain unsupported value type {bounded_type_name(item)}")

    return lower(value, depth=0, path="$")


def _portable_diagnostics_mapping(
    value: Mapping[str, object],
    *,
    max_nodes: int = _PROVIDER_DIAGNOSTICS_MAX_NODES,
) -> dict[str, object]:
    lowered = _portable_diagnostics(value, max_nodes=max_nodes)
    if not isinstance(lowered, dict):
        raise RuntimeInvariantError("UniRoboSim diagnostics root must be a mapping")
    return cast(dict[str, object], lowered)


def _portable_tick_fields(tick: object, stage: str) -> tuple[int, float]:
    try:
        step = canonical_int(tick.step_index, f"UniRoboSim {stage} tick step")  # type: ignore[attr-defined]
        sim_time = canonical_float(
            tick.sim_time_seconds,  # type: ignore[attr-defined]
            f"UniRoboSim {stage} tick time",
        )
    except (AttributeError, TypeError, ValueError) as error:
        raise RuntimeInvariantError(f"UniRoboSim {stage} tick contains non-portable values") from error
    if step < 0 or not math.isfinite(sim_time) or sim_time < 0.0:
        raise RuntimeInvariantError(f"UniRoboSim {stage} tick contains non-portable values")
    return step, sim_time


def _backend_entry_points() -> tuple[ProviderEntryPoint, ...]:
    return cast(
        tuple[ProviderEntryPoint, ...],
        tuple(metadata.entry_points(group=PROVIDER_ENTRY_POINT_GROUP)),
    )


def _invoke(stage: str, alias: str, function: Callable[[], Any]) -> Any:
    try:
        return function()
    except RuntimeInvariantError:
        raise
    except BaseException as error:
        raise _runtime_error(stage, alias, f"{stage} failed: {_exception_detail(error)}") from error


def _exception_detail(error: BaseException) -> str:
    """Keep backend diagnostics actionable without leaking tracebacks or unbounded text."""

    parts: list[str] = []
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen and len(parts) < 4:
        seen.add(id(current))
        message = str(current).replace("\x00", " ").replace("\r", " ").replace("\n", " ").strip()
        parts.append(f"{type(current).__name__}: {message or 'no detail'}")
        cause = current.__cause__
        current = cause if isinstance(cause, BaseException) else None
    return " <- ".join(parts)[:2048]


def _invoke_provider_factory(alias: str, factory: Callable[..., Any], *, launch_profile: str) -> Any:
    """Call the additive Provider SPI and diagnose pre-profile factories clearly."""

    try:
        return factory(launch_profile=launch_profile)
    except TypeError:
        raise _runtime_error(
            "provider.factory",
            alias,
            "factory must accept the keyword argument 'launch_profile'; update the UniRoboSim adapter",
        ) from None
    except RuntimeInvariantError:
        raise
    except BaseException as error:
        raise _runtime_error("provider.factory", alias, "provider.factory failed") from error


def _runtime_error(stage: str, alias: str, message: str) -> RuntimeInvariantError:
    return RuntimeInvariantError(f"unirobosim.{stage}: backend={alias}: {message}")


def _native_scene_identifier(kind: str, generation: int, public_id: str) -> str:
    """Namespace native idempotence keys, hashing only overlong identifiers."""

    prefix = f"fastsim-{kind}-g{generation}-"
    candidate = f"{prefix}{public_id}"
    if len(candidate) <= 128:
        return candidate
    digest = blake2s(public_id.encode("ascii"), digest_size=16).hexdigest()
    retained = 128 - len(prefix) - len(digest) - 1
    return f"{prefix}{public_id[:retained]}-{digest}"


def _control_error(alias: str, message: str) -> ControlBackendError:
    return ControlBackendError(f"unirobosim.control: backend={alias}: {message}")


def _normalized_distribution_name(value: object) -> str:
    if not isinstance(value, str) or not value:
        return ""
    return re.sub(r"[-_.]+", "-", value).lower()


def _planning_catalog_static_key(catalog: Any) -> tuple[int, int, int, str]:
    """Return the immutable catalog attestation carried by an exact Uni value."""

    return (
        catalog.generation,
        catalog.catalog_revision,
        catalog.geometry_revision,
        catalog.content_sha256,
    )


def _planning_state_static_key(state: Any) -> tuple[int, int, int, str]:
    """Return the catalog attestation embedded in one dynamic state value."""

    return (
        state.generation,
        state.catalog_revision,
        state.geometry_revision,
        state.catalog_content_sha256,
    )


def _trusted_native_planning_request(request_type: type, geometry_id: str, representation: object) -> object:
    """Project values already closed against FastSim's attested catalog index."""

    request = object.__new__(request_type)
    object.__setattr__(request, "geometry_id", geometry_id)
    object.__setattr__(request, "representation", representation)
    return request


def _trusted_retick_planning_value(value: object, tick: object, api: Any) -> object:
    """Retick an already-validated native value without rewalking its payload."""

    value_type = type(value)
    if value_type not in {api.PlanningSceneUpdate, api.PlanningSceneDelta}:
        raise TypeError("planning value type is invalid")
    state = value.state
    if state is not None:
        if type(state) is not api.PlanningSceneState:
            raise TypeError("planning state type is invalid")
        next_state = object.__new__(type(state))
        for name in type(state).__slots__:
            object.__setattr__(next_state, name, tick if name == "tick" else getattr(state, name))
        state = next_state
    result = object.__new__(value_type)
    for name in value_type.__slots__:
        replacement = tick if name == "tick" else state if name == "state" else getattr(value, name)
        object.__setattr__(result, name, replacement)
    return result


def _planning_resource_batch_tokens(
    registry: Mapping[str, _NativePlanningLease],
    count: int,
) -> tuple[str, ...]:
    """Allocate ordered opaque tokens with one entropy draw per batch."""

    if count == 0:
        return ()
    while True:
        prefix = secrets.token_hex(32)
        tokens = tuple(f"{prefix}.{index:x}" for index in range(count))
        if all(token not in registry for token in tokens):
            return tokens


def _portable_provider_descriptor(descriptor: object) -> dict[str, object]:
    return _portable_diagnostics_mapping(
        {
            "provider_id": descriptor.provider_id,
            "display_name": descriptor.display_name,
            "version": descriptor.version,
            "contract_version": descriptor.contract_version,
            "capabilities": [declaration.to_dict() for declaration in descriptor.capabilities],
            "metadata": descriptor.metadata.to_dict(),
        }
    )


__all__: tuple[str, ...] = ()
