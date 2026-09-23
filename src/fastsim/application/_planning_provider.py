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
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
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
    GEOMETRY_RESOURCE_BATCH_READ_LIMIT_BYTES,
    GEOMETRY_RESOURCE_DECODED_LIMIT_BYTES,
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
    GeometryResourceReadRequest,
    GeometryResourceReadResult,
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
    PointClosureDescriptor,
    Pose,
    SceneCatalogSnapshot,
    SceneDelta,
    SceneDeltaKind,
    ScenePoseSnapshot,
    SceneQuery,
    SceneQueryError,
    SceneQueryErrorCode,
    SceneStateSnapshot,
    Twist,
    validate_scene_state_against,
)
from fastsim.integrations.unirobosim._planning_raw import (
    _RawPlanningChangedUpdate,
    _RawPlanningResource,
    _RawPlanningResourceBatch,
    _RawPlanningResourceError,
    _RawPlanningResourceRequest,
    _RawPlanningResourceSpan,
    _RawPlanningSnapshot,
    _RawPlanningSubscriptionClosedError,
    _RawPlanningUnavailableError,
    _RawPlanningUpdate,
    _RawScenePoseSnapshot,
)
from fastsim.plan import ExecutionPlan, FrozenDict, content_digest

from ._planning_physical import _PhysicalPatch, _PhysicalRevisionToken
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
_COMPILED_GEOMETRY_QUERY_CAPACITY = 4_096
_RESOURCE_BINDING_PROOF_CAPACITY = 100_000
_GEOMETRY_BATCH_CACHE_CAPACITY = 128
_GEOMETRY_BATCH_CACHE_HANDLE_CAPACITY = 20_000
_GEOMETRY_BATCH_CACHE_RESULT_CAPACITY_BYTES = 192 * 1024 * 1024
_GEOMETRY_BATCH_READ_REQUEST_LIMIT = 100_000
_GEOMETRY_BATCH_RESULT_CACHE_LIMIT_BYTES = 1024 * 1024
_CANONICAL_GEOMETRY_BATCH_RESULT_CACHE_LIMIT_BYTES = (
    GEOMETRY_RESOURCE_BATCH_READ_LIMIT_BYTES
)

_DeltaT = TypeVar("_DeltaT", SceneDelta, FrameDelta, GeometryDelta)


class _RawSubscription(Protocol):
    def next(self, timeout: float | None = None) -> object: ...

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

    def capture_poses(self, *, generation: int, timeout: float | None = None) -> _RawScenePoseSnapshot: ...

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

    def open_resources(
        self,
        requests: tuple[_RawPlanningResourceRequest, ...],
        *,
        generation: int,
        catalog_revision: int,
        timeout: float | None = None,
    ) -> _RawPlanningResourceBatch: ...

    def read_resource(
        self,
        resource: _RawPlanningResource | str,
        offset: int = 0,
        length: int | None = None,
        *,
        generation: int,
        timeout: float | None = None,
    ) -> bytes: ...

    def read_resources(
        self,
        spans: tuple[_RawPlanningResourceSpan, ...],
        *,
        generation: int,
        timeout: float | None = None,
    ) -> tuple[bytes, ...]: ...

    def close_resource(
        self,
        resource: _RawPlanningResource | str,
        *,
        generation: int,
        timeout: float | None = None,
    ) -> None: ...

    def close_resources(
        self,
        resources: tuple[_RawPlanningResource | str, ...],
        *,
        generation: int,
        timeout: float | None = None,
    ) -> None: ...


_DeferredT = TypeVar("_DeferredT")


class _DeferredProjection(Generic[_DeferredT]):
    """Memoize one immutable projection without retaining a history of raw states."""

    __slots__ = ("_factory", "_lock", "value")

    def __init__(self, factory: Callable[[], _DeferredT]) -> None:
        self._factory: Callable[[], _DeferredT] | None = factory
        self._lock = threading.Lock()
        self.value: _DeferredT | None = None

    def get(self) -> _DeferredT:
        with self._lock:
            if self._factory is not None:
                self.value = self._factory()
                self._factory = None
            return cast(_DeferredT, self.value)


def _project(value: _DeferredT | _DeferredProjection[_DeferredT]) -> _DeferredT:
    return value.get() if isinstance(value, _DeferredProjection) else value


@dataclass(frozen=True, slots=True)
class _MappedPlanningComposite:
    provider_id: str
    world_id: str
    environment_index: int
    scene_catalog: SceneCatalogSnapshot
    scene_state: SceneStateSnapshot
    frame_catalog: FrameCatalogSnapshot
    _frame_transforms: tuple[TransformStamped, ...] | _DeferredProjection[tuple[TransformStamped, ...]]
    geometry_catalog: GeometryCatalogSnapshot
    _geometry_transforms: GeometryTransformSnapshot | _DeferredProjection[GeometryTransformSnapshot]
    world_frame_id: str
    _frame_world_poses: MappingProxyType[str, Pose] | _DeferredProjection[MappingProxyType[str, Pose]]
    raw_catalog_content_sha256: str
    raw_entity_ids: MappingProxyType[str, str]
    scene_entity_ids: frozenset[str]
    geometry_by_id: MappingProxyType[str, GeometryCatalogEntry]
    _geometry_transform_by_id: (
        MappingProxyType[str, GeometryTransform] | _DeferredProjection[MappingProxyType[str, GeometryTransform]]
    )
    resource_geometry_ids: tuple[str, ...]
    physical_revision_token: object = field(default_factory=_PhysicalRevisionToken, compare=False, repr=False)
    transform_revision: int | None = None

    @property
    def frame_transforms(self) -> tuple[TransformStamped, ...]:
        return _project(self._frame_transforms)

    @property
    def geometry_transforms(self) -> GeometryTransformSnapshot:
        return _project(self._geometry_transforms)

    @property
    def frame_world_poses(self) -> MappingProxyType[str, Pose]:
        return _project(self._frame_world_poses)

    @property
    def geometry_transform_by_id(self) -> MappingProxyType[str, GeometryTransform]:
        return _project(self._geometry_transform_by_id)


_PERSISTENT_VECTOR_BRANCH_BITS = 6
_PERSISTENT_VECTOR_BRANCH = 1 << _PERSISTENT_VECTOR_BRANCH_BITS


@dataclass(frozen=True, slots=True)
class _PersistentRecordVector:
    """A small immutable radix vector used by changed-only publications.

    Updating one record copies at most one 64-way node per tree level.  It
    deliberately avoids both ``dict.copy()`` and an ever-growing overlay
    chain, so accepting K dirty records is independent of the total scene
    size apart from the shallow radix depth.  Flattening remains explicit and
    is reserved for public APIs that request an exact full snapshot.
    """

    size: int
    height: int
    root: tuple[object, ...]

    @classmethod
    def from_tuple(cls, values: tuple[object, ...]) -> _PersistentRecordVector:
        if type(values) is not tuple:
            raise TypeError("persistent planning records require an exact tuple")
        if not values:
            return cls(0, 0, ())
        nodes: tuple[tuple[object, ...], ...] = tuple(
            values[offset : offset + _PERSISTENT_VECTOR_BRANCH]
            for offset in range(0, len(values), _PERSISTENT_VECTOR_BRANCH)
        )
        height = 0
        while len(nodes) > 1:
            nodes = tuple(
                nodes[offset : offset + _PERSISTENT_VECTOR_BRANCH]
                for offset in range(0, len(nodes), _PERSISTENT_VECTOR_BRANCH)
            )
            height += 1
        return cls(len(values), height, nodes[0])

    def get(self, index: int) -> object:
        if type(index) is not int or not 0 <= index < self.size:
            raise IndexError("persistent planning record index is out of range")
        node = self.root
        for level in range(self.height, 0, -1):
            node = cast(
                tuple[object, ...],
                node[(index >> (_PERSISTENT_VECTOR_BRANCH_BITS * level)) & (_PERSISTENT_VECTOR_BRANCH - 1)],
            )
        return node[index & (_PERSISTENT_VECTOR_BRANCH - 1)]

    def replace_many(self, replacements: tuple[tuple[int, object], ...]) -> _PersistentRecordVector:
        if not replacements:
            return self
        previous_index = -1
        for index, _value in replacements:
            if type(index) is not int or not 0 <= index < self.size:
                raise IndexError("persistent planning replacement index is out of range")
            if index <= previous_index:
                raise ValueError("persistent planning replacements must use unique sorted indexes")
            previous_index = index
        root = self._replace_batch(self.root, self.height, replacements)
        return _PersistentRecordVector(self.size, self.height, root)

    def materialize(self) -> tuple[object, ...]:
        if self.size == 0:
            return ()
        flattened: list[object] = []

        def visit(node: tuple[object, ...], level: int) -> None:
            if level == 0:
                flattened.extend(node)
                return
            for child in node:
                visit(cast(tuple[object, ...], child), level - 1)

        visit(self.root, self.height)
        return tuple(flattened[: self.size])

    def _replace_batch(
        self,
        node: tuple[object, ...],
        level: int,
        replacements: tuple[tuple[int, object], ...],
    ) -> tuple[object, ...]:
        mutable = list(node)
        if level == 0:
            for index, value in replacements:
                mutable[index & (_PERSISTENT_VECTOR_BRANCH - 1)] = value
        else:
            groups: dict[int, list[tuple[int, object]]] = {}
            shift = _PERSISTENT_VECTOR_BRANCH_BITS * level
            for replacement in replacements:
                slot = (replacement[0] >> shift) & (_PERSISTENT_VECTOR_BRANCH - 1)
                groups.setdefault(slot, []).append(replacement)
            for slot, grouped in groups.items():
                mutable[slot] = self._replace_batch(
                    cast(tuple[object, ...], node[slot]),
                    level - 1,
                    tuple(grouped),
                )
        return tuple(mutable)


@dataclass(frozen=True, slots=True)
class _PersistentRecordTable:
    identity_field: str
    identifiers: tuple[str, ...]
    index_by_id: MappingProxyType[str, int]
    records: _PersistentRecordVector

    @classmethod
    def from_records(
        cls,
        values: tuple[object, ...],
        identity_field: str,
    ) -> _PersistentRecordTable:
        identifiers = tuple(cast(str, getattr(value, identity_field)) for value in values)
        return cls(
            identity_field,
            identifiers,
            MappingProxyType({identifier: index for index, identifier in enumerate(identifiers)}),
            _PersistentRecordVector.from_tuple(values),
        )

    def replace_many(self, values: tuple[object, ...]) -> _PersistentRecordTable:
        if not values:
            return self
        replacements: list[tuple[int, object]] = []
        seen: set[str] = set()
        for value in values:
            identifier = getattr(value, self.identity_field, None)
            if type(identifier) is not str or not identifier:
                raise RuntimeError("changed planning record has no exact identity")
            if identifier in seen:
                raise RuntimeError("changed planning records contain duplicate identities")
            seen.add(identifier)
            index = self.index_by_id.get(identifier)
            if index is None:
                raise RuntimeError("changed planning record references an unknown static identity")
            replacements.append((index, value))
        replacements.sort(key=lambda item: item[0])
        return _PersistentRecordTable(
            self.identity_field,
            self.identifiers,
            self.index_by_id,
            self.records.replace_many(tuple(replacements)),
        )

    def materialize(self) -> tuple[object, ...]:
        return self.records.materialize()

    def get(self, identifier: str) -> object | None:
        index = self.index_by_id.get(identifier)
        return None if index is None else self.records.get(index)


@dataclass(frozen=True, slots=True)
class _PersistentMapNode:
    key: str
    value: object
    left: _PersistentMapNode | None
    right: _PersistentMapNode | None
    height: int


def _persistent_map_height(node: _PersistentMapNode | None) -> int:
    return 0 if node is None else node.height


def _persistent_map_node(
    key: str,
    value: object,
    left: _PersistentMapNode | None,
    right: _PersistentMapNode | None,
) -> _PersistentMapNode:
    return _PersistentMapNode(
        key,
        value,
        left,
        right,
        1 + max(_persistent_map_height(left), _persistent_map_height(right)),
    )


def _persistent_map_balance(node: _PersistentMapNode) -> _PersistentMapNode:
    balance = _persistent_map_height(node.left) - _persistent_map_height(node.right)
    if balance > 1:
        left = cast(_PersistentMapNode, node.left)
        if _persistent_map_height(left.left) < _persistent_map_height(left.right):
            pivot = cast(_PersistentMapNode, left.right)
            left = _persistent_map_node(left.key, left.value, left.left, pivot.left)
            node = _persistent_map_node(node.key, node.value, pivot.right, node.right)
            return _persistent_map_node(pivot.key, pivot.value, left, node)
        return _persistent_map_node(
            left.key,
            left.value,
            left.left,
            _persistent_map_node(node.key, node.value, left.right, node.right),
        )
    if balance < -1:
        right = cast(_PersistentMapNode, node.right)
        if _persistent_map_height(right.right) < _persistent_map_height(right.left):
            pivot = cast(_PersistentMapNode, right.left)
            right = _persistent_map_node(right.key, right.value, pivot.right, right.right)
            node = _persistent_map_node(node.key, node.value, node.left, pivot.left)
            return _persistent_map_node(pivot.key, pivot.value, node, right)
        return _persistent_map_node(
            right.key,
            right.value,
            _persistent_map_node(node.key, node.value, node.left, right.left),
            right.right,
        )
    return node


def _persistent_map_insert(
    node: _PersistentMapNode | None,
    key: str,
    value: object,
) -> tuple[_PersistentMapNode, bool]:
    if node is None:
        return _persistent_map_node(key, value, None, None), True
    if key == node.key:
        return _persistent_map_node(key, value, node.left, node.right), False
    if key < node.key:
        left, added = _persistent_map_insert(node.left, key, value)
        return _persistent_map_balance(_persistent_map_node(node.key, node.value, left, node.right)), added
    right, added = _persistent_map_insert(node.right, key, value)
    return _persistent_map_balance(_persistent_map_node(node.key, node.value, node.left, right)), added


