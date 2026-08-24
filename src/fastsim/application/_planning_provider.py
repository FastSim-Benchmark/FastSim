"""Application-owned mapping from detached Uni planning publications."""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from importlib import import_module
from types import MappingProxyType
from typing import Any, Generic, Protocol, TypeVar, cast

from fastsim.api.frames import (
    FrameCatalogSnapshot,
    FrameDelta,
    FrameDescriptor,
    FrameKind,
    FrameQuery,
    FrameQueryError,
    FrameQueryErrorCode,
    FrameTransform,
    TransformStamped,
)
from fastsim.api.geometry import (
    GEOMETRY_RESOURCE_DECODED_LIMIT_BYTES,
    GEOMETRY_RESOURCE_READ_LIMIT_BYTES,
    AxisAlignedBoundingBox,
    CollisionFilterMetadata,
    GeometryAttachmentRecord,
    GeometryAxis,
    GeometryAxisConvention,
    GeometryCapabilities,
    GeometryCatalogEntry,
    GeometryCatalogSnapshot,
    GeometryContentProfile,
    GeometryDelta,
    GeometryDeltaKind,
    GeometryDType,
    GeometryLocalPose,
    GeometryLocatorScheme,
    GeometryMotionClass,
    GeometryPurpose,
    GeometryQuery,
    GeometryRepresentation,
    GeometryResourceLeaseDescriptor,
    GeometryStorageKind,
    GeometryTransform,
    GeometryTransformSnapshot,
    InlineBox,
    InlineCapsule,
    InlineCompound,
    InlineCompoundPart,
    InlineCylinder,
    InlineHalfspace,
    InlineSphere,
    MeshResourceSchema,
    SceneGeometryError,
    SceneGeometryErrorCode,
    ScopedResourceLocator,
    SdfResourceSchema,
    SignedGeometryAxis,
    VoxelResourceSchema,
    aabb_intersects_halfspace,
    validate_geometry_projection,
    validate_geometry_resource_binding,
)
from fastsim.api.scene import (
    SIMULATOR_EFFECTIVE_COMPONENT_IDENTITY,
    SIMULATOR_EFFECTIVE_COMPONENT_VERSION,
    SIMULATOR_EFFECTIVE_ENTITY_ID,
    SIMULATOR_EFFECTIVE_ENTITY_KIND,
    ArticulationDescriptor,
    ArticulationState,
    AttachmentState,
    EntityDescriptor,
    EntityState,
    JointDescriptor,
    LinkDescriptor,
    LinkState,
    Pose,
    SceneCatalogSnapshot,
    SceneDelta,
    SceneDeltaKind,
    SceneQuery,
    SceneQueryError,
    SceneQueryErrorCode,
    SceneStateSnapshot,
    Twist,
    validate_scene_state_against,
)
from fastsim.integrations.unirobosim._planning_raw import (
    _RawPlanningResource,
    _RawPlanningResourceError,
    _RawPlanningSnapshot,
    _RawPlanningSubscriptionClosedError,
    _RawPlanningUnavailableError,
    _RawPlanningUpdate,
)
from fastsim.plan import ExecutionPlan, FrozenDict, content_digest

from ._planning_services import (
    _contain_public_planning_errors,
    _contain_public_planning_errors_async,
    _discard_exception,
)

_PROJECTION_SCHEMA = "fastsim-application-planning-projection/1"
_COLLISION_LAYER_SCHEMA = "fastsim-collision-layer/1"
_MAPPER_SUBSCRIPTION_CAPACITY = 128
_MAPPER_HISTORY_CAPACITY = 128
_MAPPER_PRIME_TIMEOUT_SECONDS = 5.0
_MAPPER_RESUBSCRIBE_SECONDS = 0.01
_PUBLIC_SUBSCRIPTION_CAPACITY_MAX = 4096
_PLANNING_FRAMES_SCHEMA = "fastsim-planning-frames/2"
_PLANNING_FRAME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
_PLANNING_FRAME_KIND_MAP = MappingProxyType(
    {
        "ee": FrameKind.EE,
        "reference": FrameKind.REFERENCE,
        "sensor": FrameKind.SENSOR,
        "tool": FrameKind.TOOL,
    }
)
_PLANNING_FRAME_SOURCE_KINDS = frozenset({"joint", "link", "native_named"})
_MAX_PLANNING_FRAME_ENTRIES = 4_096
_MAX_PLANNING_FRAME_TEXT_CODEPOINTS = 512
_MAX_PLANNING_FRAME_NAME_BYTES = 1_024
_MAX_PLANNING_FRAME_TEXT_BYTES = 4_096
_SCOPED_DIGEST_MAX_GROUPS = 8
_SCOPED_DIGEST_MAX_IDENTIFIERS = 1_000_000
_SCOPED_DIGEST_MAX_IDENTIFIER_BYTES = 4_096

_DeltaT = TypeVar("_DeltaT", SceneDelta, FrameDelta, GeometryDelta)


class _RawSubscription(Protocol):
    def next(self, timeout: float | None = None) -> _RawPlanningUpdate: ...

    def close(self) -> None: ...


class _RawRoot(Protocol):
    @property
    def run_id(self) -> str: ...

    @property
    def plan_digest(self) -> str: ...

    @property
    def generation(self) -> int: ...

    @property
    def closed(self) -> bool: ...

    def snapshot(self, *, generation: int | None = None) -> _RawPlanningSnapshot: ...

    def capture(
        self,
        *,
        generation: int | None = None,
        timeout: float | None = None,
    ) -> _RawPlanningSnapshot: ...

    def subscribe(self, *, capacity: int) -> _RawSubscription: ...

    def open_resource(
        self,
        geometry_id: str,
        representation: object,
        *,
        generation: int,
        catalog_revision: int,
        sha256: str,
        timeout: float | None = None,
    ) -> _RawPlanningResource: ...

    def read_resource(
        self,
        resource: _RawPlanningResource | str,
        offset: int = 0,
        length: int | None = None,
        *,
        generation: int,
        timeout: float | None = None,
    ) -> bytes: ...

    def close_resource(
        self,
        resource: _RawPlanningResource | str,
        *,
        generation: int,
        timeout: float | None = None,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class _MappedPlanningComposite:
    provider_id: str
    world_id: str
    environment_index: int
    scene_catalog: SceneCatalogSnapshot
    scene_state: SceneStateSnapshot
    frame_catalog: FrameCatalogSnapshot
    frame_transforms: tuple[TransformStamped, ...]
    geometry_catalog: GeometryCatalogSnapshot
    geometry_transforms: GeometryTransformSnapshot
    world_frame_id: str
    frame_world_poses: MappingProxyType[str, Pose]


@dataclass(frozen=True, slots=True)
class _LockedPlanningFrameIntent:
    kind: FrameKind
    owner_link_name: str | None


class _MappedSubscription(Generic[_DeltaT]):
    """One bounded query-specific stream over mapped immutable composites."""

    __slots__ = (
        "_closed",
        "_condition",
        "_discard",
        "_dropped",
        "_items",
        "_last",
        "_make_delta",
        "_service",
    )

    def __init__(
        self,
        *,
        service: str,
        capacity: int,
        initial: _MappedPlanningComposite,
        make_delta: Any,
        discard: Any,
    ) -> None:
        _subscription_capacity(capacity)
        self._service = service
        self._condition = threading.Condition()
        self._items: deque[_DeltaT] = deque(maxlen=capacity)
        self._last = initial
        self._make_delta = make_delta
        self._discard = discard
        self._dropped = 0
        self._closed = False

    @property
    def dropped(self) -> int:
        with self._condition:
            return self._dropped

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    @_contain_public_planning_errors_async
    async def get_async(self, timeout: float | None = None) -> _DeltaT:
        timeout = _subscription_timeout(timeout)
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        while True:
            remaining = None if deadline is None else deadline - loop.time()
            if remaining is not None and remaining <= 0.0:
                raise TimeoutError("planning subscription wait timed out") from None
            wait_slice = 0.1 if remaining is None else min(0.1, remaining)
            try:
                return await asyncio.to_thread(self._get, wait_slice)
            except TimeoutError:
                continue

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._items.clear()
            self._condition.notify_all()
        self._discard(self)

    def _get(self, timeout: float) -> _DeltaT:
        deadline = time.monotonic() + timeout
        with self._condition:
            while not self._items:
                if self._closed:
                    _raise_subscription_closed(self._service, self._last)
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise TimeoutError("planning subscription wait timed out") from None
                self._condition.wait(remaining)
            return self._items.popleft()

    def _offer(self, current: _MappedPlanningComposite) -> None:
        with self._condition:
            if self._closed:
                return
            previous = self._last
        try:
            delta = cast(_DeltaT | None, self._make_delta(previous, current))
        except BaseException as error:
            _scrub(error)
            self._terminate_resync(current)
            return
        with self._condition:
            if self._closed:
                return
            self._last = current
            if delta is None:
                return
            if len(self._items) >= cast(int, self._items.maxlen):
                self._dropped += len(self._items) + 1
                self._items.clear()
                self._items.append(cast(_DeltaT, _resync_delta(self._service, previous)))
                self._closed = True
                self._condition.notify_all()
                terminal = True
            else:
                self._items.append(delta)
                self._condition.notify()
                terminal = bool(getattr(delta, "resync_required", False))
                if terminal:
                    self._closed = True
        if terminal:
            self._discard(self)

    def _terminate_resync(self, current: _MappedPlanningComposite | None = None) -> None:
        with self._condition:
            if self._closed:
                return
            previous = self._last
            if current is not None:
                self._last = current
            self._items.clear()
            self._items.append(cast(_DeltaT, _resync_delta(self._service, previous)))
            self._closed = True
            self._condition.notify_all()
        self._discard(self)


class _ProviderStreamGeometryResource:
    """Public provider-stream lease that never exposes the raw opaque token."""

    __slots__ = ("_closed", "_descriptor", "_discard", "_generation", "_lock", "_raw", "_resource")

    def __init__(
        self,
        *,
        descriptor: GeometryResourceLeaseDescriptor,
        raw: _RawRoot,
        resource: _RawPlanningResource,
        discard: Any,
    ) -> None:
        self._descriptor = descriptor
        self._raw = raw
        self._resource: _RawPlanningResource | None = resource
        self._generation = descriptor.generation
        self._discard = discard
        self._lock = threading.Lock()
        self._closed = False

    @property
    @_contain_public_planning_errors
    def descriptor(self) -> GeometryResourceLeaseDescriptor:
        with self._lock:
            if self._closed:
                self._raise_revoked()
            return self._descriptor

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @_contain_public_planning_errors
    def read(self, offset: int = 0, length: int | None = None) -> bytes:
        span = self._descriptor.read_span(offset, length)
        with self._lock:
            if self._closed or self._resource is None:
                self._raise_revoked()
            resource = cast(_RawPlanningResource, self._resource)
        resource_failure: tuple[SceneGeometryErrorCode, str] | None = None
        try:
            payload = self._raw.read_resource(
                resource,
                span[0],
                span[1],
                generation=self._generation,
            )
        except _RawPlanningResourceError as error:
            kind = error.kind
            _scrub(error)
            if kind == "integrity":
                resource_failure = (
                    SceneGeometryErrorCode.GEOMETRY_HASH_MISMATCH,
                    "geometry resource read failed integrity validation",
                )
            else:
                resource_failure = (
                    SceneGeometryErrorCode.RESOURCE_LEASE_REVOKED,
                    "geometry resource lease is closed or revoked",
                )
        if resource_failure is not None:
            self._revoke()
            code, message = resource_failure
            resource_failure = None
            raise SceneGeometryError(
                code,
                message,
                run_id=self._descriptor.run_id,
                generation=self._generation,
            ) from None
        if type(payload) is not bytes or len(payload) != span[1]:
            self._revoke()
            raise SceneGeometryError(
                SceneGeometryErrorCode.GEOMETRY_HASH_MISMATCH,
                "geometry resource read returned an invalid span",
                run_id=self._descriptor.run_id,
                generation=self._generation,
            ) from None
        with self._lock:
            if self._closed:
                self._raise_revoked()
        return payload

    def close(self) -> None:
        self._revoke()

    def _revoke(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            resource = self._resource
            self._resource = None
        try:
            if resource is not None:
                self._raw.close_resource(resource, generation=self._generation)
        except BaseException as error:
            _scrub(error)
        try:
            self._discard(self)
        except BaseException as error:
            _scrub(error)

    def _raise_revoked(self) -> None:
        raise SceneGeometryError(
            SceneGeometryErrorCode.RESOURCE_LEASE_REVOKED,
            "geometry resource lease is closed or revoked",
            run_id=self._descriptor.run_id,
            generation=self._generation,
        ) from None


class ApplicationPlanningReadProvider:
    """Map one demanded raw root on a dedicated non-authority worker."""

    __slots__ = (
        "_closed",
        "_condition",
        "_current",
        "_failure",
        "_history",
        "_plan",
        "_planning_frame_intents",
        "_raw",
        "_resources",
        "_subscription",
        "_subscriptions",
        "_thread",
    )

    def __init__(self, plan: ExecutionPlan, raw_root: _RawRoot) -> None:
        if type(plan) is not ExecutionPlan:
            raise TypeError("application planning mapper requires an exact ExecutionPlan")
        _validate_raw_root(raw_root, plan)
        self._plan = plan
        self._planning_frame_intents = _locked_planning_frame_intents(plan)
        self._raw = raw_root
        self._condition = threading.Condition()
        self._current: _MappedPlanningComposite | None = None
        self._history: deque[_MappedPlanningComposite] = deque(maxlen=_MAPPER_HISTORY_CAPACITY)
        self._failure: RuntimeError | None = None
        self._subscription: _RawSubscription | None = None
        self._subscriptions: set[_MappedSubscription[Any]] = set()
        self._resources: set[_ProviderStreamGeometryResource] = set()
        self._closed = False
        self._thread = threading.Thread(
            target=self._run,
            name=f"fastsim-planning-mapper:{raw_root.run_id}",
            daemon=True,
        )
        self._thread.start()
        self._prime()

    @property
    def run_id(self) -> str:
        return self._raw.run_id

    @property
    def plan_digest(self) -> str:
        return self._raw.plan_digest

    @property
    def generation(self) -> int:
        return self._raw.generation

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    @property
    def geometry_capabilities(self) -> GeometryCapabilities:
        supported = tuple(
            item for item in sorted(GeometryRepresentation, key=str) if item is not GeometryRepresentation.HEIGHTFIELD
        )
        return GeometryCapabilities(
            representations=supported,
            storage_kinds=(GeometryStorageKind.INLINE, GeometryStorageKind.PROVIDER_STREAM),
            content_profiles=tuple(
                item
                for item in sorted(GeometryContentProfile, key=str)
                if item is not GeometryContentProfile.HEIGHTFIELD_DENSE_RAW_LE_V1
            ),
            max_catalog_entries=100_000,
            max_subscription_capacity=_PUBLIC_SUBSCRIPTION_CAPACITY_MAX,
            max_resource_bytes=GEOMETRY_RESOURCE_DECODED_LIMIT_BYTES,
            max_decoded_resource_bytes=GEOMETRY_RESOURCE_DECODED_LIMIT_BYTES,
            supports_structural_deltas=True,
            supports_transform_deltas=True,
        )

    def capture_composite(self) -> _MappedPlanningComposite:
        """Refresh and return one immutable publication for coherent capture.

        Refresh is demand-only and executes through the raw authority mailbox.
        All returned members were validated as one raw publication before it
        was installed as ``_current``.
        """

        return self._refresh_current("planning.capture")

    @_contain_public_planning_errors
    def scene_catalog(self, query: SceneQuery | None = None) -> SceneCatalogSnapshot:
        current = self._refresh_current("scene")
        return _filter_scene(current.scene_catalog, current.scene_state, query)[0]

    @_contain_public_planning_errors
    def scene_state(self, query: SceneQuery | None = None) -> SceneStateSnapshot:
        current = self._refresh_current("scene")
        return _filter_scene(current.scene_catalog, current.scene_state, query)[1]

    @_contain_public_planning_errors
    def frame_catalog(self, query: FrameQuery | None = None) -> FrameCatalogSnapshot:
        current = self._refresh_current("frame")
        return _filter_frames(current.frame_catalog, query)

    @_contain_public_planning_errors
    def frame_lookup(
        self,
        target_frame: str,
        source_frame: str,
        *,
        generation: int | None = None,
    ) -> TransformStamped:
        current = self._refresh_current("frame")
        current_generation = current.scene_state.generation
        if generation is not None and generation != current_generation:
            raise FrameQueryError(
                FrameQueryErrorCode.STALE_GENERATION,
                "requested frame generation is stale",
                run_id=self.run_id,
                generation=current_generation,
            ) from None
        poses = current.frame_world_poses
        if target_frame not in poses or source_frame not in poses:
            raise FrameQueryError(
                FrameQueryErrorCode.FRAME_NOT_FOUND,
                "requested frame is absent from the current catalog",
                run_id=self.run_id,
                generation=current_generation,
            ) from None
        envelope = current.frame_transforms[0]
        return TransformStamped(
            run_id=envelope.run_id,
            generation=envelope.generation,
            sim_tick=envelope.sim_tick,
            sim_time_s=envelope.sim_time_s,
            sequence=envelope.sequence,
            captured_monotonic_ns=envelope.captured_monotonic_ns,
            world_revision=envelope.world_revision,
            catalog_revision=envelope.catalog_revision,
            catalog_content_sha256=envelope.catalog_content_sha256,
            transform_revision=envelope.transform_revision,
            target_frame=target_frame,
            source_frame=source_frame,
            target_T_source=_relative_pose(poses[target_frame], poses[source_frame], target_frame),
        )

    @_contain_public_planning_errors
    def geometry_catalog(self, query: GeometryQuery | None = None) -> GeometryCatalogSnapshot:
        current = self._refresh_current("geometry")
        return _filter_geometry(current, query)[0]

    @_contain_public_planning_errors
    def geometry_transforms(self, query: GeometryQuery | None = None) -> GeometryTransformSnapshot:
        current = self._refresh_current("geometry")
        return _filter_geometry(current, query)[1]

    @_contain_public_planning_errors
    def subscribe_scene(
        self,
        query: SceneQuery | None = None,
        capacity: int = 16,
    ) -> _MappedSubscription[SceneDelta]:
        if query is not None and type(query) is not SceneQuery:
            raise TypeError("scene query must be an exact SceneQuery or None")
        return self._new_subscription(
            "scene",
            capacity,
            lambda previous, current: _scene_delta(previous, current, query),
        )

    @_contain_public_planning_errors
    def subscribe_frames(
        self,
        query: FrameQuery | None = None,
        capacity: int = 16,
    ) -> _MappedSubscription[FrameDelta]:
        if query is not None and type(query) is not FrameQuery:
            raise TypeError("frame query must be an exact FrameQuery or None")
        return self._new_subscription(
            "frame",
            capacity,
            lambda previous, current: _frame_delta(previous, current, query),
        )

    @_contain_public_planning_errors
    def subscribe_geometry(
        self,
        query: GeometryQuery | None = None,
        capacity: int = 16,
    ) -> _MappedSubscription[GeometryDelta]:
        if query is not None and type(query) is not GeometryQuery:
            raise TypeError("geometry query must be an exact GeometryQuery or None")
        return self._new_subscription(
            "geometry",
            capacity,
            lambda previous, current: _geometry_delta(previous, current, query),
        )

    @_contain_public_planning_errors_async
    async def resolve_geometry(
        self,
        geometry_id: str,
        representation: GeometryRepresentation | str | None = None,
        query: GeometryQuery | None = None,
    ) -> _ProviderStreamGeometryResource:
        if query is not None and type(query) is not GeometryQuery:
            raise TypeError("geometry query must be an exact GeometryQuery or None")
        return await asyncio.to_thread(
            self._resolve_geometry_sync,
            geometry_id,
            representation,
            query,
        )

    def synchronize_generation(self, generation: int, timeout: float | None = None) -> None:
        if type(generation) is not int or generation <= 0:
            raise TypeError("planning generation must be a positive exact integer")
        timeout = _subscription_timeout(timeout)
        try:
            publication = self._raw.capture(generation=generation, timeout=timeout)
        except BaseException as error:
            _scrub(error)
            raise RuntimeError("planning mapper generation synchronization failed") from None
        mapped = _map_planning_snapshot(
            publication,
            self._plan,
            self._planning_frame_intents,
        )
        current = self._install_mapped(mapped)
        if current.scene_state.generation != generation:
            raise RuntimeError("planning mapper advanced beyond the requested generation") from None

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            subscription = self._subscription
            subscriptions = tuple(self._subscriptions)
            resources = tuple(self._resources)
            self._subscriptions.clear()
            self._resources.clear()
            self._condition.notify_all()
        for scoped in subscriptions:
            scoped.close()
        for resource in resources:
            resource.close()
        if subscription is not None:
            try:
                subscription.close()
            except BaseException as error:
                _scrub(error)
        if self._thread is not threading.current_thread():
            self._thread.join(timeout=5.0)
        with self._condition:
            self._current = None
            self._history.clear()

    def _new_subscription(
        self,
        service: str,
        capacity: int,
        make_delta: Any,
    ) -> _MappedSubscription[Any]:
        _subscription_capacity(capacity)
        current = self._refresh_current(service)
        subscription = _MappedSubscription(
            service=service,
            capacity=capacity,
            initial=current,
            make_delta=make_delta,
            discard=self._discard_subscription,
        )
        with self._condition:
            unavailable = self._closed or self._failure is not None or self._current is None
            latest = self._current
            if not unavailable and latest is not current:
                current = cast(_MappedPlanningComposite, latest)
                subscription = _MappedSubscription(
                    service=service,
                    capacity=capacity,
                    initial=current,
                    make_delta=make_delta,
                    discard=self._discard_subscription,
                )
            if not unavailable:
                self._subscriptions.add(subscription)
                self._condition.notify_all()
        if unavailable:
            self._require_current(service)
        deadline = time.monotonic() + _MAPPER_PRIME_TIMEOUT_SECONDS
        with self._condition:
            while (
                subscription in self._subscriptions
                and self._subscription is None
                and not self._closed
                and self._failure is None
            ):
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                self._condition.wait(remaining)
            active = self._subscription is not None
        if not active:
            subscription.close()
            self._require_current(service)
            raise TimeoutError("planning subscription did not activate within its bounded timeout") from None
        return subscription

    def _discard_subscription(self, subscription: _MappedSubscription[Any]) -> None:
        with self._condition:
            self._subscriptions.discard(subscription)
            raw_subscription = self._subscription if not self._subscriptions else None
            self._condition.notify_all()
        if raw_subscription is not None:
            try:
                raw_subscription.close()
            except BaseException as error:
                _scrub(error)

    def _discard_resource(self, resource: _ProviderStreamGeometryResource) -> None:
        with self._condition:
            self._resources.discard(resource)

    def _resolve_geometry_sync(
        self,
        geometry_id: str,
        representation: GeometryRepresentation | str | None,
        query: GeometryQuery | None,
    ) -> _ProviderStreamGeometryResource:
        if type(geometry_id) is not str or not geometry_id:
            raise TypeError("geometry_id must be an exact non-empty string")
        requested: GeometryRepresentation | None
        if representation is None:
            requested = None
        elif type(representation) is GeometryRepresentation:
            requested = representation
        elif type(representation) is str:
            try:
                requested = GeometryRepresentation(representation)
            except ValueError:
                raise SceneGeometryError(
                    SceneGeometryErrorCode.REPRESENTATION_UNAVAILABLE,
                    "requested geometry representation is unsupported",
                    run_id=self.run_id,
                    generation=self.generation or None,
                ) from None
        else:
            raise TypeError("geometry representation must be an exact enum, string, or None")

        current = self._refresh_current("geometry")
        scoped_catalog, _ = _filter_geometry(current, query)
        entry = next((item for item in scoped_catalog.entries if item.geometry_id == geometry_id), None)
        if entry is None:
            raise SceneGeometryError(
                SceneGeometryErrorCode.GEOMETRY_NOT_FOUND,
                "requested geometry is absent from the scoped catalog",
                run_id=self.run_id,
                generation=current.scene_state.generation,
            ) from None
        if requested is not None and requested is not entry.representation:
            raise SceneGeometryError(
                SceneGeometryErrorCode.REPRESENTATION_UNAVAILABLE,
                "requested geometry representation differs from the catalog",
                run_id=self.run_id,
                generation=current.scene_state.generation,
            ) from None
        if (
            entry.resource_id is None
            or entry.sha256 is None
            or entry.content_profile is None
            or entry.inline is not None
            or not self.geometry_capabilities.supports_content(entry.representation, entry.content_profile)
        ):
            raise SceneGeometryError(
                SceneGeometryErrorCode.REPRESENTATION_UNAVAILABLE,
                "requested geometry has no supported provider-stream resource",
                run_id=self.run_id,
                generation=current.scene_state.generation,
            ) from None

        api: Any = import_module("unirobosim.api")
        raw_resource: _RawPlanningResource | None = None
        try:
            raw_representation = api.PlanningGeometryRepresentation(entry.representation.value)
            raw_resource = self._raw.open_resource(
                geometry_id,
                raw_representation,
                generation=current.scene_state.generation,
                catalog_revision=current.geometry_catalog.catalog_revision,
                sha256=entry.sha256,
            )
            descriptor = _map_resource_descriptor(raw_resource, scoped_catalog)
            validate_geometry_resource_binding(scoped_catalog, descriptor, self.geometry_capabilities)

            digest = hashlib.sha256()
            offset = 0
            while offset < descriptor.byte_size:
                length = min(GEOMETRY_RESOURCE_READ_LIMIT_BYTES, descriptor.byte_size - offset)
                block = self._raw.read_resource(
                    raw_resource,
                    offset,
                    length,
                    generation=descriptor.generation,
                )
                if type(block) is not bytes or len(block) != length:
                    raise SceneGeometryError(
                        SceneGeometryErrorCode.GEOMETRY_HASH_MISMATCH,
                        "geometry resource digest verification returned an invalid span",
                        run_id=self.run_id,
                        generation=descriptor.generation,
                    ) from None
                digest.update(block)
                offset += length
            if digest.hexdigest() != descriptor.sha256:
                raise SceneGeometryError(
                    SceneGeometryErrorCode.GEOMETRY_HASH_MISMATCH,
                    "geometry resource bytes do not match the catalog digest",
                    run_id=self.run_id,
                    generation=descriptor.generation,
                ) from None

            resource = _ProviderStreamGeometryResource(
                descriptor=descriptor,
                raw=self._raw,
                resource=raw_resource,
                discard=self._discard_resource,
            )
            with self._condition:
                latest = self._current
                current_catalog = current.geometry_catalog
                valid = (
                    not self._closed
                    and self._failure is None
                    and latest is not None
                    and latest.geometry_catalog.run_id == current_catalog.run_id
                    and latest.geometry_catalog.plan_digest == current_catalog.plan_digest
                    and latest.geometry_catalog.generation == current_catalog.generation
                    and latest.geometry_catalog.catalog_revision == current_catalog.catalog_revision
                    and latest.geometry_catalog.geometry_revision == current_catalog.geometry_revision
                    and latest.geometry_catalog.content_sha256 == current_catalog.content_sha256
                )
                if valid:
                    self._resources.add(resource)
            if not valid:
                resource.close()
                raise SceneGeometryError(
                    SceneGeometryErrorCode.PLANNING_INPUT_STALE,
                    "geometry catalog changed while the resource was resolved",
                    run_id=self.run_id,
                    generation=descriptor.generation,
                ) from None
            raw_resource = None
            return resource
        except SceneGeometryError:
            raise
        except _RawPlanningResourceError as error:
            public = _resource_error(error, self.run_id, current.scene_state.generation)
            _scrub(error)
            raise public from None
        except BaseException as error:
            _scrub(error)
            raise SceneGeometryError(
                SceneGeometryErrorCode.REPRESENTATION_UNAVAILABLE,
                "geometry resource metadata cannot be represented by the public contract",
                run_id=self.run_id,
                generation=current.scene_state.generation,
            ) from None
        finally:
            if raw_resource is not None:
                try:
                    self._raw.close_resource(
                        raw_resource,
                        generation=current.scene_state.generation,
                    )
                except BaseException as error:
                    _scrub(error)

    def _prime(self) -> None:
        try:
            publication = self._raw.snapshot()
            mapped = _map_planning_snapshot(
                publication,
                self._plan,
                self._planning_frame_intents,
            )
            self._install_mapped(mapped)
        except BaseException as error:
            _scrub(error)
            self.close()
            raise RuntimeError("planning publication could not be mapped") from None

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._closed and not self._subscriptions:
                    self._condition.wait()
                if self._closed:
                    return
            subscription: _RawSubscription | None = None
            try:
                subscription = self._raw.subscribe(capacity=_MAPPER_SUBSCRIPTION_CAPACITY)
                with self._condition:
                    if self._closed:
                        subscription.close()
                        return
                    self._subscription = subscription
                    self._condition.notify_all()
                while True:
                    with self._condition:
                        if self._closed:
                            return
                        if not self._subscriptions:
                            break
                    try:
                        update = subscription.next(timeout=0.1)
                    except TimeoutError:
                        continue
                    except _RawPlanningSubscriptionClosedError:
                        break
                    if type(update) is not _RawPlanningUpdate:
                        raise RuntimeError("raw planning subscription returned an invalid update")
                    if update.resync_required or update.terminal or update.publication is None:
                        self._invalidate_for_resync()
                        break
                    mapped = _map_planning_snapshot(
                        update.publication,
                        self._plan,
                        self._planning_frame_intents,
                    )
                    self._install_mapped(mapped)
            except _RawPlanningUnavailableError as error:
                _scrub(error)
                if self._raw.closed:
                    self._fail_worker()
                    return
            except BaseException as error:
                _scrub(error)
                self._fail_worker()
                return
            finally:
                if subscription is not None:
                    try:
                        subscription.close()
                    except BaseException as error:
                        _scrub(error)
                with self._condition:
                    if self._subscription is subscription:
                        self._subscription = None
                    self._condition.notify_all()
            with self._condition:
                if self._closed:
                    return
            time.sleep(_MAPPER_RESUBSCRIBE_SECONDS)

    def _refresh_current(self, service: str) -> _MappedPlanningComposite:
        with self._condition:
            if self._closed or self._failure is not None:
                return self._require_current(service)
        try:
            publication = self._raw.capture()
            with self._condition:
                current = self._current
                if (
                    current is not None
                    and current.scene_state.generation == publication.generation
                    and current.scene_state.sequence == publication.sequence
                    and not self._closed
                    and self._failure is None
                ):
                    return current
            mapped = _map_planning_snapshot(
                publication,
                self._plan,
                self._planning_frame_intents,
            )
        except BaseException as error:
            _scrub(error)
            raise RuntimeError("planning publication could not be refreshed") from None
        return self._install_mapped(mapped)

    def _install_mapped(self, mapped: _MappedPlanningComposite) -> _MappedPlanningComposite:
        subscriptions_to_revoke: tuple[_MappedSubscription[Any], ...] = ()
        resources_to_revoke: tuple[_ProviderStreamGeometryResource, ...] = ()
        with self._condition:
            if self._closed or self._failure is not None:
                return self._require_current("planning.capture")
            previous = self._current
            next_stamp = (mapped.scene_state.generation, mapped.scene_state.sequence)
            if previous is not None:
                previous_stamp = (previous.scene_state.generation, previous.scene_state.sequence)
                if next_stamp < previous_stamp:
                    return previous
                if next_stamp == previous_stamp:
                    return previous
                if mapped.scene_state.generation != previous.scene_state.generation:
                    subscriptions_to_revoke = tuple(self._subscriptions)
                    resources_to_revoke = tuple(self._resources)
                    self._subscriptions.clear()
                    self._resources.clear()
                    self._history.clear()
            self._current = mapped
            self._history.append(mapped)
            scoped_subscriptions = tuple(self._subscriptions)
            self._condition.notify_all()
        for subscription in subscriptions_to_revoke:
            subscription._terminate_resync()
        for resource in resources_to_revoke:
            resource._revoke()
        for subscription in scoped_subscriptions:
            subscription._offer(mapped)
        return mapped

    def _invalidate_for_resync(self) -> None:
        with self._condition:
            subscriptions = tuple(self._subscriptions)
            resources = tuple(self._resources)
            self._subscriptions.clear()
            self._resources.clear()
            self._current = None
            self._history.clear()
            self._condition.notify_all()
        for subscription in subscriptions:
            subscription._terminate_resync()
        for resource in resources:
            resource._revoke()

    def _fail_worker(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._failure = RuntimeError("planning mapper worker failed")
            subscriptions = tuple(self._subscriptions)
            resources = tuple(self._resources)
            self._subscriptions.clear()
            self._resources.clear()
            self._current = None
            self._history.clear()
            self._condition.notify_all()
        for subscription in subscriptions:
            subscription._terminate_resync()
        for resource in resources:
            resource._revoke()

    def _require_current(self, service: str) -> _MappedPlanningComposite:
        with self._condition:
            current = self._current
            closed = self._closed
            failed = self._failure is not None
        raw_generation = self._raw.generation
        if current is not None and current.scene_state.generation == raw_generation and not closed and not failed:
            return current
        if service == "frame":
            raise FrameQueryError(
                FrameQueryErrorCode.SERVICE_REVOKED,
                "planning frame provider is unavailable",
                run_id=self.run_id,
                generation=self.generation or None,
            ) from None
        if service == "geometry":
            raise SceneGeometryError(
                SceneGeometryErrorCode.SERVICE_REVOKED,
                "planning geometry provider is unavailable",
                run_id=self.run_id,
                generation=self.generation or None,
            ) from None
        raise SceneQueryError(
            SceneQueryErrorCode.SERVICE_REVOKED,
            "planning scene provider is unavailable",
            run_id=self.run_id,
            generation=self.generation or None,
        ) from None


def create_planning_read_provider(plan: ExecutionPlan, raw_root: object) -> ApplicationPlanningReadProvider:
    """Create and synchronously prime the demanded application mapper."""

    return ApplicationPlanningReadProvider(plan, cast(_RawRoot, raw_root))


def _validate_raw_root(raw_root: _RawRoot, plan: ExecutionPlan) -> None:
    try:
        run_id = raw_root.run_id
        plan_digest = raw_root.plan_digest
        generation = raw_root.generation
        closed = raw_root.closed
        snapshot = raw_root.snapshot
        capture = raw_root.capture
        subscribe = raw_root.subscribe
        open_resource = raw_root.open_resource
        read_resource = raw_root.read_resource
        close_resource = raw_root.close_resource
    except BaseException as error:
        _scrub(error)
        raise TypeError("runtime bundle planning_raw does not expose the private detached root") from None
    if type(run_id) is not str or not run_id:
        raise TypeError("planning_raw run_id must be an exact non-empty string")
    if type(plan_digest) is not str or plan_digest != plan.digest:
        raise ValueError("planning_raw plan_digest does not match the locked ExecutionPlan")
    if type(generation) is not int or generation <= 0:
        raise ValueError("planning_raw generation must be prepared before mapping")
    if type(closed) is not bool or closed:
        raise ValueError("planning_raw must be open after runtime prepare")
    if not all(callable(item) for item in (snapshot, capture, subscribe, open_resource, read_resource, close_resource)):
        raise TypeError("runtime bundle planning_raw does not expose the private detached root")


def _map_planning_snapshot(
    raw: _RawPlanningSnapshot,
    plan: ExecutionPlan,
    planning_frame_intents: MappingProxyType[tuple[str, str], _LockedPlanningFrameIntent],
) -> _MappedPlanningComposite:
    api: Any = import_module("unirobosim.api")
    if type(raw) is not _RawPlanningSnapshot:
        raise RuntimeError("raw planning publication has an invalid type")
    catalog = cast(Any, raw.catalog)
    state = cast(Any, raw.state)
    if type(catalog) is not api.PlanningSceneCatalog or type(state) is not api.PlanningSceneState:
        raise RuntimeError("raw planning publication does not carry exact Uni values")
    state.validate_against(catalog)
    if (
        raw.plan_digest != plan.digest
        or raw.provider_id != catalog.provider_id
        or raw.provider_id != state.provider_id
        or raw.world_id != catalog.world_id
        or raw.world_id != state.world_id
        or raw.environment_index != catalog.environment_index
        or raw.environment_index != state.environment_index
        or raw.generation != catalog.generation
        or raw.generation != state.generation
        or raw.sim_tick != state.tick.step_index
        or raw.sim_time_s != state.tick.sim_time_seconds
        or raw.sequence != state.sequence
        or raw.catalog_revision != catalog.catalog_revision
        or raw.catalog_revision != state.catalog_revision
        or raw.catalog_content_sha256 != catalog.content_sha256
        or raw.catalog_content_sha256 != state.catalog_content_sha256
        or raw.world_revision != state.world_revision
        or raw.geometry_revision != catalog.geometry_revision
        or raw.geometry_revision != state.geometry_revision
        or raw.transform_revision != state.transform_revision
        or raw.attachment_revision != state.attachment_revision
    ):
        raise RuntimeError("raw planning publication envelope does not close")

    entity_ids: dict[str, str] = {}
    plan_entities: dict[str, FrozenDict[str, object]] = {}
    for item in catalog.entities:
        if item.entity_id == api.PLANNING_SYSTEM_ENTITY_ID:
            entity_ids[item.entity_id] = SIMULATOR_EFFECTIVE_ENTITY_ID
            continue
        logical_id, entity = _match_plan_entity(item, plan)
        entity_ids[item.entity_id] = logical_id
        plan_entities[item.entity_id] = entity
    if len(set(entity_ids.values())) != len(entity_ids):
        raise RuntimeError("raw planning entities do not map one-to-one to FastSim entities")
    declared_entities = {entity_id for entity_id, _ in planning_frame_intents}
    if declared_entities - set(entity_ids.values()):
        raise RuntimeError("locked planning frame owner entity is missing from the demanded catalog")

    entities = tuple(
        sorted(
            (_map_entity(api, item, entity_ids, plan_entities) for item in catalog.entities),
            key=lambda item: item.entity_id,
        )
    )
    links = tuple(
        sorted(
            (
                LinkDescriptor(
                    item.link_id,
                    entity_ids[item.entity_id],
                    item.authored_name,
                    item.frame_id,
                    item.parent_link_id,
                    item.geometry_ids,
                )
                for item in catalog.links
            ),
            key=lambda item: item.link_id,
        )
    )
    raw_joint_by_id = {item.joint_id: item for item in catalog.joints}
    articulations = tuple(
        sorted(
            (
                ArticulationDescriptor(
                    entity_ids[entity.entity_id],
                    tuple(_map_joint(raw_joint_by_id[joint_id]) for joint_id in entity.joint_ids),
                )
                for entity in catalog.entities
                if entity.joint_ids
            ),
            key=lambda item: item.entity_id,
        )
    )
    raw_links = {item.link_id: item for item in catalog.links}
    named_counts: dict[tuple[str, str], int] = {}
    mapped_frames: list[FrameDescriptor] = []
    for item in catalog.frames:
        mapped = _map_frame(api, item, entity_ids, raw_links, planning_frame_intents)
        mapped_frames.append(mapped)
        if item.kind is api.PlanningFrameKind.NAMED:
            if item.owner_entity_id is None or type(item.name) is not str:
                raise RuntimeError("raw named planning frame has no exact owner and name")
            key = (entity_ids[item.owner_entity_id], item.name)
            named_counts[key] = named_counts.get(key, 0) + 1
    _validate_named_frame_closure(named_counts, planning_frame_intents)
    frames = tuple(sorted(mapped_frames, key=lambda item: item.frame_id))
    collision_filters = _collision_filter_table(catalog.geometries)
    geometry_entries = tuple(
        sorted(
            (_map_geometry(api, item, entity_ids, collision_filters) for item in catalog.geometries),
            key=lambda item: item.geometry_id,
        )
    )
    catalog_sha256 = content_digest(
        {
            "schema": _PROJECTION_SCHEMA,
            "plan_digest": plan.digest,
            "unirobosim_catalog_sha256": raw.catalog_content_sha256,
            "entity_id_map": tuple(sorted(entity_ids.items())),
        }
    )
    scene_catalog = SceneCatalogSnapshot(
        raw.run_id,
        plan.digest,
        raw.generation,
        raw.catalog_revision,
        catalog_sha256,
        entities,
        links,
        articulations,
    )
    frame_catalog = FrameCatalogSnapshot(
        raw.run_id,
        plan.digest,
        raw.generation,
        raw.catalog_revision,
        catalog_sha256,
        frames,
    )
    geometry_catalog = GeometryCatalogSnapshot(
        raw.run_id,
        plan.digest,
        raw.generation,
        raw.world_revision,
        raw.catalog_revision,
        raw.geometry_revision,
        catalog_sha256,
        geometry_entries,
    )

    captured_ns = time.monotonic_ns()
    world_frame_id = state.world_frame_id
    scene_state = SceneStateSnapshot(
        raw.run_id,
        raw.generation,
        raw.sim_tick,
        raw.sim_time_s,
        raw.sequence,
        captured_ns,
        raw.world_revision,
        raw.catalog_revision,
        catalog_sha256,
        raw.attachment_revision,
        tuple(
            sorted(
                (
                    EntityState(
                        entity_ids[item.entity_id],
                        _map_pose(item.pose, world_frame_id),
                        _map_twist(item.twist, world_frame_id),
                    )
                    for item in state.entities
                ),
                key=lambda item: item.entity_id,
            )
        ),
        tuple(
            sorted(
                (
                    LinkState(
                        item.link_id,
                        _map_pose(item.pose, world_frame_id),
                        _map_twist(item.twist, world_frame_id),
                    )
                    for item in state.links
                ),
                key=lambda item: item.link_id,
            )
        ),
        tuple(
            sorted(
                (
                    ArticulationState(
                        entity_ids[item.entity_id],
                        item.joint_ids,
                        item.positions,
                        item.velocities,
                        item.position_units,
                        tuple("m/s" if unit == "m" else "rad/s" for unit in item.position_units),
                    )
                    for item in state.articulations
                ),
                key=lambda item: item.entity_id,
            )
        ),
        tuple(
            sorted(
                (_map_scene_attachment(item, entity_ids) for item in state.attachments),
                key=lambda item: item.attachment_id,
            )
        ),
    )
    validate_scene_state_against(scene_catalog, scene_state)

    frame_world_poses = {item.frame_id: _map_pose(item.world_pose, world_frame_id) for item in state.frames}
    frame_transforms = tuple(
        TransformStamped(
            raw.run_id,
            raw.generation,
            raw.sim_tick,
            raw.sim_time_s,
            raw.sequence,
            captured_ns,
            raw.world_revision,
            raw.catalog_revision,
            catalog_sha256,
            raw.transform_revision,
            world_frame_id,
            frame.frame_id,
            frame_world_poses[frame.frame_id],
        )
        for frame in frame_catalog.frames
    )
    geometry_transforms = GeometryTransformSnapshot(
        raw.run_id,
        raw.generation,
        raw.sim_tick,
        raw.sim_time_s,
        raw.sequence,
        captured_ns,
        raw.world_revision,
        raw.catalog_revision,
        raw.geometry_revision,
        catalog_sha256,
        raw.transform_revision,
        raw.attachment_revision,
        world_frame_id,
        tuple(
            sorted(
                (
                    GeometryTransform(item.geometry_id, _map_pose(item.world_pose, world_frame_id))
                    for item in state.geometry_transforms
                ),
                key=lambda item: item.geometry_id,
            )
        ),
        tuple(
            sorted(
                (_map_geometry_attachment(item, entity_ids) for item in state.attachments),
                key=lambda item: item.attachment_id,
            )
        ),
    )
    validate_geometry_projection(
        scene_catalog,
        scene_state,
        frame_catalog,
        geometry_catalog,
        geometry_transforms,
        frame_transforms=frame_transforms,
    )
    return _MappedPlanningComposite(
        raw.provider_id,
        raw.world_id,
        raw.environment_index,
        scene_catalog,
        scene_state,
        frame_catalog,
        frame_transforms,
        geometry_catalog,
        geometry_transforms,
        world_frame_id,
        MappingProxyType(frame_world_poses),
    )


def _match_plan_entity(item: Any, plan: ExecutionPlan) -> tuple[str, FrozenDict[str, object]]:
    candidates: list[str] = []
    if item.entity_id in plan.entities:
        candidates.append(item.entity_id)
    normalized_path = item.path.strip("/").replace("/", ".")
    if normalized_path in plan.entities and normalized_path not in candidates:
        candidates.append(normalized_path)
    tail = item.path.rsplit("/", maxsplit=1)[-1]
    tail_candidates = tuple(
        entity_id
        for entity_id, raw_entity in plan.entities.items()
        if entity_id.rsplit(".", maxsplit=1)[-1] == tail and _kind_compatible(item.kind.value, raw_entity)
    )
    for candidate in tail_candidates:
        if candidate not in candidates:
            candidates.append(candidate)
    if len(candidates) != 1:
        raise RuntimeError("raw planning entity path does not map uniquely to the locked Plan")
    entity = plan.entities[candidates[0]]
    if type(entity) is not FrozenDict:
        raise RuntimeError("locked Plan entity is not immutable")
    if not _kind_compatible(item.kind.value, entity):
        raise RuntimeError("raw planning entity kind differs from the locked Plan")
    return candidates[0], cast(FrozenDict[str, object], entity)


def _kind_compatible(raw_kind: str, entity: object) -> bool:
    if type(entity) is not FrozenDict:
        return False
    kind = cast(FrozenDict[str, object], entity).get("kind")
    if type(kind) is not str:
        return False
    if raw_kind == "robot":
        return kind == "robot"
    if raw_kind == "articulation":
        return kind == "articulation"
    if raw_kind == "rigid_object":
        return kind == "object"
    if raw_kind == "other":
        return kind == "environment"
    return False


def _map_entity(
    api: Any,
    item: Any,
    entity_ids: dict[str, str],
    plan_entities: dict[str, FrozenDict[str, object]],
) -> EntityDescriptor:
    mapped_id = entity_ids[item.entity_id]
    if item.entity_id == api.PLANNING_SYSTEM_ENTITY_ID:
        return EntityDescriptor(
            mapped_id,
            "__simulator_effective__",
            SIMULATOR_EFFECTIVE_ENTITY_KIND,
            True,
            SIMULATOR_EFFECTIVE_COMPONENT_IDENTITY,
            SIMULATOR_EFFECTIVE_COMPONENT_VERSION,
            item.link_ids,
            item.frame_ids,
            item.geometry_ids,
            (),
        )
    entity = plan_entities[item.entity_id]
    component = entity.get("component")
    if type(component) is not FrozenDict:
        raise RuntimeError("locked Plan entity component identity is unavailable")
    identity = component.get("identity")
    version = component.get("version")
    kind = entity.get("kind")
    if type(identity) is not str or type(version) is not str or type(kind) is not str:
        raise RuntimeError("locked Plan entity identity is invalid")
    groups: tuple[str, ...] = ()
    semantics = entity.get("semantics")
    if type(semantics) is FrozenDict:
        raw_groups = semantics.get("groups")
        if type(raw_groups) is FrozenDict:
            groups = tuple(sorted(group for group in raw_groups if type(group) is str))
    return EntityDescriptor(
        mapped_id,
        item.path.rsplit("/", maxsplit=1)[-1],
        kind,
        item.enabled,
        identity,
        version,
        item.link_ids,
        item.frame_ids,
        item.geometry_ids,
        groups,
    )


def _map_joint(item: Any) -> JointDescriptor:
    return JointDescriptor(
        item.joint_id,
        item.authored_name,
        item.parent_link_id,
        item.child_link_id,
        item.joint_type.value,
        item.axis_frame_id,
        item.axis_xyz,
        item.position_unit,
        item.lower,
        item.upper,
        item.max_velocity,
        item.max_effort,
    )


def _map_frame(
    api: Any,
    item: Any,
    entity_ids: dict[str, str],
    raw_links: dict[str, Any],
    planning_frame_intents: MappingProxyType[tuple[str, str], _LockedPlanningFrameIntent],
) -> FrameDescriptor:
    kinds = {
        api.PlanningFrameKind.WORLD: FrameKind.WORLD,
        api.PlanningFrameKind.ENTITY: FrameKind.BASE,
        api.PlanningFrameKind.LINK: FrameKind.LINK,
        api.PlanningFrameKind.JOINT: FrameKind.JOINT,
    }
    if item.kind is api.PlanningFrameKind.NAMED:
        if item.owner_entity_id is None or item.owner_entity_id not in entity_ids or type(item.name) is not str:
            raise RuntimeError("raw named planning frame has no exact locked owner and name")
        intent = planning_frame_intents.get((entity_ids[item.owner_entity_id], item.name))
        if intent is None:
            raise RuntimeError("raw named planning frame is not declared by its locked Plan entity")
        if intent.owner_link_name is None:
            if item.owner_link_id is not None:
                raise RuntimeError("raw named planning frame has an unexpected link owner")
        else:
            owner_candidates = tuple(
                link
                for link in raw_links.values()
                if link.entity_id == item.owner_entity_id and link.authored_name == intent.owner_link_name
            )
            if len(owner_candidates) != 1 or item.owner_link_id != owner_candidates[0].link_id:
                raise RuntimeError("raw named planning frame owner differs from the locked Plan declaration")
        mapped_kind = intent.kind
    else:
        mapped_kind_candidate = kinds.get(item.kind)
        if mapped_kind_candidate is None:
            raise RuntimeError("raw planning frame kind cannot be mapped")
        mapped_kind = mapped_kind_candidate
    owner = None if item.owner_entity_id is None else entity_ids[item.owner_entity_id]
    return FrameDescriptor(
        item.frame_id,
        mapped_kind,
        item.parent_frame_id,
        owner,
        item.owner_link_id,
        item.name,
    )


def _validate_named_frame_closure(
    named_counts: dict[tuple[str, str], int],
    planning_frame_intents: MappingProxyType[tuple[str, str], _LockedPlanningFrameIntent],
) -> None:
    if set(named_counts) != set(planning_frame_intents) or any(count != 1 for count in named_counts.values()):
        raise RuntimeError("raw named planning frames do not close exactly to locked Plan declarations")


def _locked_planning_frame_intents(
    plan: ExecutionPlan,
) -> MappingProxyType[tuple[str, str], _LockedPlanningFrameIntent]:
    result: dict[tuple[str, str], _LockedPlanningFrameIntent] = {}
    for entity_id, raw_entity in plan.entities.items():
        if type(raw_entity) is not FrozenDict:
            raise RuntimeError("locked Plan entity is not immutable")
        enabled = raw_entity.get("enabled", True)
        if type(enabled) is not bool:
            raise RuntimeError("locked Plan entity enabled state is invalid")
        if not enabled:
            continue
        semantics = raw_entity.get("semantics")
        if type(semantics) is not FrozenDict:
            raise RuntimeError("locked Plan entity semantics are not immutable")
        if "planning_frames" not in semantics:
            continue
        planning_frames = semantics["planning_frames"]
        if type(planning_frames) is not FrozenDict or set(planning_frames) != {"entries", "schema"}:
            raise RuntimeError("locked Plan planning_frames has an invalid shape")
        if planning_frames["schema"] != _PLANNING_FRAMES_SCHEMA:
            raise RuntimeError("locked Plan planning_frames schema is unsupported")
        entries = planning_frames["entries"]
        if type(entries) is not FrozenDict or len(entries) > _MAX_PLANNING_FRAME_ENTRIES:
            raise RuntimeError("locked Plan planning_frames entries are invalid")
        links = _locked_planning_names(semantics.get("links"), "links")
        joints = _locked_planning_names(semantics.get("joints"), "joints")
        for name, raw_entry in entries.items():
            if not _locked_planning_text(name, identifier=True):
                raise RuntimeError("locked Plan planning frame name is invalid")
            if type(raw_entry) is not FrozenDict or set(raw_entry) != {"kind", "owner_link", "source"}:
                raise RuntimeError("locked Plan planning frame entry has an invalid shape")
            kind = raw_entry["kind"]
            if type(kind) is not str or kind not in _PLANNING_FRAME_KIND_MAP:
                raise RuntimeError("locked Plan planning frame kind is unsupported")
            owner = raw_entry["owner_link"]
            if owner is not None and (not _locked_planning_text(owner) or owner not in links):
                raise RuntimeError("locked Plan planning frame owner link is invalid")
            source = raw_entry["source"]
            if type(source) is not FrozenDict or set(source) != {"kind", "name"}:
                raise RuntimeError("locked Plan planning frame source has an invalid shape")
            source_kind = source["kind"]
            source_name = source["name"]
            if type(source_kind) is not str or source_kind not in _PLANNING_FRAME_SOURCE_KINDS:
                raise RuntimeError("locked Plan planning frame source kind is unsupported")
            if not _locked_planning_text(source_name):
                raise RuntimeError("locked Plan planning frame source name is invalid")
            if source_kind == "link" and source_name not in links:
                raise RuntimeError("locked Plan planning frame source link is unknown")
            if source_kind == "joint" and source_name not in joints:
                raise RuntimeError("locked Plan planning frame source joint is unknown")
            key = (entity_id, name)
            if key in result:
                raise RuntimeError("locked Plan planning frame declaration is duplicated")
            result[key] = _LockedPlanningFrameIntent(_PLANNING_FRAME_KIND_MAP[kind], owner)
    return MappingProxyType(result)


def _locked_planning_names(value: object, label: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if (
        type(value) is not tuple
        or len(value) > _MAX_PLANNING_FRAME_ENTRIES
        or any(not _locked_planning_text(item) for item in value)
        or len(set(value)) != len(value)
    ):
        raise RuntimeError(f"locked Plan planning frame {label} are invalid")
    return cast(tuple[str, ...], value)


def _locked_planning_text(value: object, *, identifier: bool = False) -> bool:
    if type(value) is not str or not value or "\x00" in value or len(value) > _MAX_PLANNING_FRAME_TEXT_CODEPOINTS:
        return False
    if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
        return False
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    byte_limit = _MAX_PLANNING_FRAME_NAME_BYTES if identifier else _MAX_PLANNING_FRAME_TEXT_BYTES
    return len(encoded) <= byte_limit and (not identifier or _PLANNING_FRAME_NAME_RE.fullmatch(value) is not None)


def _map_geometry(
    api: Any,
    item: Any,
    entity_ids: dict[str, str],
    collision_filters: dict[tuple[int, int], CollisionFilterMetadata],
) -> GeometryCatalogEntry:
    inline: InlineBox | InlineSphere | InlineCapsule | InlineCylinder | InlineHalfspace | InlineCompound | None = None
    if type(item.inline) is api.PlanningHalfspaceGeometry:
        inline = InlineHalfspace()
    elif type(item.inline) is api.PlanningPrimitiveGeometry:
        inline = _map_primitive(item.inline)
    elif type(item.inline) is api.PlanningCompoundGeometry:
        inline = InlineCompound(
            tuple(
                InlineCompoundPart(
                    part.part_id,
                    GeometryLocalPose(part.local_pose.position_m, part.local_pose.orientation_xyzw),
                    (1.0, 1.0, 1.0),
                    _map_primitive(part.primitive),
                )
                for part in item.inline.parts
            )
        )
    profile = None if item.content_profile is None else _map_content_profile(item.content_profile.value)
    return GeometryCatalogEntry(
        geometry_id=item.geometry_id,
        entity_id=entity_ids[item.owner_entity_id],
        link_id=item.owner_link_id,
        purpose=GeometryPurpose(item.purpose.value),
        representation=GeometryRepresentation(item.representation.value),
        local_pose=Pose(
            item.parent_frame_id,
            item.parent_frame_T_geometry.position_m,
            item.parent_frame_T_geometry.orientation_xyzw,
        ),
        scale_xyz=item.scale,
        motion_class=GeometryMotionClass(item.motion_class.value),
        collision_filter=collision_filters[(item.collision_group, item.collision_mask)],
        provenance_sha256=item.provenance_sha256,
        resource_id=item.resource_id,
        sha256=item.sha256,
        content_profile=profile,
        inline=inline,
    )


def _collision_filter_table(items: tuple[Any, ...]) -> dict[tuple[int, int], CollisionFilterMetadata]:
    pairs = tuple(sorted({(item.collision_group, item.collision_mask) for item in items}))
    layers = {pair: _collision_layer_id(pair) for pair in pairs}
    return {
        pair: CollisionFilterMetadata(
            layers[pair],
            tuple(sorted(layers[candidate] for candidate in pairs if _collision_pairs_interact(pair, candidate))),
        )
        for pair in pairs
    }


def _collision_layer_id(pair: tuple[int, int]) -> str:
    return "collision.layer." + cast(
        str,
        content_digest(
            {
                "schema": _COLLISION_LAYER_SCHEMA,
                "collision_group": pair[0],
                "collision_mask": pair[1],
            }
        ),
    )


def _collision_pairs_interact(left: tuple[int, int], right: tuple[int, int]) -> bool:
    return bool(left[0] & right[1]) and bool(right[0] & left[1])


def _map_primitive(item: Any) -> InlineBox | InlineSphere | InlineCapsule | InlineCylinder:
    representation = item.representation.value
    dimensions = item.dimensions_m
    if representation == "box":
        return InlineBox(dimensions)
    if representation == "sphere":
        return InlineSphere(dimensions[0])
    if representation == "capsule":
        return InlineCapsule(dimensions[0], dimensions[1], GeometryAxis.Z)
    if representation == "cylinder":
        return InlineCylinder(dimensions[0], dimensions[1], GeometryAxis.Z)
    raise RuntimeError("raw planning primitive representation cannot be mapped")


def _map_content_profile(value: str) -> GeometryContentProfile:
    mapping = {
        "mesh.triangles-raw-le/v1": GeometryContentProfile.MESH_RAW_LE_V1,
        "grid.sdf-negative-inside-metres-raw-le/v1": GeometryContentProfile.SDF_DENSE_RAW_LE_V1,
        "grid.occupancy-u8-zero-free-one-occupied/v1": GeometryContentProfile.VOXEL_DENSE_RAW_LE_V1,
        "grid.heightfield-positive-z-offset-metres-raw-le/v1": GeometryContentProfile.HEIGHTFIELD_DENSE_RAW_LE_V1,
    }
    try:
        return mapping[value]
    except KeyError:
        raise RuntimeError("raw planning resource content profile cannot be mapped") from None


def _map_pose(item: Any, world_frame_id: str) -> Pose:
    if item.frame_id != world_frame_id:
        raise RuntimeError("raw planning world pose uses a non-world frame")
    return Pose(world_frame_id, item.position_m, item.orientation_xyzw)


def _map_twist(item: Any, world_frame_id: str) -> Twist:
    if item.frame_id != world_frame_id:
        raise RuntimeError("raw planning world twist uses a non-world frame")
    return Twist(world_frame_id, item.linear_m_s, item.angular_rad_s)


def _map_scene_attachment(item: Any, entity_ids: dict[str, str]) -> AttachmentState:
    return AttachmentState(
        item.attachment_id,
        entity_ids[item.parent_entity_id],
        entity_ids[item.child_entity_id],
        item.parent_frame_id,
        item.child_frame_id,
        Pose(item.parent_frame_id, item.parent_T_child.position_m, item.parent_T_child.orientation_xyzw),
        item.geometry_ids,
        item.parent_link_id,
        item.child_link_id,
    )


def _map_geometry_attachment(item: Any, entity_ids: dict[str, str]) -> GeometryAttachmentRecord:
    return GeometryAttachmentRecord(
        item.attachment_id,
        entity_ids[item.parent_entity_id],
        entity_ids[item.child_entity_id],
        item.parent_frame_id,
        item.child_frame_id,
        Pose(item.parent_frame_id, item.parent_T_child.position_m, item.parent_T_child.orientation_xyzw),
        item.geometry_ids,
        item.parent_link_id,
        item.child_link_id,
    )


def _filter_scene(
    catalog: SceneCatalogSnapshot,
    state: SceneStateSnapshot,
    query: SceneQuery | None,
) -> tuple[SceneCatalogSnapshot, SceneStateSnapshot]:
    if query is None:
        return catalog, state
    if type(query) is not SceneQuery:
        raise TypeError("scene query must be an exact SceneQuery or None")
    entity_by_id = {item.entity_id: item for item in catalog.entities}
    link_by_id = {item.link_id: item for item in catalog.links}
    missing_entities = set(query.entity_ids) - set(entity_by_id)
    missing_links = set(query.link_ids) - set(link_by_id)
    if missing_entities or missing_links:
        raise SceneQueryError(
            SceneQueryErrorCode.ENTITY_NOT_FOUND,
            "scene query references an unknown entity or link",
            run_id=catalog.run_id,
            generation=catalog.generation,
        ) from None

    selected_entity_ids = set(query.entity_ids or tuple(entity_by_id))
    if query.kinds:
        selected_entity_ids.intersection_update(item.entity_id for item in catalog.entities if item.kind in query.kinds)
    if query.enabled is not None:
        selected_entity_ids.intersection_update(
            item.entity_id for item in catalog.entities if item.enabled is query.enabled
        )

    if query.link_ids:
        selected_link_ids = {
            link_id for link_id in query.link_ids if link_by_id[link_id].entity_id in selected_entity_ids
        }
        pending = list(selected_link_ids)
        while pending:
            parent = link_by_id[pending.pop()].parent_link_id
            if parent is not None and parent not in selected_link_ids:
                selected_link_ids.add(parent)
                pending.append(parent)
        selected_entity_ids.intersection_update(link_by_id[item].entity_id for item in selected_link_ids)
    else:
        selected_link_ids = {item.link_id for item in catalog.links if item.entity_id in selected_entity_ids}

    articulation_by_id = {item.entity_id: item for item in catalog.articulations}
    selected_articulations: list[ArticulationDescriptor] = []
    selected_articulation_states: list[ArticulationState] = []
    state_by_articulation = {item.entity_id: item for item in state.articulation_states}
    selected_entities: list[EntityDescriptor] = []
    for entity_id in sorted(selected_entity_ids):
        entity = entity_by_id[entity_id]
        link_ids = tuple(item for item in entity.link_ids if item in selected_link_ids)
        articulation = articulation_by_id.get(entity_id)
        joints: tuple[JointDescriptor, ...] = ()
        if articulation is not None:
            joints = tuple(
                joint
                for joint in articulation.joints
                if joint.parent_link_id in selected_link_ids and joint.child_link_id in selected_link_ids
            )
            if joints:
                selected_articulation = ArticulationDescriptor(entity_id, joints)
                selected_articulations.append(selected_articulation)
                original_state = state_by_articulation[entity_id]
                indices = tuple(original_state.joint_ids.index(joint.joint_id) for joint in joints)
                selected_articulation_states.append(
                    ArticulationState(
                        entity_id,
                        tuple(original_state.joint_ids[index] for index in indices),
                        tuple(original_state.positions[index] for index in indices),
                        tuple(original_state.velocities[index] for index in indices),
                        tuple(original_state.position_units[index] for index in indices),
                        tuple(original_state.velocity_units[index] for index in indices),
                    )
                )
        if link_ids == entity.link_ids:
            frame_ids = entity.frame_ids
            geometry_ids = entity.geometry_ids
        else:
            selected_links = tuple(link_by_id[item] for item in link_ids)
            frame_ids = tuple(
                sorted({item.frame_id for item in selected_links} | {joint.axis_frame_id for joint in joints})
            )
            geometry_ids = tuple(sorted({geometry_id for item in selected_links for geometry_id in item.geometry_ids}))
        selected_entities.append(
            EntityDescriptor(
                entity.entity_id,
                entity.authored_name,
                entity.kind,
                entity.enabled,
                entity.component_identity,
                entity.component_version,
                link_ids,
                frame_ids,
                geometry_ids,
                entity.control_resource_groups,
            )
        )

    selected_links = tuple(item for item in catalog.links if item.link_id in selected_link_ids)
    selected_entity_id_set = frozenset(selected_entity_ids)
    selected_link_id_set = frozenset(selected_link_ids)
    geometry_by_entity = {item.entity_id: frozenset(item.geometry_ids) for item in selected_entities}
    attachments = tuple(
        item
        for item in state.attachments
        if item.parent_entity_id in selected_entity_id_set
        and item.child_entity_id in selected_entity_id_set
        and (item.parent_link_id is None or item.parent_link_id in selected_link_id_set)
        and (item.child_link_id is None or item.child_link_id in selected_link_id_set)
        and set(item.geometry_ids).issubset(geometry_by_entity.get(item.child_entity_id, frozenset()))
    )
    digest = _scoped_digest(
        "scene",
        catalog.content_sha256,
        query,
        tuple(item.entity_id for item in selected_entities),
        tuple(item.link_id for item in selected_links),
    )
    scoped_catalog = SceneCatalogSnapshot(
        catalog.run_id,
        catalog.plan_digest,
        catalog.generation,
        catalog.catalog_revision,
        digest,
        tuple(selected_entities),
        selected_links,
        tuple(selected_articulations),
    )
    entity_states = tuple(item for item in state.entity_states if item.entity_id in selected_entity_id_set)
    link_states = tuple(item for item in state.link_states if item.link_id in selected_link_id_set)
    scoped_state = SceneStateSnapshot(
        state.run_id,
        state.generation,
        state.sim_tick,
        state.sim_time_s,
        state.sequence,
        state.captured_monotonic_ns,
        state.world_revision,
        state.catalog_revision,
        digest,
        state.attachment_revision,
        entity_states,
        link_states,
        tuple(selected_articulation_states),
        attachments,
    )
    validate_scene_state_against(scoped_catalog, scoped_state)
    return scoped_catalog, scoped_state


def _filter_frames(catalog: FrameCatalogSnapshot, query: FrameQuery | None) -> FrameCatalogSnapshot:
    if query is None:
        return catalog
    if type(query) is not FrameQuery:
        raise TypeError("frame query must be an exact FrameQuery or None")
    frame_by_id = {item.frame_id: item for item in catalog.frames}
    owner_ids = {item.owner_entity_id for item in catalog.frames if item.owner_entity_id is not None}
    if set(query.frame_ids) - set(frame_by_id):
        raise FrameQueryError(
            FrameQueryErrorCode.FRAME_NOT_FOUND,
            "frame query references an unknown frame",
            run_id=catalog.run_id,
            generation=catalog.generation,
        ) from None
    if set(query.entity_ids) - owner_ids:
        raise FrameQueryError(
            FrameQueryErrorCode.ENTITY_NOT_FOUND,
            "frame query references an unknown entity",
            run_id=catalog.run_id,
            generation=catalog.generation,
        ) from None
    selected = set(query.frame_ids or tuple(frame_by_id))
    if query.entity_ids:
        selected.intersection_update(
            item.frame_id for item in catalog.frames if item.owner_entity_id in query.entity_ids
        )
    if query.kinds:
        selected.intersection_update(item.frame_id for item in catalog.frames if item.kind in query.kinds)
    pending = list(selected)
    while pending:
        parent = frame_by_id[pending.pop()].parent_frame_id
        if parent is not None and parent not in selected:
            selected.add(parent)
            pending.append(parent)
    world = next(item.frame_id for item in catalog.frames if item.kind is FrameKind.WORLD)
    selected.add(world)
    frames = tuple(item for item in catalog.frames if item.frame_id in selected)
    digest = _scoped_digest(
        "frame",
        catalog.content_sha256,
        query,
        tuple(item.frame_id for item in frames),
    )
    return FrameCatalogSnapshot(
        catalog.run_id,
        catalog.plan_digest,
        catalog.generation,
        catalog.catalog_revision,
        digest,
        frames,
    )


def _filter_geometry(
    current: _MappedPlanningComposite,
    query: GeometryQuery | None,
) -> tuple[GeometryCatalogSnapshot, GeometryTransformSnapshot]:
    catalog = current.geometry_catalog
    transforms = current.geometry_transforms
    if query is None:
        return catalog, transforms
    if type(query) is not GeometryQuery:
        raise TypeError("geometry query must be an exact GeometryQuery or None")
    known_entities = {item.entity_id for item in current.scene_catalog.entities}
    if set(query.entity_ids) - known_entities:
        raise SceneGeometryError(
            SceneGeometryErrorCode.ENTITY_NOT_FOUND,
            "geometry query references an unknown entity",
            run_id=catalog.run_id,
            generation=catalog.generation,
        ) from None
    entries = tuple(
        item
        for item in catalog.entries
        if (not query.entity_ids or item.entity_id in query.entity_ids)
        and (not query.motion_classes or item.motion_class in query.motion_classes)
        and (not query.collision_layers or item.collision_filter.layer in query.collision_layers)
        and (not query.purposes or item.purpose in query.purposes)
        and (not query.representations or item.representation in query.representations)
    )
    transform_by_id = {item.geometry_id: item for item in transforms.transforms}
    if query.aabb is not None:
        world_aabb = _aabb_in_world(query.aabb, current)
        entries = tuple(
            item
            for item in entries
            if _geometry_intersects_aabb(item, transform_by_id[item.geometry_id].world_pose, world_aabb)
        )
    selected_ids = frozenset(item.geometry_id for item in entries)
    selected_entities = frozenset(item.entity_id for item in entries)
    selected_transforms = tuple(item for item in transforms.transforms if item.geometry_id in selected_ids)
    attachments = tuple(
        item
        for item in transforms.attachments
        if set(item.geometry_ids).issubset(selected_ids)
        and item.parent_entity_id in selected_entities
        and item.child_entity_id in selected_entities
    )
    digest = _scoped_digest(
        "geometry",
        catalog.content_sha256,
        query,
        tuple(item.geometry_id for item in entries),
    )
    scoped_catalog = GeometryCatalogSnapshot(
        catalog.run_id,
        catalog.plan_digest,
        catalog.generation,
        catalog.world_revision,
        catalog.catalog_revision,
        catalog.geometry_revision,
        digest,
        entries,
    )
    scoped_transforms = GeometryTransformSnapshot(
        transforms.run_id,
        transforms.generation,
        transforms.sim_tick,
        transforms.sim_time_s,
        transforms.sequence,
        transforms.captured_monotonic_ns,
        transforms.world_revision,
        transforms.catalog_revision,
        transforms.geometry_revision,
        digest,
        transforms.transform_revision,
        transforms.attachment_revision,
        transforms.world_frame_id,
        selected_transforms,
        attachments,
    )
    return scoped_catalog, scoped_transforms


def _scoped_digest(service: str, parent: str, query: object, *identities: tuple[str, ...]) -> str:
    if isinstance(query, SceneQuery):
        query_value: object = {
            "entity_ids": query.entity_ids,
            "link_ids": query.link_ids,
            "kinds": query.kinds,
            "enabled": query.enabled,
        }
    elif isinstance(query, FrameQuery):
        query_value = {
            "frame_ids": query.frame_ids,
            "entity_ids": query.entity_ids,
            "kinds": tuple(item.value for item in query.kinds),
        }
    elif isinstance(query, GeometryQuery):
        query_value = {
            "entity_ids": query.entity_ids,
            "aabb": None
            if query.aabb is None
            else (
                query.aabb.frame_id,
                query.aabb.minimum_xyz_m,
                query.aabb.maximum_xyz_m,
            ),
            "motion_classes": tuple(item.value for item in query.motion_classes),
            "collision_layers": query.collision_layers,
            "purposes": tuple(item.value for item in query.purposes),
            "representations": tuple(item.value for item in query.representations),
        }
    else:
        raise TypeError("scoped planning digest requires an exact public query")
    query_digest = content_digest(
        {
            "schema": "fastsim-application-planning-scope-query/1",
            "service": service,
            "parent": parent,
            "query": query_value,
        }
    )
    return _stream_scoped_identity_digest(service, parent, query_digest, identities)


def _stream_scoped_identity_digest(
    service: str,
    parent: str,
    query_digest: str,
    identities: tuple[tuple[str, ...], ...],
) -> str:
    """Fold validated scoped IDs without the generic portable graph budget."""

    if type(service) is not str or type(parent) is not str or type(query_digest) is not str:
        raise TypeError("scoped planning digest metadata must use exact strings")
    if len(identities) > _SCOPED_DIGEST_MAX_GROUPS or any(type(group) is not tuple for group in identities):
        raise ValueError("scoped planning digest identity groups exceed their bounded contract")
    total = sum(len(group) for group in identities)
    if total > _SCOPED_DIGEST_MAX_IDENTIFIERS:
        raise ValueError("scoped planning digest identities exceed their bounded contract")
    try:
        query_digest_bytes = bytes.fromhex(query_digest)
    except ValueError:
        raise ValueError("scoped planning query digest must be a lowercase SHA-256 string") from None
    if len(query_digest_bytes) != hashlib.sha256().digest_size or query_digest != query_digest.lower():
        raise ValueError("scoped planning query digest must be a lowercase SHA-256 string")

    digest = hashlib.sha256()

    def emit(payload: bytes) -> None:
        digest.update(len(payload).to_bytes(8, "big"))
        digest.update(payload)

    emit(b"fastsim-application-planning-scope/2")
    emit(service.encode("utf-8", "strict"))
    emit(parent.encode("utf-8", "strict"))
    emit(query_digest_bytes)
    digest.update(len(identities).to_bytes(4, "big"))
    for group in identities:
        digest.update(len(group).to_bytes(8, "big"))
        for identifier in group:
            if type(identifier) is not str:
                raise TypeError("scoped planning digest identities must use exact strings")
            encoded = identifier.encode("utf-8", "strict")
            if not encoded or len(encoded) > _SCOPED_DIGEST_MAX_IDENTIFIER_BYTES:
                raise ValueError("scoped planning digest identity exceeds its bounded contract")
            emit(encoded)
    return digest.hexdigest()


def _scene_delta(
    previous: _MappedPlanningComposite,
    current: _MappedPlanningComposite,
    query: SceneQuery | None,
) -> SceneDelta | None:
    previous_catalog, previous_state = _filter_scene(previous.scene_catalog, previous.scene_state, query)
    current_catalog, current_state = _filter_scene(current.scene_catalog, current.scene_state, query)
    if previous_state.generation != current_state.generation:
        return cast(SceneDelta, _resync_delta("scene", previous))
    if current_state.sequence <= previous_state.sequence:
        return cast(SceneDelta, _resync_delta("scene", previous))
    if current_catalog.content_sha256 != previous_catalog.content_sha256:
        if current_catalog.catalog_revision <= previous_catalog.catalog_revision:
            return cast(SceneDelta, _resync_delta("scene", previous))
        previous_entities = {item.entity_id: item for item in previous_catalog.entities}
        current_entities = {item.entity_id: item for item in current_catalog.entities}
        previous_links = {item.link_id: item for item in previous_catalog.links}
        current_links = {item.link_id: item for item in current_catalog.links}
        previous_articulations = {item.entity_id: item for item in previous_catalog.articulations}
        current_articulations = {item.entity_id: item for item in current_catalog.articulations}
        if any(
            previous_table[key] != current_table[key]
            for previous_table, current_table in (
                (previous_entities, current_entities),
                (previous_links, current_links),
                (previous_articulations, current_articulations),
            )
            for key in set(previous_table).intersection(current_table)
        ):
            return cast(SceneDelta, _resync_delta("scene", previous))
        if current_state.attachment_revision != previous_state.attachment_revision:
            return cast(SceneDelta, _resync_delta("scene", previous))
        return SceneDelta(
            current_state.run_id,
            current_state.generation,
            current_state.sim_tick,
            current_state.sim_time_s,
            current_state.sequence,
            current_state.captured_monotonic_ns,
            previous_state.sequence,
            previous_state.world_revision,
            current_state.world_revision,
            previous_catalog.catalog_revision,
            current_catalog.catalog_revision,
            previous_catalog.content_sha256,
            current_catalog.content_sha256,
            previous_state.attachment_revision,
            current_state.attachment_revision,
            SceneDeltaKind.STRUCTURAL,
            tuple(current_entities[key] for key in sorted(set(current_entities) - set(previous_entities))),
            tuple(sorted(set(previous_entities) - set(current_entities))),
            tuple(current_links[key] for key in sorted(set(current_links) - set(previous_links))),
            tuple(sorted(set(previous_links) - set(current_links))),
            tuple(
                current_articulations[key] for key in sorted(set(current_articulations) - set(previous_articulations))
            ),
            tuple(sorted(set(previous_articulations) - set(current_articulations))),
        )
    if current_state.attachment_revision != previous_state.attachment_revision:
        previous_attachments = {item.attachment_id: item for item in previous_state.attachments}
        current_attachments = {item.attachment_id: item for item in current_state.attachments}
        changed = tuple(
            current_attachments[key]
            for key in sorted(current_attachments)
            if previous_attachments.get(key) != current_attachments[key]
        )
        removed = tuple(sorted(set(previous_attachments) - set(current_attachments)))
        if not changed and not removed:
            return cast(SceneDelta, _resync_delta("scene", previous))
        return SceneDelta(
            current_state.run_id,
            current_state.generation,
            current_state.sim_tick,
            current_state.sim_time_s,
            current_state.sequence,
            current_state.captured_monotonic_ns,
            previous_state.sequence,
            previous_state.world_revision,
            current_state.world_revision,
            previous_catalog.catalog_revision,
            current_catalog.catalog_revision,
            previous_catalog.content_sha256,
            current_catalog.content_sha256,
            previous_state.attachment_revision,
            current_state.attachment_revision,
            SceneDeltaKind.ATTACHMENT,
            attachments=changed,
            removed_attachment_ids=removed,
        )
    state_changed = (
        current_state.entity_states != previous_state.entity_states
        or current_state.link_states != previous_state.link_states
        or current_state.articulation_states != previous_state.articulation_states
    )
    if not state_changed:
        return None
    if current_state.world_revision <= previous_state.world_revision or not any(
        (current_state.entity_states, current_state.link_states, current_state.articulation_states)
    ):
        return cast(SceneDelta, _resync_delta("scene", previous))
    return SceneDelta(
        current_state.run_id,
        current_state.generation,
        current_state.sim_tick,
        current_state.sim_time_s,
        current_state.sequence,
        current_state.captured_monotonic_ns,
        previous_state.sequence,
        previous_state.world_revision,
        current_state.world_revision,
        previous_catalog.catalog_revision,
        current_catalog.catalog_revision,
        previous_catalog.content_sha256,
        current_catalog.content_sha256,
        previous_state.attachment_revision,
        current_state.attachment_revision,
        SceneDeltaKind.STATE,
        entity_states=current_state.entity_states,
        link_states=current_state.link_states,
        articulation_states=current_state.articulation_states,
    )


def _frame_delta(
    previous: _MappedPlanningComposite,
    current: _MappedPlanningComposite,
    query: FrameQuery | None,
) -> FrameDelta | None:
    previous_catalog = _filter_frames(previous.frame_catalog, query)
    current_catalog = _filter_frames(current.frame_catalog, query)
    previous_state = previous.scene_state
    current_state = current.scene_state
    if previous_state.generation != current_state.generation or current_state.sequence <= previous_state.sequence:
        return cast(FrameDelta, _resync_delta("frame", previous))
    previous_frames = {item.frame_id: item for item in previous_catalog.frames}
    current_frames = {item.frame_id: item for item in current_catalog.frames}
    structural = current_catalog.content_sha256 != previous_catalog.content_sha256
    if structural and any(
        previous_frames[key] != current_frames[key] for key in set(previous_frames).intersection(current_frames)
    ):
        return cast(FrameDelta, _resync_delta("frame", previous))
    if structural and current_catalog.catalog_revision <= previous_catalog.catalog_revision:
        return cast(FrameDelta, _resync_delta("frame", previous))
    previous_transform_revision = previous.geometry_transforms.transform_revision
    current_transform_revision = current.geometry_transforms.transform_revision
    previous_poses = previous.frame_world_poses
    current_poses = current.frame_world_poses
    changed_ids = tuple(
        sorted(
            frame_id
            for frame_id in current_frames
            if frame_id in previous_poses and previous_poses.get(frame_id) != current_poses.get(frame_id)
        )
    )
    if structural:
        changed_ids = tuple(sorted(current_frames)) if current_transform_revision > previous_transform_revision else ()
    transforms = tuple(
        FrameTransform(current.world_frame_id, frame_id, current_poses[frame_id]) for frame_id in changed_ids
    )
    added = tuple(current_frames[key] for key in sorted(set(current_frames) - set(previous_frames)))
    removed = tuple(sorted(set(previous_frames) - set(current_frames)))
    if not (added or removed or transforms):
        return None
    if current_state.world_revision <= previous_state.world_revision:
        return cast(FrameDelta, _resync_delta("frame", previous))
    if bool(transforms) != (current_transform_revision > previous_transform_revision):
        return cast(FrameDelta, _resync_delta("frame", previous))
    return FrameDelta(
        current_state.run_id,
        current_state.generation,
        current_state.sim_tick,
        current_state.sim_time_s,
        current_state.sequence,
        current_state.captured_monotonic_ns,
        previous_state.sequence,
        previous_state.world_revision,
        current_state.world_revision,
        previous_catalog.catalog_revision,
        current_catalog.catalog_revision,
        previous_catalog.content_sha256,
        current_catalog.content_sha256,
        previous_transform_revision,
        current_transform_revision,
        added,
        removed,
        transforms,
    )


def _geometry_delta(
    previous: _MappedPlanningComposite,
    current: _MappedPlanningComposite,
    query: GeometryQuery | None,
) -> GeometryDelta | None:
    previous_catalog, previous_transforms = _filter_geometry(previous, query)
    current_catalog, current_transforms = _filter_geometry(current, query)
    if (
        previous_transforms.generation != current_transforms.generation
        or current_transforms.sequence <= previous_transforms.sequence
    ):
        return cast(GeometryDelta, _resync_delta("geometry", previous))
    previous_entries = {item.geometry_id: item for item in previous_catalog.entries}
    current_entries = {item.geometry_id: item for item in current_catalog.entries}
    previous_attachments = {item.attachment_id: item for item in previous_transforms.attachments}
    current_attachments = {item.attachment_id: item for item in current_transforms.attachments}
    geometry_changed = previous_entries != current_entries
    attachment_changed = previous_attachments != current_attachments
    if geometry_changed or attachment_changed:
        if geometry_changed and (
            current_catalog.geometry_revision <= previous_catalog.geometry_revision
            or current_catalog.catalog_revision <= previous_catalog.catalog_revision
        ):
            return cast(GeometryDelta, _resync_delta("geometry", previous))
        if not geometry_changed and (
            current_catalog.geometry_revision != previous_catalog.geometry_revision
            or current_catalog.catalog_revision != previous_catalog.catalog_revision
        ):
            return cast(GeometryDelta, _resync_delta("geometry", previous))
        if current_transforms.transform_revision != previous_transforms.transform_revision:
            return cast(GeometryDelta, _resync_delta("geometry", previous))
        upserts = tuple(
            current_entries[key] for key in sorted(current_entries) if previous_entries.get(key) != current_entries[key]
        )
        removed = tuple(sorted(set(previous_entries) - set(current_entries)))
        attachment_upserts = tuple(
            current_attachments[key]
            for key in sorted(current_attachments)
            if previous_attachments.get(key) != current_attachments[key]
        )
        attachment_removed = tuple(sorted(set(previous_attachments) - set(current_attachments)))
        return GeometryDelta(
            current_transforms.run_id,
            current_transforms.generation,
            current_transforms.sim_tick,
            current_transforms.sim_time_s,
            current_transforms.sequence,
            current_transforms.captured_monotonic_ns,
            previous_transforms.sequence,
            previous_transforms.world_revision,
            current_transforms.world_revision,
            previous_catalog.catalog_revision,
            current_catalog.catalog_revision,
            previous_catalog.content_sha256,
            current_catalog.content_sha256,
            previous_catalog.geometry_revision,
            current_catalog.geometry_revision,
            previous_transforms.transform_revision,
            current_transforms.transform_revision,
            previous_transforms.attachment_revision,
            current_transforms.attachment_revision,
            current_transforms.world_frame_id,
            GeometryDeltaKind.STRUCTURAL,
            upserts,
            removed,
            (),
            attachment_upserts,
            attachment_removed,
        )
    previous_pose_by_id = {item.geometry_id: item for item in previous_transforms.transforms}
    changed_transforms = tuple(
        item for item in current_transforms.transforms if previous_pose_by_id.get(item.geometry_id) != item
    )
    if not changed_transforms:
        return None
    if (
        current_transforms.transform_revision <= previous_transforms.transform_revision
        or current_transforms.world_revision <= previous_transforms.world_revision
    ):
        return cast(GeometryDelta, _resync_delta("geometry", previous))
    return GeometryDelta(
        current_transforms.run_id,
        current_transforms.generation,
        current_transforms.sim_tick,
        current_transforms.sim_time_s,
        current_transforms.sequence,
        current_transforms.captured_monotonic_ns,
        previous_transforms.sequence,
        previous_transforms.world_revision,
        current_transforms.world_revision,
        previous_catalog.catalog_revision,
        current_catalog.catalog_revision,
        previous_catalog.content_sha256,
        current_catalog.content_sha256,
        previous_catalog.geometry_revision,
        current_catalog.geometry_revision,
        previous_transforms.transform_revision,
        current_transforms.transform_revision,
        previous_transforms.attachment_revision,
        current_transforms.attachment_revision,
        current_transforms.world_frame_id,
        GeometryDeltaKind.TRANSFORM,
        transforms=changed_transforms,
    )


def _resync_delta(service: str, previous: _MappedPlanningComposite) -> object:
    state = previous.scene_state
    if service == "scene":
        return SceneDelta(
            state.run_id,
            state.generation,
            state.sim_tick,
            state.sim_time_s,
            state.sequence,
            state.captured_monotonic_ns,
            state.sequence,
            state.world_revision,
            state.world_revision,
            state.catalog_revision,
            state.catalog_revision,
            None,
            None,
            state.attachment_revision,
            state.attachment_revision,
            SceneDeltaKind.RESYNC,
            resync_required=True,
        )
    if service == "frame":
        transform_revision = previous.geometry_transforms.transform_revision
        return FrameDelta(
            state.run_id,
            state.generation,
            state.sim_tick,
            state.sim_time_s,
            state.sequence,
            state.captured_monotonic_ns,
            state.sequence,
            state.world_revision,
            state.world_revision,
            state.catalog_revision,
            state.catalog_revision,
            None,
            None,
            transform_revision,
            transform_revision,
            resync_required=True,
        )
    transforms = previous.geometry_transforms
    return GeometryDelta(
        state.run_id,
        state.generation,
        state.sim_tick,
        state.sim_time_s,
        state.sequence,
        state.captured_monotonic_ns,
        state.sequence,
        state.world_revision,
        state.world_revision,
        transforms.catalog_revision,
        transforms.catalog_revision,
        None,
        None,
        transforms.geometry_revision,
        transforms.geometry_revision,
        transforms.transform_revision,
        transforms.transform_revision,
        transforms.attachment_revision,
        transforms.attachment_revision,
        transforms.world_frame_id,
        GeometryDeltaKind.RESYNC,
        resync_required=True,
    )


def _map_resource_descriptor(
    raw_resource: _RawPlanningResource,
    catalog: GeometryCatalogSnapshot,
) -> GeometryResourceLeaseDescriptor:
    api: Any = import_module("unirobosim.api")
    if type(raw_resource) is not _RawPlanningResource:
        raise RuntimeError("raw planning resource has an invalid type")
    raw = cast(Any, raw_resource.descriptor)
    if type(raw) is not api.PlanningGeometryResourceDescriptor:
        raise RuntimeError("raw planning resource descriptor has an invalid type")
    layout = raw.resource_layout
    representation = GeometryRepresentation(raw.representation.value)
    profile = _map_content_profile(raw.format.value)

    def dtype(item: object) -> GeometryDType:
        return GeometryDType(cast(Any, item).value)

    if representation in {GeometryRepresentation.CONVEX_MESH, GeometryRepresentation.TRIANGLE_MESH}:
        if raw.index_dtype is api.PlanningGeometryDType.INT32:
            raise RuntimeError("signed mesh indices cannot be represented by scene.geometry@2")
        schema: object = MeshResourceSchema(
            dtype(raw.vertex_dtype),
            raw.vertex_shape,
            dtype(raw.index_dtype),
            raw.index_shape,
        )
    elif representation is GeometryRepresentation.SDF:
        schema = SdfResourceSchema(
            dtype(raw.grid_dtype),
            raw.grid_shape,
            raw.grid_origin_m,
            raw.grid_spacing_m,
        )
    elif representation is GeometryRepresentation.VOXEL:
        schema = VoxelResourceSchema(
            dtype(raw.grid_dtype),
            raw.grid_shape,
            raw.grid_origin_m,
            raw.grid_spacing_m,
        )
    elif representation is GeometryRepresentation.HEIGHTFIELD:
        raise RuntimeError("heightfield axis order requires a future public content profile")
    else:
        raise RuntimeError("inline geometry cannot produce a resource descriptor")
    del layout
    return GeometryResourceLeaseDescriptor(
        catalog.run_id,
        catalog.plan_digest,
        catalog.generation,
        catalog.catalog_revision,
        catalog.geometry_revision,
        catalog.content_sha256,
        uuid.uuid4().hex,
        raw.resource_id,
        raw.geometry_id,
        representation,
        GeometryStorageKind.PROVIDER_STREAM,
        ScopedResourceLocator(GeometryLocatorScheme.PROVIDER_STREAM, uuid.uuid4().hex),
        profile,
        "m",
        GeometryAxisConvention(SignedGeometryAxis.POSITIVE_Z, SignedGeometryAxis.POSITIVE_X),
        cast(Any, schema),
        raw.byte_size,
        raw.sha256,
    )


def _resource_error(error: _RawPlanningResourceError, run_id: str, generation: int) -> SceneGeometryError:
    if error.kind == "integrity":
        code = SceneGeometryErrorCode.GEOMETRY_HASH_MISMATCH
        message = "geometry resource failed integrity validation"
    elif error.kind == "stale_generation":
        code = SceneGeometryErrorCode.PLANNING_INPUT_STALE
        message = "geometry resource catalog is stale"
    else:
        code = SceneGeometryErrorCode.REPRESENTATION_UNAVAILABLE
        message = "geometry resource provider is unavailable"
    return SceneGeometryError(code, message, run_id=run_id, generation=generation)


def _aabb_in_world(aabb: AxisAlignedBoundingBox, current: _MappedPlanningComposite) -> AxisAlignedBoundingBox:
    if aabb.frame_id == current.world_frame_id:
        return aabb
    frame_pose = current.frame_world_poses.get(aabb.frame_id)
    if frame_pose is None:
        raise SceneGeometryError(
            SceneGeometryErrorCode.GEOMETRY_NOT_FOUND,
            "geometry query AABB references an unknown frame",
            run_id=current.geometry_catalog.run_id,
            generation=current.geometry_catalog.generation,
        ) from None
    corners = tuple(
        _transform_point(frame_pose, (x, y, z))
        for x in (aabb.minimum_xyz_m[0], aabb.maximum_xyz_m[0])
        for y in (aabb.minimum_xyz_m[1], aabb.maximum_xyz_m[1])
        for z in (aabb.minimum_xyz_m[2], aabb.maximum_xyz_m[2])
    )
    return AxisAlignedBoundingBox(
        current.world_frame_id,
        tuple(min(point[index] for point in corners) for index in range(3)),
        tuple(max(point[index] for point in corners) for index in range(3)),
    )


def _geometry_intersects_aabb(
    entry: GeometryCatalogEntry,
    world_pose: Pose,
    query: AxisAlignedBoundingBox,
) -> bool:
    if entry.inline is None:
        # Resource profiles currently expose no exact local bounds.  Inclusion
        # is conservative rather than silently dropping a possible collider.
        return True
    if type(entry.inline) is InlineHalfspace:
        return cast(bool, aabb_intersects_halfspace(query, world_pose))
    bounds: list[AxisAlignedBoundingBox] = []
    if type(entry.inline) is InlineCompound:
        for part in entry.inline.parts:
            part_pose = _compose_world_pose(
                world_pose,
                part.local_pose.xyz_m,
                part.local_pose.quat_xyzw,
            )
            scale = cast(
                tuple[float, float, float],
                tuple(entry.scale_xyz[index] * part.scale_xyz[index] for index in range(3)),
            )
            bounds.append(_primitive_world_aabb(part.primitive, part_pose, scale))
    else:
        bounds.append(
            _primitive_world_aabb(
                cast(InlineBox | InlineSphere | InlineCapsule | InlineCylinder, entry.inline),
                world_pose,
                entry.scale_xyz,
            )
        )
    return any(_aabb_overlap(item, query) for item in bounds)


def _primitive_world_aabb(
    primitive: InlineBox | InlineSphere | InlineCapsule | InlineCylinder,
    pose: Pose,
    scale: tuple[float, float, float],
) -> AxisAlignedBoundingBox:
    local: tuple[float, float, float]
    if type(primitive) is InlineBox:
        box = cast(InlineBox, primitive)
        local = cast(
            tuple[float, float, float],
            tuple(0.5 * box.size_xyz_m[index] * scale[index] for index in range(3)),
        )
    elif type(primitive) is InlineSphere:
        sphere = cast(InlineSphere, primitive)
        radius = sphere.radius_m * max(scale)
        local = (radius, radius, radius)
    else:
        axial_primitive = cast(InlineCapsule | InlineCylinder, primitive)
        radius = axial_primitive.radius_m
        axial = axial_primitive.axial_length_m * 0.5
        local_values = [radius * scale[0], radius * scale[1], radius * scale[2]]
        axis_index = {GeometryAxis.X: 0, GeometryAxis.Y: 1, GeometryAxis.Z: 2}[axial_primitive.axis]
        local_values[axis_index] = (axial + (radius if type(primitive) is InlineCapsule else 0.0)) * scale[axis_index]
        local = cast(tuple[float, float, float], tuple(local_values))
    rotation = _rotation_matrix(pose.quat_xyzw)
    extent = cast(
        tuple[float, float, float],
        tuple(sum(abs(rotation[row][column]) * local[column] for column in range(3)) for row in range(3)),
    )
    return AxisAlignedBoundingBox(
        pose.frame_id,
        cast(tuple[float, float, float], tuple(pose.xyz_m[index] - extent[index] for index in range(3))),
        cast(tuple[float, float, float], tuple(pose.xyz_m[index] + extent[index] for index in range(3))),
    )


def _aabb_overlap(left: AxisAlignedBoundingBox, right: AxisAlignedBoundingBox) -> bool:
    if left.frame_id != right.frame_id:
        raise ValueError("AABB overlap requires one explicit frame")
    return all(
        left.minimum_xyz_m[index] <= right.maximum_xyz_m[index]
        and right.minimum_xyz_m[index] <= left.maximum_xyz_m[index]
        for index in range(3)
    )


def _transform_point(pose: Pose, point: tuple[float, float, float]) -> tuple[float, float, float]:
    rotated = _quat_rotate(pose.quat_xyzw, point)
    return cast(tuple[float, float, float], tuple(rotated[index] + pose.xyz_m[index] for index in range(3)))


def _compose_world_pose(
    parent: Pose,
    xyz: tuple[float, float, float],
    quaternion: tuple[float, float, float, float],
) -> Pose:
    rotated = _quat_rotate(parent.quat_xyzw, xyz)
    return Pose(
        parent.frame_id,
        cast(tuple[float, float, float], tuple(parent.xyz_m[index] + rotated[index] for index in range(3))),
        _quat_multiply(parent.quat_xyzw, quaternion),
    )


def _rotation_matrix(
    quaternion: tuple[float, float, float, float],
) -> tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]:
    x, y, z, w = quaternion
    return (
        (1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - z * w), 2.0 * (x * z + y * w)),
        (2.0 * (x * y + z * w), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - x * w)),
        (2.0 * (x * z - y * w), 2.0 * (y * z + x * w), 1.0 - 2.0 * (x * x + y * y)),
    )


def _subscription_capacity(value: object) -> int:
    if type(value) is not int or not 1 <= value <= _PUBLIC_SUBSCRIPTION_CAPACITY_MAX:
        raise ValueError(f"planning subscription capacity must be in [1, {_PUBLIC_SUBSCRIPTION_CAPACITY_MAX}]")
    return value


def _subscription_timeout(value: object | None) -> float | None:
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise TypeError("planning subscription timeout must be finite and non-negative")
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError("planning subscription timeout must be finite and non-negative")
    return result


def _raise_subscription_closed(service: str, previous: _MappedPlanningComposite) -> None:
    if service == "scene":
        raise SceneQueryError(
            SceneQueryErrorCode.SERVICE_REVOKED,
            "planning scene subscription is closed",
            run_id=previous.scene_state.run_id,
            generation=previous.scene_state.generation,
        ) from None
    if service == "frame":
        raise FrameQueryError(
            FrameQueryErrorCode.SERVICE_REVOKED,
            "planning frame subscription is closed",
            run_id=previous.scene_state.run_id,
            generation=previous.scene_state.generation,
        ) from None
    raise SceneGeometryError(
        SceneGeometryErrorCode.SERVICE_REVOKED,
        "planning geometry subscription is closed",
        run_id=previous.scene_state.run_id,
        generation=previous.scene_state.generation,
    ) from None


def _relative_pose(target_world: Pose, source_world: Pose, target_frame: str) -> Pose:
    inverse_target = _quat_conjugate(target_world.quat_xyzw)
    displacement = tuple(source_world.xyz_m[index] - target_world.xyz_m[index] for index in range(3))
    translation = _quat_rotate(inverse_target, cast(tuple[float, float, float], displacement))
    rotation = _quat_multiply(inverse_target, source_world.quat_xyzw)
    return Pose(target_frame, translation, rotation)


def _quat_conjugate(value: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    return -value[0], -value[1], -value[2], value[3]


def _quat_multiply(
    left: tuple[float, float, float, float],
    right: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    lx, ly, lz, lw = left
    rx, ry, rz, rw = right
    result = (
        lw * rx + lx * rw + ly * rz - lz * ry,
        lw * ry - lx * rz + ly * rw + lz * rx,
        lw * rz + lx * ry - ly * rx + lz * rw,
        lw * rw - lx * rx - ly * ry - lz * rz,
    )
    norm = math.sqrt(sum(value * value for value in result))
    return result[0] / norm, result[1] / norm, result[2] / norm, result[3] / norm


def _quat_rotate(
    quaternion: tuple[float, float, float, float],
    vector: tuple[float, float, float],
) -> tuple[float, float, float]:
    qx, qy, qz, qw = quaternion
    vx, vy, vz = vector
    tx = 2.0 * (qy * vz - qz * vy)
    ty = 2.0 * (qz * vx - qx * vz)
    tz = 2.0 * (qx * vy - qy * vx)
    return (
        vx + qw * tx + qy * tz - qz * ty,
        vy + qw * ty + qz * tx - qx * tz,
        vz + qw * tz + qx * ty - qy * tx,
    )


def _scrub(error: BaseException) -> None:
    _discard_exception(error)


__all__: tuple[str, ...] = ()