def _persistent_map_remove(node: _PersistentMapNode | None, key: str) -> _PersistentMapNode | None:
    if node is None:
        raise RuntimeError("changed planning patch removes an unknown record")
    if key < node.key:
        left = _persistent_map_remove(node.left, key)
        return _persistent_map_balance(_persistent_map_node(node.key, node.value, left, node.right))
    if key > node.key:
        right = _persistent_map_remove(node.right, key)
        return _persistent_map_balance(_persistent_map_node(node.key, node.value, node.left, right))
    if node.left is None:
        return node.right
    if node.right is None:
        return node.left
    successor = node.right
    while successor.left is not None:
        successor = successor.left
    right = _persistent_map_remove(node.right, successor.key)
    return _persistent_map_balance(
        _persistent_map_node(successor.key, successor.value, node.left, right)
    )


@dataclass(frozen=True, slots=True)
class _PersistentRecordMap:
    identity_field: str
    root: _PersistentMapNode | None
    size: int

    @classmethod
    def from_records(cls, values: tuple[object, ...], identity_field: str) -> _PersistentRecordMap:
        def build(start: int, stop: int) -> _PersistentMapNode | None:
            if start >= stop:
                return None
            middle = (start + stop) // 2
            value = values[middle]
            key = cast(str, getattr(value, identity_field))
            return _persistent_map_node(key, value, build(start, middle), build(middle + 1, stop))

        return cls(identity_field, build(0, len(values)), len(values))

    def patch(
        self,
        upserts: tuple[object, ...],
        removed_ids: tuple[str, ...],
    ) -> _PersistentRecordMap:
        if not upserts and not removed_ids:
            return self
        root = self.root
        size = self.size
        for identifier in removed_ids:
            root = _persistent_map_remove(root, identifier)
            size -= 1
        seen: set[str] = set()
        for value in upserts:
            identifier = getattr(value, self.identity_field, None)
            if type(identifier) is not str or not identifier:
                raise RuntimeError("changed planning upsert has no exact identity")
            if identifier in seen:
                raise RuntimeError("changed planning upserts contain duplicate identities")
            seen.add(identifier)
            root, added = _persistent_map_insert(root, identifier, value)
            size += int(added)
        return _PersistentRecordMap(self.identity_field, root, size)

    def materialize(self) -> tuple[object, ...]:
        values: list[object] = []

        def visit(node: _PersistentMapNode | None) -> None:
            if node is None:
                return
            visit(node.left)
            values.append(node.value)
            visit(node.right)

        visit(self.root)
        return tuple(values)

    def get(self, identifier: str) -> object | None:
        node = self.root
        while node is not None:
            if identifier == node.key:
                return node.value
            node = node.left if identifier < node.key else node.right
        return None


@dataclass(frozen=True, slots=True)
class _MappedDynamicStore:
    entity_states: _PersistentRecordTable
    link_states: _PersistentRecordTable
    articulation_states: _PersistentRecordTable
    frame_world_poses: _PersistentRecordTable
    geometry_transforms: _PersistentRecordTable
    scene_attachments: _PersistentRecordMap
    geometry_attachments: _PersistentRecordMap


@dataclass(frozen=True, slots=True)
class _MappedChangeSet:
    scene_delta: SceneDelta | None
    frame_delta: FrameDelta | None
    geometry_delta: GeometryDelta | None
    resync_services: frozenset[str] = frozenset()


class _PatchedPlanningComposite:
    """One changed-only revision with pay-on-demand exact public snapshots."""

    __slots__ = (
        "_captured_monotonic_ns",
        "_change_set",
        "_dynamic",
        "_frame_transforms_cache",
        "_frame_world_poses_cache",
        "_geometry_transform_by_id_cache",
        "_geometry_transforms_cache",
        "_lock",
        "_scene_state_cache",
        "attachment_revision",
        "catalog_revision",
        "environment_index",
        "frame_catalog",
        "generation",
        "geometry_by_id",
        "geometry_catalog",
        "geometry_revision",
        "physical_revision_token",
        "plan_digest",
        "previous_physical_revision_token",
        "provider_id",
        "raw_catalog_content_sha256",
        "raw_entity_ids",
        "resource_geometry_ids",
        "scene_catalog",
        "scene_entity_ids",
        "sequence",
        "sim_tick",
        "sim_time_s",
        "transform_revision",
        "world_frame_id",
        "world_id",
        "world_revision",
    )

    def __init__(
        self,
        previous: _MappedPlanningComposite | _PatchedPlanningComposite,
        dynamic: _MappedDynamicStore,
        *,
        generation: int,
        sim_tick: int,
        sim_time_s: float,
        sequence: int,
        world_revision: int,
        catalog_revision: int,
        geometry_revision: int,
        transform_revision: int,
        attachment_revision: int,
        change_set: _MappedChangeSet,
        physical_patch: _PhysicalPatch | None,
    ) -> None:
        self.provider_id = previous.provider_id
        self.world_id = previous.world_id
        self.environment_index = previous.environment_index
        self.plan_digest = previous.scene_catalog.plan_digest
        self.scene_catalog = previous.scene_catalog
        self.frame_catalog = previous.frame_catalog
        self.geometry_catalog = previous.geometry_catalog
        self.world_frame_id = previous.world_frame_id
        self.raw_catalog_content_sha256 = previous.raw_catalog_content_sha256
        self.raw_entity_ids = previous.raw_entity_ids
        self.scene_entity_ids = previous.scene_entity_ids
        self.geometry_by_id = previous.geometry_by_id
        self.resource_geometry_ids = previous.resource_geometry_ids
        previous_physical_revision_token = previous.physical_revision_token
        self.previous_physical_revision_token = previous_physical_revision_token
        self.physical_revision_token = (
            previous_physical_revision_token
            if physical_patch is None
            else _PhysicalRevisionToken(
                cast(_PhysicalRevisionToken, previous_physical_revision_token),
                physical_patch,
            )
        )
        self.generation = generation
        self.sim_tick = sim_tick
        self.sim_time_s = sim_time_s
        self.sequence = sequence
        self.world_revision = world_revision
        self.catalog_revision = catalog_revision
        self.geometry_revision = geometry_revision
        self.transform_revision = transform_revision
        self.attachment_revision = attachment_revision
        self._captured_monotonic_ns = time.monotonic_ns()
        self._dynamic = dynamic
        self._change_set = change_set
        self._lock = threading.Lock()
        self._scene_state_cache: SceneStateSnapshot | None = None
        self._frame_world_poses_cache: MappingProxyType[str, Pose] | None = None
        self._frame_transforms_cache: tuple[TransformStamped, ...] | None = None
        self._geometry_transforms_cache: GeometryTransformSnapshot | None = None
        self._geometry_transform_by_id_cache: MappingProxyType[str, GeometryTransform] | None = None

    @property
    def change_set(self) -> _MappedChangeSet:
        return self._change_set

    def frame_world_pose(self, frame_id: str) -> Pose | None:
        record = self._dynamic.frame_world_poses.get(frame_id)
        return None if record is None else cast(_FramePoseRecord, record).world_pose

    def geometry_transform(self, geometry_id: str) -> GeometryTransform | None:
        return cast(GeometryTransform | None, self._dynamic.geometry_transforms.get(geometry_id))

    @property
    def scene_state(self) -> SceneStateSnapshot:
        cached = self._scene_state_cache
        if cached is not None:
            return cached
        value = SceneStateSnapshot(
            self.scene_catalog.run_id,
            self.generation,
            self.sim_tick,
            self.sim_time_s,
            self.sequence,
            self._captured_monotonic_ns,
            self.world_revision,
            self.catalog_revision,
            self.scene_catalog.content_sha256,
            self.attachment_revision,
            cast(tuple[EntityState, ...], self._dynamic.entity_states.materialize()),
            cast(tuple[LinkState, ...], self._dynamic.link_states.materialize()),
            cast(tuple[ArticulationState, ...], self._dynamic.articulation_states.materialize()),
            cast(tuple[AttachmentState, ...], self._dynamic.scene_attachments.materialize()),
        )
        with self._lock:
            if self._scene_state_cache is None:
                self._scene_state_cache = value
            return cast(SceneStateSnapshot, self._scene_state_cache)

    @property
    def frame_world_poses(self) -> MappingProxyType[str, Pose]:
        cached = self._frame_world_poses_cache
        if cached is not None:
            return cached
        values = cast(tuple[_FramePoseRecord, ...], self._dynamic.frame_world_poses.materialize())
        value = MappingProxyType({item.frame_id: item.world_pose for item in values})
        with self._lock:
            if self._frame_world_poses_cache is None:
                self._frame_world_poses_cache = value
            return cast(MappingProxyType[str, Pose], self._frame_world_poses_cache)

    @property
    def frame_transforms(self) -> tuple[TransformStamped, ...]:
        cached = self._frame_transforms_cache
        if cached is not None:
            return cached
        poses = self.frame_world_poses
        value = tuple(
            TransformStamped(
                self.scene_catalog.run_id,
                self.generation,
                self.sim_tick,
                self.sim_time_s,
                self.sequence,
                self._captured_monotonic_ns,
                self.world_revision,
                self.catalog_revision,
                self.scene_catalog.content_sha256,
                self.transform_revision,
                self.world_frame_id,
                frame.frame_id,
                poses[frame.frame_id],
            )
            for frame in self.frame_catalog.frames
        )
        with self._lock:
            if self._frame_transforms_cache is None:
                self._frame_transforms_cache = value
            return cast(tuple[TransformStamped, ...], self._frame_transforms_cache)

    @property
    def geometry_transforms(self) -> GeometryTransformSnapshot:
        cached = self._geometry_transforms_cache
        if cached is not None:
            return cached
        value = GeometryTransformSnapshot(
            self.scene_catalog.run_id,
            self.generation,
            self.sim_tick,
            self.sim_time_s,
            self.sequence,
            self._captured_monotonic_ns,
            self.world_revision,
            self.catalog_revision,
            self.geometry_revision,
            self.geometry_catalog.content_sha256,
            self.transform_revision,
            self.attachment_revision,
            self.world_frame_id,
            cast(tuple[GeometryTransform, ...], self._dynamic.geometry_transforms.materialize()),
            cast(
                tuple[GeometryAttachmentRecord, ...],
                self._dynamic.geometry_attachments.materialize(),
            ),
        )
        with self._lock:
            if self._geometry_transforms_cache is None:
                self._geometry_transforms_cache = value
            return cast(GeometryTransformSnapshot, self._geometry_transforms_cache)

    @property
    def geometry_transform_by_id(self) -> MappingProxyType[str, GeometryTransform]:
        cached = self._geometry_transform_by_id_cache
        if cached is not None:
            return cached
        transforms = self.geometry_transforms.transforms
        value = MappingProxyType({item.geometry_id: item for item in transforms})
        with self._lock:
            if self._geometry_transform_by_id_cache is None:
                self._geometry_transform_by_id_cache = value
            return cast(MappingProxyType[str, GeometryTransform], self._geometry_transform_by_id_cache)


@dataclass(frozen=True, slots=True)
class _FramePoseRecord:
    frame_id: str
    world_pose: Pose


def _composite_generation(current: _MappedPlanningComposite | _PatchedPlanningComposite) -> int:
    if type(current) is _PatchedPlanningComposite:
        return current.generation
    return current.scene_state.generation


def _composite_sequence(current: _MappedPlanningComposite | _PatchedPlanningComposite) -> int:
    if type(current) is _PatchedPlanningComposite:
        return current.sequence
    return current.scene_state.sequence


def _composite_sim_tick(current: _MappedPlanningComposite | _PatchedPlanningComposite) -> int:
    if type(current) is _PatchedPlanningComposite:
        return current.sim_tick
    return current.scene_state.sim_tick


def _composite_sim_time_s(current: _MappedPlanningComposite | _PatchedPlanningComposite) -> float:
    if type(current) is _PatchedPlanningComposite:
        return current.sim_time_s
    return current.scene_state.sim_time_s


def _composite_captured_monotonic_ns(
    current: _MappedPlanningComposite | _PatchedPlanningComposite,
) -> int:
    if type(current) is _PatchedPlanningComposite:
        return current._captured_monotonic_ns
    return current.scene_state.captured_monotonic_ns


def _composite_world_revision(current: _MappedPlanningComposite | _PatchedPlanningComposite) -> int:
    if type(current) is _PatchedPlanningComposite:
        return current.world_revision
    return current.scene_state.world_revision


def _composite_transform_revision(current: _MappedPlanningComposite | _PatchedPlanningComposite) -> int:
    if type(current) is _PatchedPlanningComposite:
        return current.transform_revision
    if current.transform_revision is not None:
        return current.transform_revision
    return current.geometry_transforms.transform_revision


def _composite_attachment_revision(current: _MappedPlanningComposite | _PatchedPlanningComposite) -> int:
    if type(current) is _PatchedPlanningComposite:
        return current.attachment_revision
    return current.scene_state.attachment_revision


def _composite_frame_world_pose(
    current: _MappedPlanningComposite | _PatchedPlanningComposite,
    frame_id: str,
) -> Pose | None:
    if type(current) is _PatchedPlanningComposite:
        return current.frame_world_pose(frame_id)
    return current.frame_world_poses.get(frame_id)


def _composite_geometry_transform(
    current: _MappedPlanningComposite | _PatchedPlanningComposite,
    geometry_id: str,
) -> GeometryTransform | None:
    if type(current) is _PatchedPlanningComposite:
        return current.geometry_transform(geometry_id)
    return current.geometry_transform_by_id.get(geometry_id)


def _dynamic_store_from_mapped(current: _MappedPlanningComposite) -> _MappedDynamicStore:
    frame_poses = tuple(
        _FramePoseRecord(frame_id, current.frame_world_poses[frame_id])
        for frame_id in sorted(current.frame_world_poses)
    )
    return _MappedDynamicStore(
        _PersistentRecordTable.from_records(current.scene_state.entity_states, "entity_id"),
        _PersistentRecordTable.from_records(current.scene_state.link_states, "link_id"),
        _PersistentRecordTable.from_records(current.scene_state.articulation_states, "entity_id"),
        _PersistentRecordTable.from_records(frame_poses, "frame_id"),
        _PersistentRecordTable.from_records(current.geometry_transforms.transforms, "geometry_id"),
        _PersistentRecordMap.from_records(current.scene_state.attachments, "attachment_id"),
        _PersistentRecordMap.from_records(current.geometry_transforms.attachments, "attachment_id"),
    )


@dataclass(frozen=True, slots=True)
class _ChangedEnvelope:
    generation: int
    sim_tick: int
    sim_time_s: float
    base_sequence: int
    sequence: int
    previous_world_revision: int
    world_revision: int
    previous_catalog_revision: int
    catalog_revision: int
    previous_geometry_revision: int
    geometry_revision: int
    previous_transform_revision: int
    transform_revision: int
    previous_attachment_revision: int
    attachment_revision: int


def _changed_update_kind(update: object) -> str | None:
    kind = getattr(update, "kind", None)
    value = getattr(kind, "value", kind)
    if type(value) is not str:
        return None
    normalized = value.lower()
    aliases = {
        "attachment": "attachment_patch",
        "state": "state_patch",
    }
    normalized = aliases.get(normalized, normalized)
    return normalized if normalized in {
        "unchanged",
        "state_patch",
        "attachment_patch",
        "structural",
        "resync",
    } else None


def _changed_attr(value: object, *names: str) -> object:
    for name in names:
        if hasattr(value, name):
            return getattr(value, name)
    raise RuntimeError(f"changed planning update is missing {names[0]}")


def _exact_changed_int(value: object, label: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise RuntimeError(f"changed planning {label} is invalid")
    return value


def _changed_update_envelope(
    update: object,
    previous: _MappedPlanningComposite | _PatchedPlanningComposite,
    plan: ExecutionPlan,
) -> _ChangedEnvelope:
    envelope = getattr(update, "envelope", update)
    run_id = _changed_attr(envelope, "run_id")
    plan_digest = _changed_attr(envelope, "plan_digest")
    provider_id = _changed_attr(envelope, "provider_id")
    world_id = _changed_attr(envelope, "world_id")
    environment_index = _changed_attr(envelope, "environment_index")
    generation = _exact_changed_int(_changed_attr(envelope, "generation"), "generation", minimum=1)
    base_sequence = _exact_changed_int(
        _changed_attr(envelope, "base_sequence"), "base_sequence", minimum=1
    )
    sequence = _exact_changed_int(_changed_attr(envelope, "sequence"), "sequence", minimum=1)
    sim_tick = _exact_changed_int(_changed_attr(envelope, "sim_tick", "step_index"), "sim_tick")
    sim_time_value = _changed_attr(envelope, "sim_time_s", "sim_time_seconds")
    if type(sim_time_value) not in (int, float) or not math.isfinite(float(sim_time_value)):
        raise RuntimeError("changed planning sim_time_s is invalid")
    sim_time_s = float(sim_time_value)
    if (
        run_id != previous.scene_catalog.run_id
        or plan_digest != plan.digest
        or provider_id != previous.provider_id
        or world_id != previous.world_id
        or environment_index != previous.environment_index
        or generation != _composite_generation(previous)
        or base_sequence != _composite_sequence(previous)
        or sequence < base_sequence
    ):
        raise RuntimeError("changed planning identity or sequence continuity is invalid")

    previous_world_revision = _exact_changed_int(
        _changed_attr(envelope, "previous_world_revision"), "previous_world_revision", minimum=1
    )
    world_revision = _exact_changed_int(
        _changed_attr(envelope, "world_revision", "current_world_revision"),
        "world_revision",
        minimum=1,
    )
    previous_catalog_revision = _exact_changed_int(
        _changed_attr(envelope, "previous_catalog_revision"), "previous_catalog_revision", minimum=1
    )
    catalog_revision = _exact_changed_int(
        _changed_attr(envelope, "catalog_revision", "current_catalog_revision"),
        "catalog_revision",
        minimum=1,
    )
    previous_geometry_revision = _exact_changed_int(
        _changed_attr(envelope, "previous_geometry_revision"), "previous_geometry_revision", minimum=1
    )
    geometry_revision = _exact_changed_int(
        _changed_attr(envelope, "geometry_revision", "current_geometry_revision"),
        "geometry_revision",
        minimum=1,
    )
    previous_transform_revision = _exact_changed_int(
        _changed_attr(envelope, "previous_transform_revision"), "previous_transform_revision", minimum=1
    )
    transform_revision = _exact_changed_int(
        _changed_attr(envelope, "transform_revision", "current_transform_revision"),
        "transform_revision",
        minimum=1,
    )
    previous_attachment_revision = _exact_changed_int(
        _changed_attr(envelope, "previous_attachment_revision"),
        "previous_attachment_revision",
        minimum=1,
    )
    attachment_revision = _exact_changed_int(
        _changed_attr(envelope, "attachment_revision", "current_attachment_revision"),
        "attachment_revision",
        minimum=1,
    )
    if (
        previous_world_revision != _composite_world_revision(previous)
        or previous_catalog_revision != previous.scene_catalog.catalog_revision
        or previous_geometry_revision != previous.geometry_catalog.geometry_revision
        or previous_transform_revision != _composite_transform_revision(previous)
        or previous_attachment_revision != _composite_attachment_revision(previous)
        or catalog_revision != previous.scene_catalog.catalog_revision
        or geometry_revision != previous.geometry_catalog.geometry_revision
        or min(
            world_revision - previous_world_revision,
            transform_revision - previous_transform_revision,
            attachment_revision - previous_attachment_revision,
        )
        < 0
    ):
        raise RuntimeError("changed planning revision continuity is invalid")
    raw_catalog_digest = getattr(envelope, "catalog_content_sha256", previous.raw_catalog_content_sha256)
    previous_raw_catalog_digest = getattr(
        envelope,
        "previous_catalog_content_sha256",
        previous.raw_catalog_content_sha256,
    )
    if (
        previous_raw_catalog_digest != previous.raw_catalog_content_sha256
        or raw_catalog_digest != previous.raw_catalog_content_sha256
    ):
        raise RuntimeError("changed planning update changed static catalog content")
    return _ChangedEnvelope(
        generation,
        sim_tick,
        sim_time_s,
        base_sequence,
        sequence,
        previous_world_revision,
        world_revision,
        previous_catalog_revision,
        catalog_revision,
        previous_geometry_revision,
        geometry_revision,
        previous_transform_revision,
        transform_revision,
        previous_attachment_revision,
        attachment_revision,
    )


def _patch_records(patch: object | None, *names: str) -> tuple[object, ...]:
    if patch is None:
        return ()
    value = _changed_attr(patch, *names)
    if type(value) is not tuple:
        raise RuntimeError("changed planning patch records must be an exact tuple")
    return value


def _map_changed_entity_states(
    patch: object | None,
    entity_ids: MappingProxyType[str, str],
    world_frame_id: str,
) -> tuple[EntityState, ...]:
    values = tuple(
        EntityState(
            entity_ids[item.entity_id],
            _map_pose(item.pose, world_frame_id),
            _map_twist(item.twist, world_frame_id),
        )
        for item in _patch_records(patch, "entities", "entity_states")
    )
    return tuple(sorted(values, key=lambda item: item.entity_id))


def _map_changed_link_states(patch: object | None, world_frame_id: str) -> tuple[LinkState, ...]:
    values = tuple(
        LinkState(item.link_id, _map_pose(item.pose, world_frame_id), _map_twist(item.twist, world_frame_id))
        for item in _patch_records(patch, "links", "link_states")
    )
    return tuple(sorted(values, key=lambda item: item.link_id))


def _map_changed_articulation_states(
    patch: object | None,
    entity_ids: MappingProxyType[str, str],
) -> tuple[ArticulationState, ...]:
    values = tuple(
        ArticulationState(
            entity_ids[item.entity_id],
            item.joint_ids,
            item.positions,
            item.velocities,
            item.position_units,
            tuple("m/s" if unit == "m" else "rad/s" for unit in item.position_units),
        )
        for item in _patch_records(patch, "articulations", "articulation_states")
    )
    return tuple(sorted(values, key=lambda item: item.entity_id))


def _map_changed_frame_poses(patch: object | None, world_frame_id: str) -> tuple[_FramePoseRecord, ...]:
    values = tuple(
        _FramePoseRecord(item.frame_id, _map_pose(item.world_pose, world_frame_id))
        for item in _patch_records(patch, "frames", "frame_transforms")
    )
    return tuple(sorted(values, key=lambda item: item.frame_id))


def _map_changed_geometry_transforms(
    patch: object | None,
    world_frame_id: str,
) -> tuple[GeometryTransform, ...]:
    values = tuple(
        GeometryTransform(item.geometry_id, _map_pose(item.world_pose, world_frame_id))
        for item in _patch_records(patch, "geometry_transforms", "transforms")
    )
    return tuple(sorted(values, key=lambda item: item.geometry_id))


def _map_changed_attachments(
    patch: object | None,
    entity_ids: MappingProxyType[str, str],
) -> tuple[tuple[AttachmentState, ...], tuple[GeometryAttachmentRecord, ...], tuple[str, ...]]:
    if patch is None:
        return (), (), ()
    raw_upserts = _patch_records(patch, "upserted", "attachments", "upserted_attachments")
    removed = _changed_attr(patch, "removed_attachment_ids", "removed_ids")
    if type(removed) is not tuple or any(type(item) is not str or not item for item in removed):
        raise RuntimeError("changed planning removed attachment IDs are invalid")
    if tuple(sorted(set(removed))) != removed:
        raise RuntimeError("changed planning removed attachment IDs must be canonical")
    scene = tuple(
        sorted(
            (_map_scene_attachment(item, entity_ids) for item in raw_upserts),
            key=lambda item: item.attachment_id,
        )
    )
    geometry = tuple(
        sorted(
            (_map_geometry_attachment(item, entity_ids) for item in raw_upserts),
            key=lambda item: item.attachment_id,
        )
    )
    return scene, geometry, removed


@dataclass(frozen=True, slots=True)
class _LockedPlanningFrameIntent:
    kind: FrameKind
    owner_link_name: str | None


@dataclass(frozen=True, slots=True)
class _CompiledGeometryBatchSelection:
    geometry_ids: tuple[str, ...]
    cache_key: tuple[object, ...]


@dataclass(frozen=True, slots=True)
class _CompiledGeometryBatchRead:
    requests: tuple[GeometryResourceReadRequest, ...]
    prepared: tuple[tuple[GeometryResourceReadRequest, tuple[int, int]], ...]
    raw_spans: tuple[_RawPlanningResourceSpan, ...]
    logical_bytes: int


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
        "_use_direct_change",
    )

    def __init__(
        self,
        *,
        service: str,
        capacity: int,
        initial: _MappedPlanningComposite,
        make_delta: Any,
        discard: Any,
        use_direct_change: bool = False,
    ) -> None:
        _subscription_capacity(capacity)
        self._service = service
        self._condition = threading.Condition()
        self._items: deque[_DeltaT] = deque(maxlen=capacity)
        self._last = initial
        self._make_delta = make_delta
        self._discard = discard
        self._use_direct_change = use_direct_change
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
            if (
                type(current) is _PatchedPlanningComposite
                and self._service in current.change_set.resync_services
            ):
                delta = cast(_DeltaT, _resync_delta_fast(self._service, previous))
            elif self._use_direct_change and type(current) is _PatchedPlanningComposite:
                delta = cast(_DeltaT | None, getattr(current.change_set, f"{self._service}_delta"))
            else:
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
                self._items.append(cast(_DeltaT, _resync_delta_fast(self._service, previous)))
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

    def _terminate_resync(
        self,
        current: _MappedPlanningComposite | _PatchedPlanningComposite | None = None,
    ) -> None:
        with self._condition:
            if self._closed:
                return
            previous = self._last
            if current is not None:
                self._last = current
            self._items.clear()
            self._items.append(cast(_DeltaT, _resync_delta_fast(self._service, previous)))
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


class _SharedGeometryResourceBatch:
    """One retained native-handle batch shared by lightweight public aliases."""

    __slots__ = (
        "_closed",
        "_descriptor_by_id",
        "_descriptors",
        "_generation",
        "_last_read",
        "_last_results",
        "_lock",
        "_raw",
        "_resources",
        "_result_cache_limit_bytes",
        "_static_stamp",
    )

    def __init__(
        self,
        *,
        descriptors: tuple[GeometryResourceLeaseDescriptor, ...],
        raw: _RawRoot,
        resources: MappingProxyType[str, _RawPlanningResource],
        static_stamp: tuple[object, ...],
        result_cache_limit_bytes: int,
    ) -> None:
        self._descriptors = descriptors
        self._descriptor_by_id = MappingProxyType({item.geometry_id: item for item in descriptors})
        self._raw = raw
        self._result_cache_limit_bytes = result_cache_limit_bytes
        self._resources: MappingProxyType[str, _RawPlanningResource] | None = resources
        self._static_stamp = static_stamp
        self._generation = descriptors[0].generation if descriptors else raw.generation
        self._lock = threading.Lock()
        self._closed = False
        self._last_read: _CompiledGeometryBatchRead | None = None
        self._last_results: tuple[GeometryResourceReadResult, ...] | None = None

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def static_stamp(self) -> tuple[object, ...]:
        return self._static_stamp

    @property
    def descriptors(self) -> tuple[GeometryResourceLeaseDescriptor, ...]:
        self._validate()
        with self._lock:
            if self._closed:
                self._raise_revoked()
            return self._descriptors

    def _validate(self) -> None:
        with self._lock:
            if self._closed or self._resources is None:
                self._raise_revoked()
            resources = tuple(self._resources.values())
        try:
            validate = getattr(self._raw, "validate_resources", None)
            if callable(validate):
                validate(resources, generation=self._generation)
            else:
                # Compatibility for older private test doubles. Production
                # also checks retained token membership without authority I/O.
                current = self._raw.snapshot(generation=self._generation)
                if self._raw.closed or any(
                    resource.catalog_revision != current.catalog_revision
                    or resource.catalog_content_sha256 != current.catalog_content_sha256
                    or resource.geometry_revision != current.geometry_revision
                    for resource in resources
                ):
                    raise _RawPlanningUnavailableError("geometry resource catalog is stale")
        except (_RawPlanningResourceError, _RawPlanningUnavailableError) as error:
            _scrub(error)
            self.revoke()
            self._raise_revoked()

    def read(self, geometry_id: str, offset: int = 0, length: int | None = None) -> bytes:
        if type(geometry_id) is not str or not geometry_id:
            raise TypeError("geometry_id must be an exact non-empty string")
        descriptor = self._descriptor_by_id.get(geometry_id)
        if descriptor is None:
            raise SceneGeometryError(
                SceneGeometryErrorCode.GEOMETRY_NOT_FOUND,
                "geometry resource is absent from this batch",
                run_id=self._descriptors[0].run_id if self._descriptors else None,
                generation=self._generation or None,
            ) from None
        span = descriptor.read_span(offset, length)
        self._validate()
        with self._lock:
            resources = self._resources
            if self._closed or resources is None:
                self._raise_revoked()
            resource = resources[geometry_id]
        try:
            payload = self._raw.read_resource(
                resource,
                span[0],
                span[1],
                generation=self._generation,
            )
        except _RawPlanningResourceError as error:
            public = _resource_error(error, descriptor.run_id, self._generation)
            _scrub(error)
            raise public from None
        if type(payload) is not bytes or len(payload) != span[1]:
            raise SceneGeometryError(
                SceneGeometryErrorCode.GEOMETRY_HASH_MISMATCH,
                "geometry resource read returned an invalid span",
                run_id=descriptor.run_id,
                generation=self._generation,
            ) from None
        self._validate()
        with self._lock:
            if self._closed:
                self._raise_revoked()
        return payload

    def read_many(
        self,
        requests: tuple[GeometryResourceReadRequest, ...],
        *,
        max_total_bytes: int = GEOMETRY_RESOURCE_BATCH_READ_LIMIT_BYTES,
    ) -> tuple[GeometryResourceReadResult, ...]:
        if type(requests) is not tuple or not requests or len(requests) > _GEOMETRY_BATCH_READ_REQUEST_LIMIT:
            raise TypeError("geometry resource reads must be a non-empty bounded exact tuple")
        if type(max_total_bytes) is not int:
            raise TypeError("max_total_bytes must be an exact integer")
        if not 1 <= max_total_bytes <= GEOMETRY_RESOURCE_BATCH_READ_LIMIT_BYTES:
            raise ValueError("max_total_bytes must be within the 64 MiB batch limit")

        self._validate()
        with self._lock:
            resources = self._resources
            if self._closed or resources is None:
                self._raise_revoked()
            compiled = self._last_read
            # Preserve the O(1) identity fast path. Equivalent fresh tuples
            # require O(N) exact-type validation before invoking equality.
            if (compiled is None or compiled.requests is not requests) and any(
                type(request) is not GeometryResourceReadRequest for request in requests
            ):
                raise TypeError("geometry resource reads must contain exact request values")
            if compiled is not None and (compiled.requests is requests or compiled.requests == requests):
                if compiled.logical_bytes > max_total_bytes:
                    raise ValueError("geometry resource batch read exceeds max_total_bytes")
                cached_results = self._last_results
                if cached_results is not None:
                    return cached_results
            else:
                prepared: list[tuple[GeometryResourceReadRequest, tuple[int, int]]] = []
                raw_spans: list[_RawPlanningResourceSpan] = []
                logical_bytes = 0
                for request in requests:
                    if type(request) is not GeometryResourceReadRequest:
                        raise TypeError("geometry resource reads must contain exact request values")
                    descriptor = self._descriptor_by_id.get(request.geometry_id)
                    if descriptor is None:
                        raise SceneGeometryError(
                            SceneGeometryErrorCode.GEOMETRY_NOT_FOUND,
                            "geometry resource is absent from this batch",
                            run_id=self._descriptors[0].run_id if self._descriptors else None,
                            generation=self._generation or None,
                        ) from None
                    span = descriptor.read_span(request.offset, request.length)
                    logical_bytes += span[1]
                    if logical_bytes > max_total_bytes:
                        raise ValueError("geometry resource batch read exceeds max_total_bytes")
                    prepared.append((request, span))
                    raw_spans.append(
                        _RawPlanningResourceSpan(resources[request.geometry_id], span[0], span[1])
                    )
                compiled = _CompiledGeometryBatchRead(
                    requests,
                    tuple(prepared),
                    tuple(raw_spans),
                    logical_bytes,
                )
                # Retain only the last plan/result: identity or equivalent
                # request values reuse its raw spans without growing a map.
                self._last_read = compiled
                self._last_results = None
        try:
            payloads = self._raw.read_resources(
                compiled.raw_spans,
                generation=self._generation,
            )
        except _RawPlanningResourceError as error:
            descriptor = self._descriptors[0] if self._descriptors else None
            public = _resource_error(
                error,
                descriptor.run_id if descriptor is not None else self._raw.run_id,
                self._generation,
            )
            _scrub(error)
            raise public from None
        if (
            type(payloads) is not tuple
            or len(payloads) != len(compiled.prepared)
            or any(
                type(payload) is not bytes or len(payload) != span[1]
                for (_, span), payload in zip(compiled.prepared, payloads, strict=True)
            )
        ):
            raise SceneGeometryError(
                SceneGeometryErrorCode.GEOMETRY_HASH_MISMATCH,
                "geometry resource batch read returned invalid spans",
                run_id=self._descriptors[0].run_id if self._descriptors else None,
                generation=self._generation or None,
            ) from None
        results = tuple(
            GeometryResourceReadResult(request, payload)
            for (request, _), payload in zip(compiled.prepared, payloads, strict=True)
        )
        self._validate()
        with self._lock:
            if self._closed:
                self._raise_revoked()
            if (
                self._last_read is compiled
                and compiled.logical_bytes <= self._result_cache_limit_bytes
            ):
                self._last_results = results
        return results

    def revoke(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            resources = self._resources
            self._resources = None
            self._last_read = None
            self._last_results = None
        if resources is None:
            return
        close_many = getattr(self._raw, "close_resources", None)
        if callable(close_many):
            try:
                close_many(tuple(resources.values()), generation=self._generation)
            except BaseException as error:
                _scrub(error)
            return
        for resource in resources.values():
            try:
                self._raw.close_resource(resource, generation=self._generation)
            except BaseException as error:
                _scrub(error)

    def _raise_revoked(self) -> None:
        run_id = self._descriptors[0].run_id if self._descriptors else None
        raise SceneGeometryError(
            SceneGeometryErrorCode.RESOURCE_LEASE_REVOKED,
            "geometry resource batch is closed or revoked",
            run_id=run_id,
            generation=self._generation or None,
        ) from None


class _ProviderGeometryResourceBatch:
    """One closeable alias over provider-owned shared batch content."""

    __slots__ = ("_closed", "_discard", "_lock", "_owns_shared", "_shared")

    def __init__(
        self,
        shared: _SharedGeometryResourceBatch,
        *,
        owns_shared: bool,
        discard: Any,
    ) -> None:
        self._shared = shared
        self._owns_shared = owns_shared
        self._discard = discard
        self._lock = threading.Lock()
        self._closed = False

    @property
    @_contain_public_planning_errors
    def descriptors(self) -> tuple[GeometryResourceLeaseDescriptor, ...]:
        with self._lock:
            if self._closed:
                self._raise_revoked()
        return self._shared.descriptors

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed or self._shared.closed

    @_contain_public_planning_errors
    def read(self, geometry_id: str, offset: int = 0, length: int | None = None) -> bytes:
        with self._lock:
            if self._closed:
                self._raise_revoked()
        result = self._shared.read(geometry_id, offset, length)
        with self._lock:
            if self._closed:
                self._raise_revoked()
        return result

    @_contain_public_planning_errors
    def read_many(
        self,
        requests: tuple[GeometryResourceReadRequest, ...],
        *,
        max_total_bytes: int = GEOMETRY_RESOURCE_BATCH_READ_LIMIT_BYTES,
    ) -> tuple[GeometryResourceReadResult, ...]:
        with self._lock:
            if self._closed:
                self._raise_revoked()
        result = self._shared.read_many(requests, max_total_bytes=max_total_bytes)
        with self._lock:
            if self._closed:
                self._raise_revoked()
        return result

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            owns_shared = self._owns_shared
        if owns_shared:
            self._discard(self._shared)

    def _raise_revoked(self) -> None:
        descriptors = self._shared.descriptors
        raise SceneGeometryError(
            SceneGeometryErrorCode.RESOURCE_LEASE_REVOKED,
            "geometry resource batch alias is closed",
            run_id=descriptors[0].run_id if descriptors else None,
            generation=descriptors[0].generation if descriptors else None,
        ) from None


class ApplicationPlanningReadProvider:
    """Map one demanded raw root on a dedicated non-authority worker."""

    __slots__ = (
        "_batch_lock",
        "_capture_update",
        "_closed",
        "_condition",
        "_current",
        "_dynamic",
        "_failure",
        "_geometry_batch_cache",
        "_geometry_batch_cache_handle_count",
        "_geometry_batch_contents",
        "_geometry_batch_selections",
        "_geometry_capabilities",
        "_geometry_query_entities",
        "_history",
        "_plan",
        "_planning_frame_intents",
        "_raw",
        "_resources",
        "_subscribe_updates",
        "_subscription",
        "_subscriptions",
        "_thread",
        "_validated_resource_bindings",
    )

    def __init__(self, plan: ExecutionPlan, raw_root: _RawRoot) -> None:
        if type(plan) is not ExecutionPlan:
            raise TypeError("application planning mapper requires an exact ExecutionPlan")
        _validate_raw_root(raw_root, plan)
        self._plan = plan
        self._planning_frame_intents = _locked_planning_frame_intents(plan)
        self._raw = raw_root
        capture_update = getattr(raw_root, "capture_update", None)
        self._capture_update = capture_update if callable(capture_update) else None
        subscribe_updates = getattr(raw_root, "subscribe_updates", None)
        self._subscribe_updates = subscribe_updates if callable(subscribe_updates) else None
        self._batch_lock = threading.Lock()
        self._condition = threading.Condition()
        self._current: _MappedPlanningComposite | _PatchedPlanningComposite | None = None
        self._dynamic: _MappedDynamicStore | None = None
        self._history: deque[_MappedPlanningComposite | _PatchedPlanningComposite] = deque(
            maxlen=_MAPPER_HISTORY_CAPACITY
        )
        self._failure: RuntimeError | None = None
        supported = tuple(
            item for item in sorted(GeometryRepresentation, key=str) if item is not GeometryRepresentation.HEIGHTFIELD
        )
        self._geometry_capabilities = GeometryCapabilities(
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
        self._geometry_batch_cache: dict[tuple[object, ...], _SharedGeometryResourceBatch] = {}
        self._geometry_batch_cache_handle_count = 0
        self._geometry_batch_contents: set[_SharedGeometryResourceBatch] = set()
        self._geometry_batch_selections: dict[
            tuple[object, ...], _CompiledGeometryBatchSelection
        ] = {}
        self._geometry_query_entities: dict[GeometryQuery, frozenset[str]] = {}
        self._validated_resource_bindings: set[tuple[object, ...]] = set()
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
        return self._geometry_capabilities

    def capture_composite(self) -> _MappedPlanningComposite | _PatchedPlanningComposite:
        """Refresh and return one immutable publication for coherent capture.

        Refresh is demand-only and executes through the raw authority mailbox.
        All returned members were validated as one raw publication before it
        was installed as ``_current``.
        """

        return self._refresh_current("planning.capture")

    @_contain_public_planning_errors
    def scene_catalog(self, query: SceneQuery | None = None) -> SceneCatalogSnapshot:
        current = self._refresh_current("scene")
        if query is None:
            return current.scene_catalog
        return _filter_scene(current.scene_catalog, current.scene_state, query)[0]

    @_contain_public_planning_errors
    def scene_state(self, query: SceneQuery | None = None) -> SceneStateSnapshot:
        current = self._refresh_current("scene")
        return _filter_scene(current.scene_catalog, current.scene_state, query)[1]

    def _pose_catalog_for_scope(self) -> SceneCatalogSnapshot:
        """Read immutable admitted topology, without refreshing dynamic planning."""
        with self._condition:
            if self._closed or self._failure is not None or self._current is None:
                raise SceneQueryError(SceneQueryErrorCode.SERVICE_REVOKED, "scene pose provider is unavailable")
            return self._current.scene_catalog

    @_contain_public_planning_errors
    def scene_pose_state(self, query: SceneQuery | None = None) -> ScenePoseSnapshot:
        with self._condition:
            current = self._current
            closed = self._closed
            failed = self._failure is not None
        if current is None or closed or failed:
            raise SceneQueryError(SceneQueryErrorCode.SERVICE_REVOKED, "scene pose provider is closed or unavailable")
        try:
            reader = getattr(self._raw, "capture_poses", None)
            if not callable(reader):
                raise _RawPlanningUnavailableError("pose extension is unavailable")
            raw = reader(generation=current.scene_catalog.generation)
        except _RawPlanningUnavailableError:
            raise SceneQueryError(SceneQueryErrorCode.SERVICE_ACCESS_DENIED,
                                  "backend scene pose capture is unavailable") from None
        if type(raw) is not _RawScenePoseSnapshot:
            raise SceneQueryError(SceneQueryErrorCode.SERVICE_ACCESS_DENIED, "invalid scene pose envelope")
        state = cast(Any, raw.state)
        try:
            identity = (raw.run_id, raw.generation, state.catalog_revision, state.catalog_content_sha256,
                        state.provider_id, state.world_id, state.generation, state.environment_index,
                        state.world_frame_id, state.tick.step_index, state.tick.sim_time_seconds)
        except (AttributeError, TypeError):
            raise SceneQueryError(SceneQueryErrorCode.SERVICE_ACCESS_DENIED, "invalid scene pose identity") from None
        if identity != (
            self.run_id, current.scene_catalog.generation,
            current.scene_catalog.catalog_revision, current.raw_catalog_content_sha256,
            current.provider_id, current.world_id, current.scene_catalog.generation, current.environment_index,
            current.world_frame_id, raw.sim_tick, raw.sim_time_s,
        ):
            raise SceneQueryError(
                SceneQueryErrorCode.STALE_GENERATION, "scene pose catalog changed or identity is stale",
            )
        if (
            tuple(item.entity_id for item in state.entities) != tuple(sorted(current.raw_entity_ids))
            or tuple(item.link_id for item in state.links)
            != tuple(item.link_id for item in current.scene_catalog.links)
        ):
            raise SceneQueryError(SceneQueryErrorCode.SERVICE_ACCESS_DENIED, "scene pose coverage is incomplete")
        selected, _ = _filter_scene(current.scene_catalog, current.scene_state, query)
        entities = frozenset(item.entity_id for item in selected.entities)
        links = frozenset(item.link_id for item in selected.links)
        entity_states = tuple(sorted((
            EntityState(current.raw_entity_ids[item.entity_id],
                        _map_pose(item.pose, current.world_frame_id), _map_twist(item.twist, current.world_frame_id))
            for item in state.entities if current.raw_entity_ids[item.entity_id] in entities
        ), key=lambda item: item.entity_id))
        link_states = tuple(
            LinkState(item.link_id, _map_pose(item.pose, current.world_frame_id),
                      _map_twist(item.twist, current.world_frame_id))
            for item in state.links if item.link_id in links
        )
        if tuple(item.entity_id for item in entity_states) != tuple(item.entity_id for item in selected.entities) or (
            tuple(item.link_id for item in link_states) != tuple(item.link_id for item in selected.links)
        ):
            raise SceneQueryError(SceneQueryErrorCode.SERVICE_ACCESS_DENIED, "scene pose coverage is incomplete")
        result = ScenePoseSnapshot(raw.run_id, raw.generation, raw.sim_tick, raw.sim_time_s,
                                   raw.captured_monotonic_ns, selected.catalog_revision, selected.content_sha256,
                                   entity_states, link_states)
        current_generation = self.generation
        with self._condition:
            latest = self._current
            if self._closed or self._failure is not None or latest is None:
                raise SceneQueryError(SceneQueryErrorCode.SERVICE_REVOKED,
                                      "scene pose provider became unavailable during the read")
            if current_generation != raw.generation or (
                latest.scene_catalog.generation, latest.scene_catalog.catalog_revision,
                latest.raw_catalog_content_sha256,
            ) != (
                current.scene_catalog.generation, current.scene_catalog.catalog_revision,
                current.raw_catalog_content_sha256,
            ):
                raise SceneQueryError(SceneQueryErrorCode.STALE_GENERATION,
                                      "scene pose provider changed catalog during the read")
        return result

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
        current_generation = _composite_generation(current)
        if generation is not None and generation != current_generation:
            raise FrameQueryError(
                FrameQueryErrorCode.STALE_GENERATION,
                "requested frame generation is stale",
                run_id=self.run_id,
                generation=current_generation,
            ) from None
        target_pose = _composite_frame_world_pose(current, target_frame)
        source_pose = _composite_frame_world_pose(current, source_frame)
        if target_pose is None or source_pose is None:
            raise FrameQueryError(
                FrameQueryErrorCode.FRAME_NOT_FOUND,
                "requested frame is absent from the current catalog",
                run_id=self.run_id,
                generation=current_generation,
            ) from None
        return TransformStamped(
            run_id=current.scene_catalog.run_id,
            generation=current_generation,
            sim_tick=_composite_sim_tick(current),
            sim_time_s=_composite_sim_time_s(current),
            sequence=_composite_sequence(current),
            captured_monotonic_ns=_composite_captured_monotonic_ns(current),
            world_revision=_composite_world_revision(current),
            catalog_revision=current.frame_catalog.catalog_revision,
            catalog_content_sha256=current.frame_catalog.content_sha256,
            transform_revision=_composite_transform_revision(current),
            target_frame=target_frame,
            source_frame=source_frame,
            target_T_source=_relative_pose(target_pose, source_pose, target_frame),
        )

    @_contain_public_planning_errors
    def geometry_catalog(self, query: GeometryQuery | None = None) -> GeometryCatalogSnapshot:
        current = self._refresh_current("geometry")
        if query is None:
            return current.geometry_catalog
        return _filter_geometry_catalog(current, query)

    @_contain_public_planning_errors
    def geometry_transforms(self, query: GeometryQuery | None = None) -> GeometryTransformSnapshot:
        current = self._refresh_current("geometry")
        if query is None:
            return current.geometry_transforms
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
            use_direct_change=query is None,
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
            use_direct_change=query is None,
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
            use_direct_change=query is None,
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

    @_contain_public_planning_errors_async
    async def resolve_geometry_many(
        self,
        geometry_ids: tuple[str, ...] | None = None,
        query: GeometryQuery | None = None,
    ) -> _ProviderGeometryResourceBatch:
        if query is not None and type(query) is not GeometryQuery:
            raise TypeError("geometry query must be an exact GeometryQuery or None")
        if geometry_ids is not None and type(geometry_ids) is not tuple:
            raise TypeError("geometry_ids must be an exact tuple or None")
        return await asyncio.to_thread(
            self._resolve_geometry_many_sync,
            geometry_ids,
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
        with self._condition:
            previous = self._current
        mapped = _map_planning_snapshot(
            publication,
            self._plan,
            self._planning_frame_intents,
            previous=previous,
        )
        current = self._install_mapped(mapped)
        if _composite_generation(current) != generation:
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
        self._revoke_geometry_batches_except(None)
        if subscription is not None:
            try:
                subscription.close()
            except BaseException as error:
                _scrub(error)
        if self._thread is not threading.current_thread():
            self._thread.join(timeout=5.0)
        with self._condition:
            self._current = None
            self._dynamic = None
            self._geometry_query_entities.clear()
            self._validated_resource_bindings.clear()
            self._history.clear()

    def _new_subscription(
        self,
        service: str,
        capacity: int,
        make_delta: Any,
        *,
        use_direct_change: bool = False,
    ) -> _MappedSubscription[Any]:
        _subscription_capacity(capacity)
        current = self._refresh_current(service)
        subscription = _MappedSubscription(
            service=service,
            capacity=capacity,
            initial=current,
            make_delta=make_delta,
            discard=self._discard_subscription,
            use_direct_change=use_direct_change,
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
                    use_direct_change=use_direct_change,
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

    def _discard_batch_content(self, shared: _SharedGeometryResourceBatch) -> None:
        with self._batch_lock:
            self._geometry_batch_contents.discard(shared)
        shared.revoke()

    def _revoke_geometry_batches_except(
        self,
        current: _MappedPlanningComposite | None,
    ) -> None:
        retained_stamp = (
            None
            if current is None
            else (
                current.geometry_catalog.generation,
                current.geometry_catalog.catalog_revision,
                current.geometry_catalog.geometry_revision,
                current.geometry_catalog.content_sha256,
            )
        )
        with self._batch_lock:
            stale = tuple(
                shared
                for shared in self._geometry_batch_contents
                if retained_stamp is None or shared.static_stamp != retained_stamp
            )
            for shared in stale:
                self._geometry_batch_contents.discard(shared)
            self._geometry_batch_cache = {
                key: shared
                for key, shared in self._geometry_batch_cache.items()
                if retained_stamp is not None and shared.static_stamp == retained_stamp
            }
            self._geometry_batch_cache_handle_count = sum(
                len(shared._descriptors) for shared in self._geometry_batch_cache.values()
            )
            self._geometry_batch_selections = {
                key: selection
                for key, selection in self._geometry_batch_selections.items()
                if retained_stamp is not None and key[:4] == retained_stamp
            }
        for shared in stale:
            shared.revoke()

    def _resolve_geometry_many_sync(
        self,
        geometry_ids: tuple[str, ...] | None,
        query: GeometryQuery | None,
    ) -> _ProviderGeometryResourceBatch:
        current = self._refresh_current("geometry")
        with self._batch_lock:
            selection = self._compile_geometry_batch_selection(current, geometry_ids, query)
            batch_key = (
                current.geometry_catalog.generation,
                current.geometry_catalog.catalog_revision,
                current.geometry_catalog.geometry_revision,
                current.geometry_catalog.content_sha256,
                *selection.cache_key,
            )
            shared = self._geometry_batch_cache.get(batch_key)
            if shared is not None and not shared.closed:
                try:
                    shared._validate()
                except SceneGeometryError:
                    pass  # A revoked token is reopened against this catalog.
                else:
                    return _ProviderGeometryResourceBatch(
                        shared,
                        owns_shared=False,
                        discard=self._discard_batch_content,
                    )
            if shared is not None:
                self._geometry_batch_cache.pop(batch_key)
                self._geometry_batch_cache_handle_count -= len(shared._descriptors)
                self._geometry_batch_contents.discard(shared)

            canonical_all = selection.cache_key == ("all",)
            shared = self._open_geometry_batch(
                current,
                selection.geometry_ids,
                result_cache_limit_bytes=(
                    _CANONICAL_GEOMETRY_BATCH_RESULT_CACHE_LIMIT_BYTES
                    if canonical_all
                    else _GEOMETRY_BATCH_RESULT_CACHE_LIMIT_BYTES
                ),
            )
            with self._condition:
                latest = self._current
                valid = (
                    not self._closed
                    and self._failure is None
                    and latest is not None
                    and latest.geometry_catalog is current.geometry_catalog
                )
            if not valid:
                shared.revoke()
                raise SceneGeometryError(
                    SceneGeometryErrorCode.PLANNING_INPUT_STALE,
                    "geometry catalog changed while the resource batch was resolved",
                    run_id=self.run_id,
                    generation=_composite_generation(current),
                ) from None

            cacheable = bool(
                len(self._geometry_batch_cache) < _GEOMETRY_BATCH_CACHE_CAPACITY
                and self._geometry_batch_cache_handle_count + len(selection.geometry_ids)
                <= _GEOMETRY_BATCH_CACHE_HANDLE_CAPACITY
                # Reserve worst-case payload retention at admission, including
                # catalogs briefly overlapping a concurrent revision change.
                and sum(item._result_cache_limit_bytes for item in self._geometry_batch_cache.values())
                + shared._result_cache_limit_bytes <= _GEOMETRY_BATCH_CACHE_RESULT_CAPACITY_BYTES
            )
            self._geometry_batch_contents.add(shared)
            if cacheable:
                self._geometry_batch_cache[batch_key] = shared
                self._geometry_batch_cache_handle_count += len(selection.geometry_ids)
            else:
                # Caller-owned fallback leases do not reserve provider payload
                # cache space; their reads remain correct without retention.
                shared._result_cache_limit_bytes = 0
            return _ProviderGeometryResourceBatch(
                shared,
                owns_shared=not cacheable,
                discard=self._discard_batch_content,
            )

    def _compile_geometry_batch_selection(
        self,
        current: _MappedPlanningComposite,
        geometry_ids: tuple[str, ...] | None,
        query: GeometryQuery | None,
    ) -> _CompiledGeometryBatchSelection:
        static_stamp: tuple[object, ...] = (
            current.geometry_catalog.generation,
            current.geometry_catalog.catalog_revision,
            current.geometry_catalog.geometry_revision,
            current.geometry_catalog.content_sha256,
        )
        if geometry_ids is None and query is None:
            return _CompiledGeometryBatchSelection(
                current.resource_geometry_ids,
                ("all",),
            )
        if geometry_ids is None:
            assert query is not None
            selection_key = (*static_stamp, "query", query)
            cached = self._geometry_batch_selections.get(selection_key)
            if cached is not None:
                return cached
            query_entities = self._compiled_geometry_query_entities(query)
            selected = tuple(
                entry.geometry_id
                for entry in current.geometry_catalog.entries
                if entry.resource_id is not None
                and _geometry_entry_matches_query(current, entry, query, query_entities)
            )
            compiled = _CompiledGeometryBatchSelection(selected, ("query", query))
            if len(self._geometry_batch_selections) >= _COMPILED_GEOMETRY_QUERY_CAPACITY:
                self._geometry_batch_selections.clear()
            self._geometry_batch_selections[selection_key] = compiled
            return compiled

        if any(type(item) is not str or not item for item in geometry_ids):
            raise TypeError("geometry_ids must contain exact non-empty strings")
        if len(set(geometry_ids)) != len(geometry_ids):
            raise ValueError("geometry_ids must be unique")
        query_entities = self._compiled_geometry_query_entities(query)
        for geometry_id in geometry_ids:
            entry = current.geometry_by_id.get(geometry_id)
            if (
                entry is None
                or entry.resource_id is None
                or not _geometry_entry_matches_query(current, entry, query, query_entities)
            ):
                raise SceneGeometryError(
                    SceneGeometryErrorCode.GEOMETRY_NOT_FOUND,
                    "requested geometry is absent from the scoped resource catalog",
                    run_id=self.run_id,
                    generation=_composite_generation(current),
                ) from None
        return _CompiledGeometryBatchSelection(geometry_ids, ("explicit", geometry_ids))

    def _open_geometry_batch(
        self,
        current: _MappedPlanningComposite,
        geometry_ids: tuple[str, ...],
        *,
        result_cache_limit_bytes: int,
    ) -> _SharedGeometryResourceBatch:
        api: Any = import_module("unirobosim.api")
        opened: dict[str, _RawPlanningResource] = {}
        descriptors: list[GeometryResourceLeaseDescriptor] = []
        completed = False
        opened_with_batch_port = False
        batch_resources: tuple[_RawPlanningResource, ...] = ()
        generation = _composite_generation(current)
        try:
            requests = tuple(
                _RawPlanningResourceRequest(
                    geometry_id,
                    api.PlanningGeometryRepresentation(
                        current.geometry_by_id[geometry_id].representation.value
                    ),
                    cast(str, current.geometry_by_id[geometry_id].sha256),
                )
                for geometry_id in geometry_ids
            )
            open_many = getattr(self._raw, "open_resources", None)
            if callable(open_many):
                raw_batch = open_many(
                    requests,
                    generation=generation,
                    catalog_revision=current.geometry_catalog.catalog_revision,
                )
                if type(raw_batch) is not _RawPlanningResourceBatch:
                    raise RuntimeError("raw planning resource batch has an invalid type")
                opened_with_batch_port = True
                batch_resources = raw_batch.resources
                if (
                    raw_batch.generation != generation
                    or raw_batch.catalog_revision != current.geometry_catalog.catalog_revision
                    or raw_batch.catalog_content_sha256 != current.raw_catalog_content_sha256
                    or raw_batch.geometry_revision != current.geometry_catalog.geometry_revision
                    or len(batch_resources) != len(geometry_ids)
                ):
                    raise RuntimeError("raw planning resource batch closure failed")
                for geometry_id, raw_resource in zip(
                    geometry_ids,
                    batch_resources,
                    strict=True,
                ):
                    opened[geometry_id] = raw_resource
            else:
                # Compatibility only for pre-batch private test doubles.  The
                # production UniRoboSim raw root always exposes open_resources.
                for request in requests:
                    opened[request.geometry_id] = self._raw.open_resource(
                        request.geometry_id,
                        request.representation,
                        generation=generation,
                        catalog_revision=current.geometry_catalog.catalog_revision,
                        sha256=request.sha256,
                    )

            for geometry_id in geometry_ids:
                raw_resource = opened[geometry_id]
                descriptor = _map_resource_descriptor(raw_resource, current.geometry_catalog)
                self._validate_resource_binding_once(current.geometry_catalog, descriptor)
                descriptors.append(descriptor)
            shared = _SharedGeometryResourceBatch(
                descriptors=tuple(descriptors),
                raw=self._raw,
                resources=MappingProxyType(dict(opened)),
                static_stamp=(
                    current.geometry_catalog.generation,
                    current.geometry_catalog.catalog_revision,
                    current.geometry_catalog.geometry_revision,
                    current.geometry_catalog.content_sha256,
                ),
                result_cache_limit_bytes=result_cache_limit_bytes,
            )
            completed = True
            return shared
        except SceneGeometryError:
            raise
        except _RawPlanningResourceError as error:
            public = _resource_error(error, self.run_id, generation)
            _scrub(error)
            raise public from None
        except BaseException as error:
            _scrub(error)
            raise SceneGeometryError(
                SceneGeometryErrorCode.REPRESENTATION_UNAVAILABLE,
                "geometry resource batch metadata cannot be represented by the public contract",
                run_id=self.run_id,
                generation=generation,
            ) from None
        finally:
            if not completed:
                resources = batch_resources if opened_with_batch_port else tuple(opened.values())
                close_many = getattr(self._raw, "close_resources", None)
                if opened_with_batch_port and callable(close_many):
                    try:
                        close_many(
                            resources,
                            generation=generation,
                        )
                    except BaseException as error:
                        _scrub(error)
                else:
                    for resource in resources:
                        try:
                            self._raw.close_resource(
                                resource,
                                generation=generation,
                            )
                        except BaseException as error:
                            _scrub(error)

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
        generation = _composite_generation(current)
        entry = current.geometry_by_id.get(geometry_id)
        query_entities = self._compiled_geometry_query_entities(query)
        if entry is None or not _geometry_entry_matches_query(current, entry, query, query_entities):
            raise SceneGeometryError(
                SceneGeometryErrorCode.GEOMETRY_NOT_FOUND,
                "requested geometry is absent from the scoped catalog",
                run_id=self.run_id,
                generation=generation,
            ) from None
        if requested is not None and requested is not entry.representation:
            raise SceneGeometryError(
                SceneGeometryErrorCode.REPRESENTATION_UNAVAILABLE,
                "requested geometry representation differs from the catalog",
                run_id=self.run_id,
                generation=generation,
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
                generation=generation,
            ) from None

        api: Any = import_module("unirobosim.api")
        raw_resource: _RawPlanningResource | None = None
        try:
            raw_representation = api.PlanningGeometryRepresentation(entry.representation.value)
            raw_resource = self._raw.open_resource(
                geometry_id,
                raw_representation,
                generation=generation,
                catalog_revision=current.geometry_catalog.catalog_revision,
                sha256=entry.sha256,
            )
            descriptor = _map_resource_descriptor(raw_resource, current.geometry_catalog)
            self._validate_resource_binding_once(current.geometry_catalog, descriptor)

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
            public = _resource_error(error, self.run_id, generation)
            _scrub(error)
            raise public from None
        except BaseException as error:
            _scrub(error)
            raise SceneGeometryError(
                SceneGeometryErrorCode.REPRESENTATION_UNAVAILABLE,
                "geometry resource metadata cannot be represented by the public contract",
                run_id=self.run_id,
                generation=generation,
            ) from None
        finally:
            if raw_resource is not None:
                try:
                    self._raw.close_resource(
                        raw_resource,
                        generation=generation,
                    )
                except BaseException as error:
                    _scrub(error)

    def _compiled_geometry_query_entities(
        self,
        query: GeometryQuery | None,
    ) -> frozenset[str] | None:
        if query is None or not query.entity_ids:
            return None
        with self._condition:
            cached = self._geometry_query_entities.get(query)
            if cached is not None:
                return cached
            if len(self._geometry_query_entities) >= _COMPILED_GEOMETRY_QUERY_CAPACITY:
                self._geometry_query_entities.clear()
            compiled = frozenset(query.entity_ids)
            self._geometry_query_entities[query] = compiled
            return compiled

    def _validate_resource_binding_once(
        self,
        catalog: GeometryCatalogSnapshot,
        descriptor: GeometryResourceLeaseDescriptor,
    ) -> None:
        proof = (
            catalog.generation,
            catalog.catalog_revision,
            catalog.geometry_revision,
            catalog.content_sha256,
            descriptor.geometry_id,
            descriptor.representation,
            descriptor.format,
            descriptor.byte_size,
            descriptor.sha256,
            descriptor.schema,
        )
        with self._condition:
            if proof in self._validated_resource_bindings:
                return
        validate_geometry_resource_binding(catalog, descriptor, self.geometry_capabilities)
        with self._condition:
            if len(self._validated_resource_bindings) >= _RESOURCE_BINDING_PROOF_CAPACITY:
                self._validated_resource_bindings.clear()
            self._validated_resource_bindings.add(proof)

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
                subscribe = self._subscribe_updates
                subscription = (
                    subscribe(capacity=_MAPPER_SUBSCRIPTION_CAPACITY)
                    if subscribe is not None
                    else self._raw.subscribe(capacity=_MAPPER_SUBSCRIPTION_CAPACITY)
                )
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
                    with self._condition:
                        previous = self._current
                    if previous is None:
                        self._invalidate_for_resync()
                        break
                    if type(update) is _RawPlanningUpdate:
                        if update.resync_required or update.terminal or update.publication is None:
                            self._invalidate_for_resync()
                            break
                        mapped = _map_planning_snapshot(
                            update.publication,
                            self._plan,
                            self._planning_frame_intents,
                            previous=cast(_MappedPlanningComposite, previous),
                        )
                        self._install_mapped(mapped)
                        continue
                    if _changed_update_kind(update) == "resync":
                        if type(update) is _RawPlanningChangedUpdate and update.native_change_only is not True:
                            self._capture_update = None
                            self._subscribe_updates = None
                            publication = self._raw.capture()
                            mapped = _map_planning_snapshot(
                                publication,
                                self._plan,
                                self._planning_frame_intents,
                                previous=cast(_MappedPlanningComposite, previous),
                            )
                            self._install_mapped(mapped)
                            break
                        self._invalidate_for_resync()
                        break
                    if self._consume_changed_update(update, previous) is None:
                        legacy_changed_update = (
                            type(update) is _RawPlanningChangedUpdate and update.native_change_only is not True
                        )
                        if legacy_changed_update:
                            self._capture_update = None
                            self._subscribe_updates = None
                        publication = self._raw.capture()
                        mapped = _map_planning_snapshot(
                            publication,
                            self._plan,
                            self._planning_frame_intents,
                            previous=cast(_MappedPlanningComposite, previous),
                        )
                        self._install_mapped(mapped)
                        if legacy_changed_update:
                            break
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
            with self._condition:
                current = self._current
            if current is not None and self._capture_update is not None:
                update = self._capture_update(
                    _composite_sequence(current),
                    generation=_composite_generation(current),
                )
                changed = self._consume_changed_update(update, current)
                if changed is not None:
                    return changed
            publication = self._raw.capture()
            with self._condition:
                current = self._current
                if (
                    current is not None
                    and _composite_generation(current) == publication.generation
                    and _composite_sequence(current) == publication.sequence
                    and not self._closed
                    and self._failure is None
                ):
                    return current
            mapped = _map_planning_snapshot(
                publication,
                self._plan,
                self._planning_frame_intents,
                previous=current,
            )
        except BaseException as error:
            _scrub(error)
            raise RuntimeError("planning publication could not be refreshed") from None
        return self._install_mapped(mapped)

    def _consume_changed_update(
        self,
        update: object,
        previous: _MappedPlanningComposite | _PatchedPlanningComposite,
    ) -> _MappedPlanningComposite | _PatchedPlanningComposite | None:
        """Consume the optional private changed-only SPI without requiring it.

        Older UniRoboSim providers do not expose ``capture_update`` and remain
        on the exact full-publication path.  The capability is probed once at
        construction; this method intentionally depends only on the frozen
        private shape and never imports a not-yet-installed public Uni type.
        """

        if type(update) is not _RawPlanningChangedUpdate:
            return None
        kind = _changed_update_kind(update)
        if kind is None:
            return None
        if kind == "resync":
            if update.native_change_only is not True:
                self._capture_update = None
                self._subscribe_updates = None
            return None
        if kind == "structural":
            if (
                update.catalog is None
                or update.state is None
                or type(update.envelope.catalog_content_sha256) is not str
            ):
                raise RuntimeError("structural planning update has no exact full publication")
            envelope = update.envelope
            publication = _RawPlanningSnapshot(
                run_id=envelope.run_id,
                plan_digest=envelope.plan_digest,
                provider_id=envelope.provider_id,
                world_id=envelope.world_id,
                environment_index=envelope.environment_index,
                generation=envelope.generation,
                sim_tick=envelope.sim_tick,
                sim_time_s=envelope.sim_time_s,
                sequence=envelope.sequence,
                catalog_revision=envelope.catalog_revision,
                catalog_content_sha256=envelope.catalog_content_sha256,
                world_revision=envelope.world_revision,
                geometry_revision=envelope.geometry_revision,
                transform_revision=envelope.transform_revision,
                attachment_revision=envelope.attachment_revision,
                catalog=update.catalog,
                state=update.state,
            )
            mapped = _map_planning_snapshot(
                publication,
                self._plan,
                self._planning_frame_intents,
                previous=cast(_MappedPlanningComposite, previous),
            )
            return self._install_mapped(mapped)

        if update.native_change_only is not True:
            # Legacy delta implementations may produce a K-looking patch only
            # after they already flattened the full state.  Keep those roots
            # on the established full capture path; the changed-only speedup
            # is admitted exclusively for a native dirty-record authority.
            self._capture_update = None
            self._subscribe_updates = None
            return None

        envelope = _changed_update_envelope(update, previous, self._plan)
        if envelope.sequence == _composite_sequence(previous):
            if kind != "unchanged":
                raise RuntimeError("non-empty planning update did not advance sequence")
            return previous
        if kind == "unchanged":
            state_patch = None
            attachment_patch = None
        else:
            state_patch = getattr(update, "state_patch", None)
            attachment_patch = getattr(update, "attachment_patch", None)

        with self._condition:
            dynamic = self._dynamic
        if dynamic is None:
            if type(previous) is not _MappedPlanningComposite:
                raise RuntimeError("changed planning update has no retained dynamic base")
            dynamic = _dynamic_store_from_mapped(previous)

        world_frame_id = previous.world_frame_id
        entity_states = _map_changed_entity_states(state_patch, previous.raw_entity_ids, world_frame_id)
        link_states = _map_changed_link_states(state_patch, world_frame_id)
        articulation_states = _map_changed_articulation_states(state_patch, previous.raw_entity_ids)
        frame_poses = _map_changed_frame_poses(state_patch, world_frame_id)
        geometry_transforms = _map_changed_geometry_transforms(state_patch, world_frame_id)
        scene_attachment_upserts, geometry_attachment_upserts, removed_attachment_ids = (
            _map_changed_attachments(attachment_patch, previous.raw_entity_ids)
        )
        has_state = bool(entity_states or link_states or articulation_states)
        has_frames = bool(frame_poses)
        has_geometry = bool(geometry_transforms)
        has_attachments = bool(scene_attachment_upserts or removed_attachment_ids)
        if kind == "state_patch" and not (has_state or has_frames or has_geometry):
            raise RuntimeError("state planning patch is empty")
        if kind == "attachment_patch" and not has_attachments:
            raise RuntimeError("attachment planning patch is empty")

        # The private changed-only SPI can apply attachment and state records
        # atomically.  Existing public scene/geometry delta contracts cannot
        # encode both kinds in one item, so retain the exact composite and
        # terminate only the affected legacy streams with a bounded RESYNC.
        # Point reads and fresh snapshots continue from the patched state and
        # never rebuild the N-record publication here.
        scene_requires_resync = has_attachments and has_state
        geometry_requires_resync = has_attachments and has_geometry
        changed_frame_transforms = tuple(
            FrameTransform(world_frame_id, item.frame_id, item.world_pose) for item in frame_poses
        )
        affected_geometry_entity_ids: set[str] = set()
        for item in geometry_transforms:
            entry = previous.geometry_by_id.get(item.geometry_id)
            if entry is None:
                raise RuntimeError("changed planning record references an unknown static identity")
            affected_geometry_entity_ids.add(entry.entity_id)
        for attachment in geometry_attachment_upserts:
            previous_attachment = dynamic.geometry_attachments.get(attachment.attachment_id)
            if previous_attachment is not None:
                previous_attachment = cast(GeometryAttachmentRecord, previous_attachment)
                affected_geometry_entity_ids.update(
                    (previous_attachment.parent_entity_id, previous_attachment.child_entity_id)
                )
                affected_geometry_entity_ids.update(
                    previous.geometry_by_id[geometry_id].entity_id
                    for geometry_id in previous_attachment.geometry_ids
                    if geometry_id in previous.geometry_by_id
                )
            affected_geometry_entity_ids.update(
                (attachment.parent_entity_id, attachment.child_entity_id)
            )
            affected_geometry_entity_ids.update(
                previous.geometry_by_id[geometry_id].entity_id
                for geometry_id in attachment.geometry_ids
                if geometry_id in previous.geometry_by_id
            )
        for attachment_id in removed_attachment_ids:
            removed_attachment = dynamic.geometry_attachments.get(attachment_id)
            if removed_attachment is None:
                raise RuntimeError("changed planning patch removes an unknown attachment")
            removed_attachment = cast(GeometryAttachmentRecord, removed_attachment)
            affected_geometry_entity_ids.update(
                (removed_attachment.parent_entity_id, removed_attachment.child_entity_id)
            )
            affected_geometry_entity_ids.update(
                previous.geometry_by_id[geometry_id].entity_id
                for geometry_id in removed_attachment.geometry_ids
                if geometry_id in previous.geometry_by_id
            )
        physical_patch = (
            None
            if not (has_state or has_frames or has_geometry or has_attachments)
            else _PhysicalPatch(
                entity_states,
                link_states,
                articulation_states,
                changed_frame_transforms,
                geometry_transforms,
                scene_attachment_upserts,
                removed_attachment_ids,
                tuple(sorted(affected_geometry_entity_ids, key=str.encode)),
            )
        )

        next_scene_attachments = dynamic.scene_attachments.patch(
            cast(tuple[object, ...], scene_attachment_upserts),
            removed_attachment_ids,
        )
        next_geometry_attachments = dynamic.geometry_attachments.patch(
            cast(tuple[object, ...], geometry_attachment_upserts),
            removed_attachment_ids,
        )
        next_dynamic = (
            dynamic
            if not (has_state or has_frames or has_geometry or has_attachments)
            else _MappedDynamicStore(
                dynamic.entity_states.replace_many(cast(tuple[object, ...], entity_states)),
                dynamic.link_states.replace_many(cast(tuple[object, ...], link_states)),
                dynamic.articulation_states.replace_many(cast(tuple[object, ...], articulation_states)),
                dynamic.frame_world_poses.replace_many(cast(tuple[object, ...], frame_poses)),
                dynamic.geometry_transforms.replace_many(cast(tuple[object, ...], geometry_transforms)),
                next_scene_attachments,
                next_geometry_attachments,
            )
        )
        captured_ns = time.monotonic_ns()
        scene_delta: SceneDelta | None = None
        frame_delta: FrameDelta | None = None
        geometry_delta: GeometryDelta | None = None
        if not scene_requires_resync:
            if has_state:
                scene_delta = SceneDelta(
                    previous.scene_catalog.run_id,
                    envelope.generation,
                    envelope.sim_tick,
                    envelope.sim_time_s,
                    envelope.sequence,
                    captured_ns,
                    envelope.base_sequence,
                    envelope.previous_world_revision,
                    envelope.world_revision,
                    envelope.previous_catalog_revision,
                    envelope.catalog_revision,
                    previous.scene_catalog.content_sha256,
                    previous.scene_catalog.content_sha256,
                    envelope.previous_attachment_revision,
                    envelope.attachment_revision,
                    SceneDeltaKind.STATE,
                    entity_states=entity_states,
                    link_states=link_states,
                    articulation_states=articulation_states,
                )
            elif has_attachments:
                scene_delta = SceneDelta(
                    previous.scene_catalog.run_id,
                    envelope.generation,
                    envelope.sim_tick,
                    envelope.sim_time_s,
                    envelope.sequence,
                    captured_ns,
                    envelope.base_sequence,
                    envelope.previous_world_revision,
                    envelope.world_revision,
                    envelope.previous_catalog_revision,
                    envelope.catalog_revision,
                    previous.scene_catalog.content_sha256,
                    previous.scene_catalog.content_sha256,
                    envelope.previous_attachment_revision,
                    envelope.attachment_revision,
                    SceneDeltaKind.ATTACHMENT,
                    attachments=scene_attachment_upserts,
                    removed_attachment_ids=removed_attachment_ids,
                )
        if has_frames:
            frame_delta = FrameDelta(
                previous.scene_catalog.run_id,
                envelope.generation,
                envelope.sim_tick,
                envelope.sim_time_s,
                envelope.sequence,
                captured_ns,
                envelope.base_sequence,
                envelope.previous_world_revision,
                envelope.world_revision,
                envelope.previous_catalog_revision,
                envelope.catalog_revision,
                previous.frame_catalog.content_sha256,
                previous.frame_catalog.content_sha256,
                envelope.previous_transform_revision,
                envelope.transform_revision,
                transforms=changed_frame_transforms,
            )
        if not geometry_requires_resync:
            if has_geometry:
                geometry_delta = GeometryDelta(
                    previous.scene_catalog.run_id,
                    envelope.generation,
                    envelope.sim_tick,
                    envelope.sim_time_s,
                    envelope.sequence,
                    captured_ns,
                    envelope.base_sequence,
                    envelope.previous_world_revision,
                    envelope.world_revision,
                    envelope.previous_catalog_revision,
                    envelope.catalog_revision,
                    previous.geometry_catalog.content_sha256,
                    previous.geometry_catalog.content_sha256,
                    envelope.previous_geometry_revision,
                    envelope.geometry_revision,
                    envelope.previous_transform_revision,
                    envelope.transform_revision,
                    envelope.previous_attachment_revision,
                    envelope.attachment_revision,
                    world_frame_id,
                    GeometryDeltaKind.TRANSFORM,
                    transforms=geometry_transforms,
                )
            elif has_attachments:
                geometry_delta = GeometryDelta(
                    previous.scene_catalog.run_id,
                    envelope.generation,
                    envelope.sim_tick,
                    envelope.sim_time_s,
                    envelope.sequence,
                    captured_ns,
                    envelope.base_sequence,
                    envelope.previous_world_revision,
                    envelope.world_revision,
                    envelope.previous_catalog_revision,
                    envelope.catalog_revision,
                    previous.geometry_catalog.content_sha256,
                    previous.geometry_catalog.content_sha256,
                    envelope.previous_geometry_revision,
                    envelope.geometry_revision,
                    envelope.previous_transform_revision,
                    envelope.transform_revision,
                    envelope.previous_attachment_revision,
                    envelope.attachment_revision,
                    world_frame_id,
                    GeometryDeltaKind.STRUCTURAL,
                    attachments=geometry_attachment_upserts,
                    removed_attachment_ids=removed_attachment_ids,
                )
        mapped = _PatchedPlanningComposite(
            previous,
            next_dynamic,
            generation=envelope.generation,
            sim_tick=envelope.sim_tick,
            sim_time_s=envelope.sim_time_s,
            sequence=envelope.sequence,
            world_revision=envelope.world_revision,
            catalog_revision=envelope.catalog_revision,
            geometry_revision=envelope.geometry_revision,
            transform_revision=envelope.transform_revision,
            attachment_revision=envelope.attachment_revision,
            change_set=_MappedChangeSet(
                scene_delta,
                frame_delta,
                geometry_delta,
                frozenset(
                    service
                    for service, required in (
                        ("scene", scene_requires_resync),
                        ("geometry", geometry_requires_resync),
                    )
                    if required
                ),
            ),
            physical_patch=physical_patch,
        )
        return self._install_mapped(mapped, dynamic=next_dynamic)

    def _install_mapped(
        self,
        mapped: _MappedPlanningComposite | _PatchedPlanningComposite,
        *,
        dynamic: _MappedDynamicStore | None = None,
    ) -> _MappedPlanningComposite | _PatchedPlanningComposite:
        subscriptions_to_revoke: tuple[_MappedSubscription[Any], ...] = ()
        resources_to_revoke: tuple[_ProviderStreamGeometryResource, ...] = ()
        with self._condition:
            if self._closed or self._failure is not None:
                return self._require_current("planning.capture")
            previous = self._current
            next_stamp = (_composite_generation(mapped), _composite_sequence(mapped))
            if previous is not None:
                previous_stamp = (_composite_generation(previous), _composite_sequence(previous))
                if next_stamp < previous_stamp:
                    return previous
                if next_stamp == previous_stamp:
                    return previous
                if _composite_generation(mapped) != _composite_generation(previous):
                    subscriptions_to_revoke = tuple(self._subscriptions)
                    resources_to_revoke = tuple(self._resources)
                    self._subscriptions.clear()
                    self._resources.clear()
                    self._history.clear()
            self._current = mapped
            # Full publications seed the changed-only store only if it is demanded.
            # Clear an older store here so a later patch cannot apply to stale state.
            self._dynamic = dynamic
            self._history.append(mapped)
            scoped_subscriptions = tuple(self._subscriptions)
            self._condition.notify_all()
        for subscription in subscriptions_to_revoke:
            subscription._terminate_resync()
        for resource in resources_to_revoke:
            resource._revoke()
        for subscription in scoped_subscriptions:
            subscription._offer(mapped)
        self._revoke_geometry_batches_except(mapped)
        return mapped

    def _invalidate_for_resync(self) -> None:
        with self._condition:
            subscriptions = tuple(self._subscriptions)
            resources = tuple(self._resources)
            self._subscriptions.clear()
            self._resources.clear()
            self._current = None
            self._dynamic = None
            self._history.clear()
            self._condition.notify_all()
        for subscription in subscriptions:
            subscription._terminate_resync()
        for resource in resources:
            resource._revoke()
        self._revoke_geometry_batches_except(None)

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
            self._dynamic = None
            self._history.clear()
            self._condition.notify_all()
        for subscription in subscriptions:
            subscription._terminate_resync()
        for resource in resources:
            resource._revoke()
        self._revoke_geometry_batches_except(None)

    def _require_current(self, service: str) -> _MappedPlanningComposite:
        with self._condition:
            current = self._current
            closed = self._closed
            failed = self._failure is not None
        raw_generation = self._raw.generation
        if current is not None and _composite_generation(current) == raw_generation and not closed and not failed:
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
    *,
    previous: _MappedPlanningComposite | None = None,
) -> _MappedPlanningComposite:
    api: Any = import_module("unirobosim.api")
    if type(raw) is not _RawPlanningSnapshot:
        raise RuntimeError("raw planning publication has an invalid type")
    catalog = cast(Any, raw.catalog)
    state = cast(Any, raw.state)
    if type(catalog) is not api.PlanningSceneCatalog or type(state) is not api.PlanningSceneState:
        raise RuntimeError("raw planning publication does not carry exact Uni values")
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

    reuse_static = _can_reuse_static_mapping(raw, plan, previous)
    if reuse_static:
        retained = cast(_MappedPlanningComposite, previous)
        entity_ids = retained.raw_entity_ids
        scene_catalog = retained.scene_catalog
        frame_catalog = retained.frame_catalog
        geometry_catalog = retained.geometry_catalog
        catalog_sha256 = scene_catalog.content_sha256
        raw_entity_ids = retained.raw_entity_ids
        scene_entity_ids = retained.scene_entity_ids
        geometry_by_id = retained.geometry_by_id
        resource_geometry_ids = retained.resource_geometry_ids
    else:
        # The private raw bridge already validates every publication.  A new
        # static revision gets one additional application closure check before
        # its mapped immutable values and indexes are admitted to the cache.
        state.validate_against(catalog)
        mutable_entity_ids: dict[str, str] = {}
        plan_entities: dict[str, FrozenDict[str, object]] = {}
        for item in catalog.entities:
            if item.entity_id == api.PLANNING_SYSTEM_ENTITY_ID:
                mutable_entity_ids[item.entity_id] = SIMULATOR_EFFECTIVE_ENTITY_ID
                continue
            logical_id, entity = _match_plan_entity(item, plan)
            mutable_entity_ids[item.entity_id] = logical_id
            plan_entities[item.entity_id] = entity
        if len(set(mutable_entity_ids.values())) != len(mutable_entity_ids):
            raise RuntimeError("raw planning entities do not map one-to-one to FastSim entities")
        declared_entities = {entity_id for entity_id, _ in planning_frame_intents}
        if declared_entities - set(mutable_entity_ids.values()):
            raise RuntimeError("locked planning frame owner entity is missing from the demanded catalog")
        entity_ids = mutable_entity_ids

        entities = tuple(
            sorted(
                (_map_entity(api, item, mutable_entity_ids, plan_entities) for item in catalog.entities),
                key=lambda item: item.entity_id,
            )
        )
        links = tuple(
            sorted(
                (
                    LinkDescriptor(
                        item.link_id,
                        mutable_entity_ids[item.entity_id],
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
                        mutable_entity_ids[entity.entity_id],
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
            mapped = _map_frame(api, item, mutable_entity_ids, raw_links, planning_frame_intents)
            mapped_frames.append(mapped)
            if item.kind is api.PlanningFrameKind.NAMED:
                if item.owner_entity_id is None or type(item.name) is not str:
                    raise RuntimeError("raw named planning frame has no exact owner and name")
                key = (mutable_entity_ids[item.owner_entity_id], item.name)
                named_counts[key] = named_counts.get(key, 0) + 1
        _validate_named_frame_closure(named_counts, planning_frame_intents)
        frames = tuple(sorted(mapped_frames, key=lambda item: item.frame_id))
        collision_filters = _collision_filter_table(catalog.geometries)
        geometry_entries = tuple(
            sorted(
                (_map_geometry(api, item, mutable_entity_ids, collision_filters) for item in catalog.geometries),
                key=lambda item: item.geometry_id,
            )
        )
        catalog_sha256 = content_digest(
            {
                "schema": _PROJECTION_SCHEMA,
                "plan_digest": plan.digest,
                "unirobosim_catalog_sha256": raw.catalog_content_sha256,
                "entity_id_map": tuple(sorted(mutable_entity_ids.items())),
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
            tuple(PointClosureDescriptor(
                item.closure_id, mutable_entity_ids[item.entity_id], item.authored_name,
                item.link_a_id, item.link_b_id, item.anchor_a_m, item.anchor_b_m,
                item.constraint_sha256, item.coupled_joint_ids,
            ) for item in catalog.point_closures),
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
        raw_entity_ids = MappingProxyType(dict(mutable_entity_ids))
        scene_entity_ids = frozenset(item.entity_id for item in scene_catalog.entities)
        geometry_by_id = MappingProxyType({item.geometry_id: item for item in geometry_entries})
        resource_geometry_ids = tuple(
            item.geometry_id for item in geometry_entries if item.resource_id is not None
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
    if not reuse_static:
        validate_scene_state_against(scene_catalog, scene_state)

    # These immutable raw values already passed the authority's validate_against
    # check. Keep the mapper's world-frame rejection eager even when no consumer
    # needs the frame/geometry DTOs in this publication.
    for item in state.frames:
        if item.world_pose.frame_id != world_frame_id:
            raise RuntimeError("raw planning world pose uses a non-world frame")
    for item in state.geometry_transforms:
        if item.world_pose.frame_id != world_frame_id:
            raise RuntimeError("raw planning world pose uses a non-world frame")

    # Reuse a previously materialized index only. Forcing a prior lazy index here
    # would rebuild every skipped publication and retain an unbounded raw chain.
    previous_geometry: Mapping[str, GeometryTransform] | None = None
    if reuse_static and previous is not None:
        if type(previous) is _MappedPlanningComposite:
            retained_index = previous._geometry_transform_by_id
            previous_geometry = (
                retained_index.value if isinstance(retained_index, _DeferredProjection) else retained_index
            )
            retained_transforms = previous._geometry_transforms
            if (
                previous_geometry is None
                and isinstance(retained_transforms, _DeferredProjection)
                and retained_transforms.value is not None
            ):
                previous_geometry = previous.geometry_transform_by_id
        else:
            previous_geometry = previous._geometry_transform_by_id_cache

    frame_world_poses = _DeferredProjection(
        lambda: MappingProxyType({item.frame_id: _map_pose(item.world_pose, world_frame_id) for item in state.frames})
    )

    def map_frame_transforms() -> tuple[TransformStamped, ...]:
        poses = frame_world_poses.get()
        return tuple(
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
                poses[frame.frame_id],
            )
            for frame in frame_catalog.frames
        )

    frame_transforms = _DeferredProjection(map_frame_transforms)
    geometry_transforms = _DeferredProjection(
        lambda: GeometryTransformSnapshot(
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
                        _map_geometry_transform(item, world_frame_id, previous_geometry)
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
    )
    geometry_transform_by_id = _DeferredProjection(
        lambda: MappingProxyType({item.geometry_id: item for item in geometry_transforms.get().transforms})
    )
    if not reuse_static:
        validate_geometry_projection(
            scene_catalog,
            scene_state,
            frame_catalog,
            geometry_catalog,
            geometry_transforms.get(),
            frame_transforms=frame_transforms.get(),
        )
        # Preserve immutable-value reuse after the fully validated first map.
        geometry_transform_by_id.get()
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
        frame_world_poses,
        raw.catalog_content_sha256,
        raw_entity_ids,
        scene_entity_ids,
        geometry_by_id,
        geometry_transform_by_id,
        resource_geometry_ids,
        transform_revision=raw.transform_revision,
    )


def _can_reuse_static_mapping(
    raw: _RawPlanningSnapshot,
    plan: ExecutionPlan,
    previous: _MappedPlanningComposite | None,
) -> bool:
    """Return whether ``raw`` shares the already-admitted static revision."""

    return bool(
        previous is not None
        and previous.provider_id == raw.provider_id
        and previous.world_id == raw.world_id
        and previous.environment_index == raw.environment_index
        and previous.scene_catalog.run_id == raw.run_id
        and previous.scene_catalog.plan_digest == plan.digest
        and previous.scene_catalog.generation == raw.generation
        and previous.scene_catalog.catalog_revision == raw.catalog_revision
        and previous.geometry_catalog.geometry_revision == raw.geometry_revision
        and previous.raw_catalog_content_sha256 == raw.catalog_content_sha256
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


def _map_geometry_transform(
    item: Any,
    world_frame_id: str,
    previous: Mapping[str, GeometryTransform] | None,
) -> GeometryTransform:
    # Reuse only an exact, already validated value. The snapshot envelope is
    # still rebuilt for the current tick and structural revisions never enter
    # this path. Noncanonical input takes the original validating mapper.
    pose = item.world_pose
    geometry_id = item.geometry_id
    if (
        previous is not None
        and type(geometry_id) is str
        and type(pose.frame_id) is str
        and pose.frame_id == world_frame_id
        and type(pose.position_m) is tuple
        and len(pose.position_m) == 3
        and all(type(value) is float for value in pose.position_m)
        and type(pose.orientation_xyzw) is tuple
        and len(pose.orientation_xyzw) == 4
        and all(type(value) is float for value in pose.orientation_xyzw)
    ):
        retained = previous.get(geometry_id)
        if (
            retained is not None
            and retained.world_pose.frame_id == world_frame_id
            and retained.world_pose.xyz_m == pose.position_m
            and retained.world_pose.quat_xyzw == pose.orientation_xyzw
        ):
            return retained
    return GeometryTransform(geometry_id, _map_pose(pose, world_frame_id))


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

    # A link-filtered read must not erase an incident closed-loop dependency.
    closure_entities = {item.entity_id for item in catalog.point_closures} & selected_entity_ids
    selected_link_ids.update(item.link_id for item in catalog.links if item.entity_id in closure_entities)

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
                selected_articulation = (
                    articulation if joints == articulation.joints else ArticulationDescriptor(entity_id, joints)
                )
                selected_articulations.append(selected_articulation)
                original_state = state_by_articulation[entity_id]
                joint_ids = tuple(joint.joint_id for joint in joints)
                if joint_ids == original_state.joint_ids:
                    selected_articulation_states.append(original_state)
                else:
                    # A partial selection must preserve catalog joint order,
                    # even when the captured articulation orders them differently.
                    index_by_joint = {joint_id: index for index, joint_id in enumerate(original_state.joint_ids)}
                    indices = tuple(index_by_joint[joint_id] for joint_id in joint_ids)
                    selected_articulation_states.append(
                        ArticulationState(
                            entity_id,
                            joint_ids,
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
            entity if link_ids == entity.link_ids else EntityDescriptor(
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
        tuple(item for item in catalog.point_closures if item.entity_id in selected_entity_id_set),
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


def _filter_geometry_catalog(
    current: _MappedPlanningComposite,
    query: GeometryQuery | None,
) -> GeometryCatalogSnapshot:
    catalog = current.geometry_catalog
    if query is None:
        return catalog
    if type(query) is not GeometryQuery:
        raise TypeError("geometry query must be an exact GeometryQuery or None")
    if set(query.entity_ids) - current.scene_entity_ids:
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
    if query.aabb is not None:
        transform_by_id = current.geometry_transform_by_id
        world_aabb = _aabb_in_world(query.aabb, current)
        entries = tuple(
            item
            for item in entries
            if _geometry_intersects_aabb(item, transform_by_id[item.geometry_id].world_pose, world_aabb)
        )
    digest = _scoped_digest(
        "geometry",
        catalog.content_sha256,
        query,
        tuple(item.geometry_id for item in entries),
    )
    return GeometryCatalogSnapshot(
        catalog.run_id,
        catalog.plan_digest,
        catalog.generation,
        catalog.world_revision,
        catalog.catalog_revision,
        catalog.geometry_revision,
        digest,
        entries,
    )


def _filter_geometry(
    current: _MappedPlanningComposite,
    query: GeometryQuery | None,
) -> tuple[GeometryCatalogSnapshot, GeometryTransformSnapshot]:
    if query is None:
        return current.geometry_catalog, current.geometry_transforms
    scoped_catalog = _filter_geometry_catalog(current, query)
    transforms = current.geometry_transforms
    entries = scoped_catalog.entries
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
        scoped_catalog.content_sha256,
        transforms.transform_revision,
        transforms.attachment_revision,
        transforms.world_frame_id,
        selected_transforms,
        attachments,
    )
    return scoped_catalog, scoped_transforms


def _geometry_entry_matches_query(
    current: _MappedPlanningComposite,
    entry: GeometryCatalogEntry,
    query: GeometryQuery | None,
    query_entities: frozenset[str] | None,
) -> bool:
    """Match one indexed entry without constructing a scoped catalog.

    Resource resolution is a point lookup.  Building and validating a full
    scoped snapshot here made N resource resolves perform N full catalog
    scans.  Query values already crossed the public ``GeometryQuery``
    boundary, so this hot path only checks membership and the requested
    predicates.
    """

    if query is None:
        return True
    if type(query) is not GeometryQuery:
        raise TypeError("geometry query must be an exact GeometryQuery or None")
    if query_entities is not None and query_entities - current.scene_entity_ids:
        raise SceneGeometryError(
            SceneGeometryErrorCode.ENTITY_NOT_FOUND,
            "geometry query references an unknown entity",
            run_id=current.geometry_catalog.run_id,
            generation=current.geometry_catalog.generation,
        ) from None
    if query_entities is not None and entry.entity_id not in query_entities:
        return False
    if query.motion_classes and entry.motion_class not in query.motion_classes:
        return False
    if query.collision_layers and entry.collision_filter.layer not in query.collision_layers:
        return False
    if query.purposes and entry.purpose not in query.purposes:
        return False
    if query.representations and entry.representation not in query.representations:
        return False
    if query.aabb is None:
        return True
    transform = _composite_geometry_transform(current, entry.geometry_id)
    if transform is None:
        return False
    return _geometry_intersects_aabb(
        entry,
        transform.world_pose,
        _aabb_in_world(query.aabb, current),
    )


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
    if current_catalog.point_closures != previous_catalog.point_closures:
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


def _resync_delta_fast(
    service: str,
    previous: _MappedPlanningComposite | _PatchedPlanningComposite,
) -> object:
    """Build a terminal marker without materializing a patched publication."""

    run_id = previous.scene_catalog.run_id
    generation = _composite_generation(previous)
    sim_tick = _composite_sim_tick(previous)
    sim_time_s = _composite_sim_time_s(previous)
    sequence = _composite_sequence(previous)
    captured_monotonic_ns = _composite_captured_monotonic_ns(previous)
    world_revision = _composite_world_revision(previous)
    attachment_revision = _composite_attachment_revision(previous)
    if service == "scene":
        return SceneDelta(
            run_id,
            generation,
            sim_tick,
            sim_time_s,
            sequence,
            captured_monotonic_ns,
            sequence,
            world_revision,
            world_revision,
            previous.scene_catalog.catalog_revision,
            previous.scene_catalog.catalog_revision,
            None,
            None,
            attachment_revision,
            attachment_revision,
            SceneDeltaKind.RESYNC,
            resync_required=True,
        )
    transform_revision = _composite_transform_revision(previous)
    if service == "frame":
        return FrameDelta(
            run_id,
            generation,
            sim_tick,
            sim_time_s,
            sequence,
            captured_monotonic_ns,
            sequence,
            world_revision,
            world_revision,
            previous.frame_catalog.catalog_revision,
            previous.frame_catalog.catalog_revision,
            None,
            None,
            transform_revision,
            transform_revision,
            resync_required=True,
        )
    return GeometryDelta(
        run_id,
        generation,
        sim_tick,
        sim_time_s,
        sequence,
        captured_monotonic_ns,
        sequence,
        world_revision,
        world_revision,
        previous.geometry_catalog.catalog_revision,
        previous.geometry_catalog.catalog_revision,
        None,
        None,
        previous.geometry_catalog.geometry_revision,
        previous.geometry_catalog.geometry_revision,
        transform_revision,
        transform_revision,
        attachment_revision,
        attachment_revision,
        previous.world_frame_id,
        GeometryDeltaKind.RESYNC,
        resync_required=True,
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
