"""Scoped implementation of ``fastsim.planning.capture@1``."""

from __future__ import annotations

import asyncio
import hashlib
import math
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, fields, is_dataclass
from enum import Enum
from types import MappingProxyType
from typing import Protocol, TypeVar, cast

from fastsim.api.frames import FrameCatalogSnapshot, TransformStamped
from fastsim.api.geometry import (
    GeometryAttachmentRecord,
    GeometryCatalogSnapshot,
    GeometryTransform,
    GeometryTransformSnapshot,
    ResolvedGeometryResource,
)
from fastsim.api.planning import (
    PLANNING_CAPTURE_SERVICE_ID,
    PlanningCaptureError,
    PlanningCaptureView,
    PlanningGeometryResourceRef,
    PlanningPublicationIdentity,
    PlanningRevalidation,
    PlanningSubmissionHandle,
)
from fastsim.api.scene import (
    ArticulationState,
    AttachmentState,
    EntityState,
    LinkState,
    Pose,
    SceneCatalogSnapshot,
    SceneStateSnapshot,
    Twist,
)
from fastsim.api.services import ControlTargetDescriptor
from fastsim.control import ControlChunk, ControlObservationRef, WorldDependencyStamp
from fastsim.control._planning_submission import (
    register_planning_submission,
    revoke_planning_submission,
)
from fastsim.plan import content_digest
from fastsim.plugins.spi import PluginBinding

from ._planning_services import PlanningReadProvider

_CAPTURE_TTL_NS = 300_000_000_000
_RESOURCE_LIMIT_BYTES = 64 * 1024 * 1024
_MAX_EXPECTED_MOTION = 4096
_PLANNING_DIGEST_MAX_NODES = 10_000_000
_PLANNING_DIGEST_MAX_DEPTH = 64

# Planning revalidation compares physical facts in their declared SI units.
# These absolute tolerances cover stationary float32/solver publication noise
# without scaling with world-coordinate magnitude or catalog size.
_LINEAR_POSITION_TOLERANCE_M = 1.0e-4
_ANGULAR_POSITION_TOLERANCE_RAD = 1.0e-4
_LINEAR_VELOCITY_TOLERANCE_M_S = 1.0e-2
_ANGULAR_VELOCITY_TOLERANCE_RAD_S = 1.0e-2

_ValueT = TypeVar("_ValueT")


class _RevocationToken(Protocol):
    def require_active(self, service_id: str) -> None: ...


class _Composite(Protocol):
    provider_id: str
    world_id: str
    environment_index: int
    scene_catalog: SceneCatalogSnapshot
    scene_state: SceneStateSnapshot
    frame_catalog: FrameCatalogSnapshot
    frame_transforms: tuple[TransformStamped, ...]
    geometry_catalog: GeometryCatalogSnapshot
    geometry_transforms: GeometryTransformSnapshot


class _CoherentProvider(PlanningReadProvider, Protocol):
    def capture_composite(self) -> _Composite: ...


def _positive_timeout(value: float | None) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float):
        raise PlanningCaptureError("INVALID_TIMEOUT", "timeout must be finite and positive") from None
    result = float(value)
    if not math.isfinite(result) or result <= 0.0:
        raise PlanningCaptureError("INVALID_TIMEOUT", "timeout must be finite and positive") from None
    return result


def _canonical_digest(value: object) -> str:
    return content_digest(value)


def _stream_content_digest(schema: str, value: object) -> str:
    """Hash one already-validated planning value without materializing JSON.

    Planning catalogs have their own explicit item limits and can legitimately
    exceed the generic 100k-node portable-value budget.  This domain-separated
    encoder walks exact public dataclasses in bounded memory; it is deliberately
    private and cannot weaken the ordinary configuration/event safety gate.
    """

    digest = hashlib.sha256()
    nodes = [0]

    def emit_bytes(tag: bytes, payload: bytes) -> None:
        digest.update(tag)
        digest.update(len(payload).to_bytes(8, "big"))
        digest.update(payload)

    def visit(item: object, depth: int) -> None:
        nodes[0] += 1
        if nodes[0] > _PLANNING_DIGEST_MAX_NODES or depth > _PLANNING_DIGEST_MAX_DEPTH:
            raise ValueError("planning dependency value exceeds its typed streaming budget")
        if item is None:
            digest.update(b"N")
            return
        if type(item) is bool:
            digest.update(b"B1" if item else b"B0")
            return
        if type(item) is int:
            emit_bytes(b"I", str(item).encode("ascii"))
            return
        if type(item) is float:
            if not math.isfinite(item):
                raise ValueError("planning dependency contains a non-finite float")
            emit_bytes(b"F", (0.0 if item == 0.0 else item).hex().encode("ascii"))
            return
        if isinstance(item, Enum):
            emit_bytes(
                b"E",
                f"{type(item).__module__}.{type(item).__qualname__}".encode("utf-8", "strict"),
            )
            visit(item.value, depth + 1)
            return
        if type(item) is str:
            emit_bytes(b"S", item.encode("utf-8", "strict"))
            return
        if type(item) is bytes:
            emit_bytes(b"Y", item)
            return
        if type(item) is tuple:
            digest.update(b"T")
            digest.update(len(item).to_bytes(8, "big"))
            for child in item:
                visit(child, depth + 1)
            return
        if isinstance(item, Mapping):
            pairs = tuple(item.items())
            if any(type(key) is not str for key, _ in pairs):
                raise TypeError("planning dependency mappings require exact string keys")
            pairs = tuple(sorted(pairs, key=lambda pair: pair[0].encode("utf-8", "strict")))
            digest.update(b"M")
            digest.update(len(pairs).to_bytes(8, "big"))
            for key, child in pairs:
                visit(key, depth + 1)
                visit(child, depth + 1)
            return
        if is_dataclass(item) and not isinstance(item, type):
            item_type = type(item)
            emit_bytes(b"D", f"{item_type.__module__}.{item_type.__qualname__}".encode("utf-8", "strict"))
            item_fields = fields(item_type)
            digest.update(len(item_fields).to_bytes(8, "big"))
            for field in item_fields:
                emit_bytes(b"K", field.name.encode("utf-8", "strict"))
                visit(getattr(item, field.name), depth + 1)
            return
        raise TypeError(f"unsupported typed planning dependency value: {type(item).__name__}")

    emit_bytes(b"V", schema.encode("utf-8", "strict"))
    visit(value, 0)
    return digest.hexdigest()


def _fold_precomputed_digests(schema: str, values: Iterable[str]) -> str:
    """Fold already-computed SHA-256 records without re-serializing them."""

    digest = hashlib.sha256()
    schema_bytes = schema.encode("utf-8", "strict")
    digest.update(len(schema_bytes).to_bytes(4, "big"))
    digest.update(schema_bytes)
    count = 0
    for value in values:
        digest.update(bytes.fromhex(value))
        count += 1
    digest.update(count.to_bytes(8, "big"))
    return digest.hexdigest()


def _vector_within_absolute_tolerance(
    first: tuple[float, ...],
    second: tuple[float, ...],
    tolerance: float,
) -> bool:
    return len(first) == len(second) and all(
        abs(left - right) <= tolerance for left, right in zip(first, second, strict=True)
    )


def _pose_equivalent(first: Pose, second: Pose) -> bool:
    if first == second:
        return True
    if first.frame_id != second.frame_id or not _vector_within_absolute_tolerance(
        first.xyz_m,
        second.xyz_m,
        _LINEAR_POSITION_TOLERANCE_M,
    ):
        return False
    # Pose canonicalization already chooses a stable quaternion sign, but the
    # absolute dot keeps this comparison correct for equivalent q/-q inputs.
    dot = abs(sum(left * right for left, right in zip(first.quat_xyzw, second.quat_xyzw, strict=True)))
    angular_distance = 2.0 * math.acos(min(1.0, max(0.0, dot)))
    return angular_distance <= _ANGULAR_POSITION_TOLERANCE_RAD


def _twist_equivalent(first: Twist, second: Twist) -> bool:
    return first == second or (
        first.frame_id == second.frame_id
        and _vector_within_absolute_tolerance(
            first.linear_m_s,
            second.linear_m_s,
            _LINEAR_VELOCITY_TOLERANCE_M_S,
        )
        and _vector_within_absolute_tolerance(
            first.angular_rad_s,
            second.angular_rad_s,
            _ANGULAR_VELOCITY_TOLERANCE_RAD_S,
        )
    )


def _entity_state_equivalent(first: EntityState, second: EntityState) -> bool:
    return first == second or (
        first.entity_id == second.entity_id
        and _pose_equivalent(first.pose, second.pose)
        and _twist_equivalent(first.twist, second.twist)
    )


def _link_state_equivalent(first: LinkState, second: LinkState) -> bool:
    return first == second or (
        first.link_id == second.link_id
        and _pose_equivalent(first.pose, second.pose)
        and _twist_equivalent(first.twist, second.twist)
    )


def _joint_position_tolerance(unit: str) -> float:
    return _LINEAR_POSITION_TOLERANCE_M if unit == "m" else _ANGULAR_POSITION_TOLERANCE_RAD


def _joint_velocity_tolerance(unit: str) -> float:
    return _LINEAR_VELOCITY_TOLERANCE_M_S if unit == "m/s" else _ANGULAR_VELOCITY_TOLERANCE_RAD_S


def _articulation_state_equivalent(first: ArticulationState, second: ArticulationState) -> bool:
    if first == second:
        return True
    if (
        first.entity_id,
        first.joint_ids,
        first.position_units,
        first.velocity_units,
    ) != (
        second.entity_id,
        second.joint_ids,
        second.position_units,
        second.velocity_units,
    ):
        return False
    return all(
        abs(left - right) <= _joint_position_tolerance(unit)
        for left, right, unit in zip(first.positions, second.positions, first.position_units, strict=True)
    ) and all(
        abs(left - right) <= _joint_velocity_tolerance(unit)
        for left, right, unit in zip(first.velocities, second.velocities, first.velocity_units, strict=True)
    )


def _attachment_state_equivalent(first: AttachmentState, second: AttachmentState) -> bool:
    return first == second or (
        (
            first.attachment_id,
            first.parent_entity_id,
            first.child_entity_id,
            first.parent_frame_id,
            first.child_frame_id,
            first.geometry_ids,
            first.parent_link_id,
            first.child_link_id,
        )
        == (
            second.attachment_id,
            second.parent_entity_id,
            second.child_entity_id,
            second.parent_frame_id,
            second.child_frame_id,
            second.geometry_ids,
            second.parent_link_id,
            second.child_link_id,
        )
        and _pose_equivalent(first.parent_T_child, second.parent_T_child)
    )


def _ordered_values_equivalent(
    first: tuple[_ValueT, ...],
    second: tuple[_ValueT, ...],
    comparator: Callable[[_ValueT, _ValueT], bool],
) -> bool:
    return len(first) == len(second) and all(comparator(left, right) for left, right in zip(first, second, strict=True))


def _scene_state_equivalent(first: SceneStateSnapshot, second: SceneStateSnapshot) -> bool:
    if (
        first.run_id,
        first.generation,
        first.catalog_revision,
        first.catalog_content_sha256,
    ) != (
        second.run_id,
        second.generation,
        second.catalog_revision,
        second.catalog_content_sha256,
    ):
        return False
    return (
        _ordered_values_equivalent(first.entity_states, second.entity_states, _entity_state_equivalent)
        and _ordered_values_equivalent(first.link_states, second.link_states, _link_state_equivalent)
        and _ordered_values_equivalent(
            first.articulation_states,
            second.articulation_states,
            _articulation_state_equivalent,
        )
        and _ordered_values_equivalent(first.attachments, second.attachments, _attachment_state_equivalent)
    )


def _frame_transform_equivalent(first: TransformStamped, second: TransformStamped) -> bool:
    if first == second:
        return True
    return (
        first.run_id,
        first.generation,
        first.catalog_revision,
        first.catalog_content_sha256,
        first.target_frame,
        first.source_frame,
    ) == (
        second.run_id,
        second.generation,
        second.catalog_revision,
        second.catalog_content_sha256,
        second.target_frame,
        second.source_frame,
    ) and _pose_equivalent(first.target_T_source, second.target_T_source)


def _geometry_transform_equivalent(first: GeometryTransform, second: GeometryTransform) -> bool:
    return first == second or (
        first.geometry_id == second.geometry_id and _pose_equivalent(first.world_pose, second.world_pose)
    )


def _geometry_attachment_equivalent(first: GeometryAttachmentRecord, second: GeometryAttachmentRecord) -> bool:
    return first == second or (
        (
            first.attachment_id,
            first.parent_entity_id,
            first.child_entity_id,
            first.parent_frame_id,
            first.child_frame_id,
            first.geometry_ids,
            first.parent_link_id,
            first.child_link_id,
        )
        == (
            second.attachment_id,
            second.parent_entity_id,
            second.child_entity_id,
            second.parent_frame_id,
            second.child_frame_id,
            second.geometry_ids,
            second.parent_link_id,
            second.child_link_id,
        )
        and _pose_equivalent(first.parent_T_child, second.parent_T_child)
    )


def _geometry_transforms_equivalent(
    first: GeometryTransformSnapshot,
    second: GeometryTransformSnapshot,
) -> bool:
    if (
        first.run_id,
        first.generation,
        first.catalog_revision,
        first.geometry_revision,
        first.catalog_content_sha256,
        first.world_frame_id,
    ) != (
        second.run_id,
        second.generation,
        second.catalog_revision,
        second.geometry_revision,
        second.catalog_content_sha256,
        second.world_frame_id,
    ):
        return False
    return _ordered_values_equivalent(
        first.transforms,
        second.transforms,
        _geometry_transform_equivalent,
    ) and _ordered_values_equivalent(
        first.attachments,
        second.attachments,
        _geometry_attachment_equivalent,
    )


def _planning_world_equivalent(first: _Composite, second: _Composite, *, profile: str) -> bool:
    """Compare planner-visible facts without hashing stationary solver noise.

    Dynamic envelope counters intentionally do not participate. Static
    catalogs remain exact through their provider-validated revision/content
    identities, while every physical dynamic value is compared directly in SI
    units. No tolerance is accumulated across records or world magnitude.
    """

    if profile not in {"static", "collision-aware"}:
        return False
    if (
        first.provider_id,
        first.world_id,
        first.environment_index,
        first.scene_catalog.run_id,
        first.scene_catalog.plan_digest,
        first.scene_catalog.generation,
        first.scene_catalog.catalog_revision,
        first.scene_catalog.content_sha256,
        first.frame_catalog.run_id,
        first.frame_catalog.plan_digest,
        first.frame_catalog.generation,
        first.frame_catalog.catalog_revision,
        first.frame_catalog.content_sha256,
    ) != (
        second.provider_id,
        second.world_id,
        second.environment_index,
        second.scene_catalog.run_id,
        second.scene_catalog.plan_digest,
        second.scene_catalog.generation,
        second.scene_catalog.catalog_revision,
        second.scene_catalog.content_sha256,
        second.frame_catalog.run_id,
        second.frame_catalog.plan_digest,
        second.frame_catalog.generation,
        second.frame_catalog.catalog_revision,
        second.frame_catalog.content_sha256,
    ):
        return False
    if not _scene_state_equivalent(first.scene_state, second.scene_state) or not _ordered_values_equivalent(
        first.frame_transforms,
        second.frame_transforms,
        _frame_transform_equivalent,
    ):
        return False
    if profile == "static":
        return True
    if (
        first.geometry_catalog.run_id,
        first.geometry_catalog.plan_digest,
        first.geometry_catalog.generation,
        first.geometry_catalog.catalog_revision,
        first.geometry_catalog.geometry_revision,
        first.geometry_catalog.content_sha256,
    ) != (
        second.geometry_catalog.run_id,
        second.geometry_catalog.plan_digest,
        second.geometry_catalog.generation,
        second.geometry_catalog.catalog_revision,
        second.geometry_catalog.geometry_revision,
        second.geometry_catalog.content_sha256,
    ):
        return False
    return _geometry_transforms_equivalent(first.geometry_transforms, second.geometry_transforms)


def _target_catalog_digest(targets: tuple[ControlTargetDescriptor, ...]) -> str:
    return _stream_content_digest("fastsim-control-target-catalog/1", targets)


def _resource_refs(catalog: GeometryCatalogSnapshot) -> tuple[PlanningGeometryResourceRef, ...]:
    refs: list[PlanningGeometryResourceRef] = []
    for entry in catalog.entries:
        if entry.resource_id is None or entry.sha256 is None or entry.content_profile is None:
            continue
        identity = hashlib.sha256(
            f"{entry.geometry_id}\x1f{entry.representation.value}\x1f{entry.sha256}".encode()
        ).hexdigest()
        refs.append(
            PlanningGeometryResourceRef(
                resource_ref_id=f"resource.{identity}",
                geometry_id=entry.geometry_id,
                representation=entry.representation,
                content_profile=entry.content_profile,
                sha256=entry.sha256,
                catalog_revision=catalog.catalog_revision,
                geometry_revision=catalog.geometry_revision,
            )
        )
    return tuple(sorted(refs, key=lambda item: item.resource_ref_id.encode("utf-8")))


def _world_dependency(composite: _Composite, *, profile: str) -> tuple[tuple[str, ...], WorldDependencyStamp]:
    scene_revision = "scene." + _canonical_digest(
        {
            "schema": "fastsim-planning-scene-dependency/2",
            # Static catalogs already carry a provider-validated content hash;
            # do not walk thousands of immutable records on every capture.
            "catalog_content_sha256": composite.scene_catalog.content_sha256,
            "catalog_revision": composite.scene_catalog.catalog_revision,
            "entity_states": _stream_content_digest(
                "fastsim-planning-scene-entity-states/2",
                composite.scene_state.entity_states,
            ),
            "link_states": _stream_content_digest(
                "fastsim-planning-scene-link-states/2",
                composite.scene_state.link_states,
            ),
            "articulation_states": _stream_content_digest(
                "fastsim-planning-scene-articulation-states/2",
                composite.scene_state.articulation_states,
            ),
            "attachments": _stream_content_digest(
                "fastsim-planning-scene-attachments/2",
                composite.scene_state.attachments,
            ),
        }
    )
    if profile == "static":
        return (), WorldDependencyStamp(composite.scene_state.generation, scene_revision, "collision.static")

    transform_digests: dict[str, str] = {
        item.geometry_id: _stream_content_digest("fastsim-planning-geometry-transform-record/2", item)
        for item in composite.geometry_transforms.transforms
    }
    collision_revision = "collision." + _canonical_digest(
        {
            "schema": "fastsim-planning-collision-dependency/2",
            "catalog_content_sha256": composite.geometry_catalog.content_sha256,
            "geometry_revision": composite.geometry_catalog.geometry_revision,
            "transforms": _fold_precomputed_digests(
                "fastsim-planning-collision-transforms/2",
                (transform_digests[item.geometry_id] for item in composite.geometry_transforms.transforms),
            ),
            "attachments": _stream_content_digest(
                "fastsim-planning-collision-attachments/2",
                composite.geometry_transforms.attachments,
            ),
        }
    )
    entity_ids = tuple(sorted({item.entity_id for item in composite.geometry_catalog.entries}, key=str.encode))
    scopes = tuple(f"entity:{entity_id}" for entity_id in entity_ids)
    entries_by_entity: dict[str, list[str]] = {entity_id: [] for entity_id in entity_ids}
    transforms_by_entity: dict[str, list[str]] = {entity_id: [] for entity_id in entity_ids}
    for entry in composite.geometry_catalog.entries:
        entries_by_entity[entry.entity_id].append(entry.geometry_id)
        transforms_by_entity[entry.entity_id].append(transform_digests[entry.geometry_id])
    scoped_revisions = tuple(
        (
            scope,
            "revision."
            + _canonical_digest(
                {
                    "schema": "fastsim-planning-collision-scope/2",
                    "scope": scope,
                    # A catalog edit conservatively invalidates every scope;
                    # dynamic transforms retain precise per-entity revisions.
                    "catalog_content_sha256": composite.geometry_catalog.content_sha256,
                    "geometry_revision": composite.geometry_catalog.geometry_revision,
                    "geometry_ids": _stream_content_digest(
                        "fastsim-planning-collision-scope-geometry-ids/2",
                        tuple(entries_by_entity[scope.removeprefix("entity:")]),
                    ),
                    "transforms": _fold_precomputed_digests(
                        "fastsim-planning-collision-scope-transforms/2",
                        transforms_by_entity[scope.removeprefix("entity:")],
                    ),
                }
            ),
        )
        for scope in scopes
    )
    return scopes, WorldDependencyStamp(
        composite.scene_state.generation,
        scene_revision,
        collision_revision,
        scoped_revisions,
    )


def _publication(composite: _Composite, dependency: WorldDependencyStamp) -> PlanningPublicationIdentity:
    payload = {
        "run_id": composite.scene_state.run_id,
        "plan_digest": composite.scene_catalog.plan_digest,
        "provider_id": composite.provider_id,
        "world_id": composite.world_id,
        "environment_index": composite.environment_index,
        "generation": composite.scene_state.generation,
        "raw_sequence": composite.scene_state.sequence,
        "sim_tick": composite.scene_state.sim_tick,
        "dependency": dependency,
    }
    return PlanningPublicationIdentity(
        run_id=composite.scene_state.run_id,
        plan_digest=composite.scene_catalog.plan_digest,
        provider_id=composite.provider_id,
        world_id=composite.world_id,
        environment_index=composite.environment_index,
        generation=composite.scene_state.generation,
        raw_sequence=composite.scene_state.sequence,
        sim_tick=composite.scene_state.sim_tick,
        publication_sha256=_canonical_digest(payload),
    )


@dataclass(slots=True)
class _CaptureCounters:
    captures_opened: int = 0
    captures_closed: int = 0
    resources_opened: int = 0
    resources_closed: int = 0
    revalidations_opened: int = 0
    revalidations_closed: int = 0
    submissions_issued: int = 0


class ScopedPlanningCaptureGrant:
    """One plugin's revocable coherent planning authority."""

    __slots__ = (
        "_active",
        "_binding",
        "_captures",
        "_counter",
        "_counters",
        "_lock",
        "_owns_session",
        "_profile",
        "_provider",
        "_target_digest",
        "_targets",
        "_token",
    )

    def __init__(
        self,
        provider: PlanningReadProvider,
        token: _RevocationToken,
        binding: PluginBinding,
        targets: tuple[ControlTargetDescriptor, ...],
        *,
        owns_session: Callable[[str], bool],
        profile: str = "collision-aware",
    ) -> None:
        capture_composite = getattr(provider, "capture_composite", None)
        if not callable(capture_composite):
            raise TypeError("planning.capture requires a coherent capture provider")
        if profile not in {"static", "collision-aware"}:
            raise ValueError("planning capture profile is invalid")
        if not targets:
            raise ValueError("planning.capture requires at least one authorized control target")
        self._provider = cast(_CoherentProvider, provider)
        self._token = token
        self._binding = binding
        self._targets = tuple(
            sorted(
                targets,
                key=lambda item: (
                    item.entity_id.encode("utf-8"),
                    item.resource_group.encode("utf-8"),
                    item.binding_role.encode("utf-8"),
                ),
            )
        )
        self._target_digest = _target_catalog_digest(self._targets)
        self._owns_session = owns_session
        self._profile = profile
        self._counter = 0
        self._lock = threading.RLock()
        self._captures: set[_PlanningCaptureLease] = set()
        self._active = True
        self._counters = _CaptureCounters()

    @property
    def service_id(self) -> str:
        return PLANNING_CAPTURE_SERVICE_ID

    @property
    def counters(self) -> Mapping[str, int]:
        with self._lock:
            values = {name: getattr(self._counters, name) for name in _CaptureCounters.__dataclass_fields__}
        return MappingProxyType(values)

    async def capture(
        self,
        *,
        session_id: str,
        geometry: bool | None = None,
        timeout: float | None = None,
    ) -> _PlanningCaptureLease:
        timeout = _positive_timeout(timeout)
        self._token.require_active(self.service_id)
        if type(session_id) is not str or not session_id or not self._owns_session(session_id):
            raise PlanningCaptureError(
                "CAPTURE_AUTHORIZATION_MISMATCH",
                "planning capture session is not owned by this plugin grant",
            ) from None
        if geometry is not None and type(geometry) is not bool:
            raise PlanningCaptureError(
                "CAPTURE_PROFILE_MISMATCH",
                "requested geometry selector must be an exact boolean or null",
            ) from None
        if self._profile == "static" and geometry is True:
            raise PlanningCaptureError(
                "CAPTURE_PROFILE_MISMATCH",
                "requested geometry exceeds the compiled planning profile",
            ) from None
        effective_profile = "static" if self._profile == "static" or geometry is False else "collision-aware"

        async def open_capture() -> _PlanningCaptureLease:
            composite = await asyncio.to_thread(self._provider.capture_composite)
            with self._lock:
                if not self._active:
                    raise PlanningCaptureError("CAPTURE_REVOKED", "planning capture service was revoked") from None
                self._counter += 1
                capture_ordinal = self._counter
            view = self._build_view(
                composite,
                session_id=session_id,
                capture_ordinal=capture_ordinal,
                profile=effective_profile,
            )
            lease = _PlanningCaptureLease(self, view, composite)
            with self._lock:
                if not self._active:
                    raise PlanningCaptureError("CAPTURE_REVOKED", "planning capture service was revoked") from None
                self._captures.add(lease)
                self._counters.captures_opened += 1
            return lease

        try:
            return await open_capture() if timeout is None else await asyncio.wait_for(open_capture(), timeout)
        except TimeoutError:
            raise PlanningCaptureError("CAPTURE_TIMEOUT", "planning capture acquisition timed out") from None

    def _build_view(
        self,
        composite: _Composite,
        *,
        session_id: str,
        capture_ordinal: int,
        profile: str,
    ) -> PlanningCaptureView:
        if profile not in {"static", "collision-aware"}:
            raise PlanningCaptureError(
                "CAPTURE_PROFILE_MISMATCH",
                "effective planning capture profile is invalid",
            ) from None
        generation = composite.scene_state.generation
        if generation != self._provider.generation:
            raise PlanningCaptureError("CAPTURE_STALE", "planning publication changed during capture") from None
        scopes, dependency = _world_dependency(composite, profile=profile)
        publication = _publication(composite, dependency)
        authorization_digest = _canonical_digest(
            {
                "schema": "fastsim-dependency-authorization/1",
                "run_id": composite.scene_state.run_id,
                "plan_digest": composite.scene_catalog.plan_digest,
                "provider_id": composite.provider_id,
                "world_id": composite.world_id,
                "environment_index": composite.environment_index,
                "generation": generation,
                "plugin": self._binding.instance,
                "session": session_id,
                "profile": profile,
                "scopes": scopes,
                "targets": self._target_digest,
            }
        )
        capture_id = f"capture-{capture_ordinal:08d}"
        observation = ControlObservationRef(
            run_id=composite.scene_state.run_id,
            generation=generation,
            sim_tick=composite.scene_state.sim_tick,
            sim_time_s=composite.scene_state.sim_time_s,
            sequence=composite.scene_state.sequence,
            captured_monotonic_ns=composite.scene_state.captured_monotonic_ns,
            schema_version="fastsim.planning.capture-observation@1",
        )
        geometry_catalog = composite.geometry_catalog if profile == "collision-aware" else None
        geometry_transforms = composite.geometry_transforms if profile == "collision-aware" else None
        resources = () if geometry_catalog is None else _resource_refs(geometry_catalog)
        return PlanningCaptureView(
            schema_version="fastsim-planning-capture/1",
            capture_id=capture_id,
            run_id=composite.scene_state.run_id,
            plan_digest=composite.scene_catalog.plan_digest,
            generation=generation,
            plugin_instance_id=self._binding.instance,
            session_id=session_id,
            profile=cast(str, profile),
            publication=publication,
            authorization_digest=authorization_digest,
            dependency_scope_universe=scopes,
            dependency=dependency,
            observation_ref=observation,
            targets=self._targets,
            scene_catalog=composite.scene_catalog,
            scene_state=composite.scene_state,
            frame_catalog=composite.frame_catalog,
            frame_transforms=composite.frame_transforms,
            geometry_catalog=geometry_catalog,
            geometry_transforms=geometry_transforms,
            geometry_resources=resources,
        )

    async def _resolve(
        self,
        lease: _PlanningCaptureLease | _PlanningRevalidationLease,
        ref: PlanningGeometryResourceRef,
        timeout: float | None,
    ) -> ResolvedGeometryResource:
        timeout = _positive_timeout(timeout)
        view = lease.view
        if type(ref) is not PlanningGeometryResourceRef or ref not in view.geometry_resources:
            raise PlanningCaptureError(
                "CAPTURE_RESOURCE_REVOKED",
                "geometry resource ref does not belong to this live capture",
            ) from None

        async def resolve() -> ResolvedGeometryResource:
            resource = await self._provider.resolve_geometry(ref.geometry_id, ref.representation)
            descriptor = resource.descriptor
            if descriptor.byte_size > _RESOURCE_LIMIT_BYTES or (
                descriptor.run_id,
                descriptor.generation,
                descriptor.catalog_revision,
                descriptor.geometry_revision,
                descriptor.geometry_id,
                descriptor.representation,
                descriptor.format,
                descriptor.sha256,
            ) != (
                view.run_id,
                view.generation,
                ref.catalog_revision,
                ref.geometry_revision,
                ref.geometry_id,
                ref.representation,
                ref.content_profile,
                ref.sha256,
            ):
                resource.close()
                raise PlanningCaptureError(
                    "CAPTURE_RESOURCE_REVOKED",
                    "resolved geometry resource differs from the captured descriptor",
                ) from None
            lease._retain_resource(resource)
            with self._lock:
                self._counters.resources_opened += 1
            return resource

        try:
            return await resolve() if timeout is None else await asyncio.wait_for(resolve(), timeout)
        except TimeoutError:
            raise PlanningCaptureError("CAPTURE_TIMEOUT", "geometry resource resolve timed out") from None

    async def _revalidate(
        self,
        lease: _PlanningCaptureLease,
        expected_motion_entities: tuple[str, ...],
        timeout: float | None,
    ) -> _PlanningRevalidationLease:
        timeout = _positive_timeout(timeout)
        if type(expected_motion_entities) is not tuple or len(expected_motion_entities) > _MAX_EXPECTED_MOTION:
            raise PlanningCaptureError("CAPTURE_AUTHORIZATION_MISMATCH", "expected motion set is invalid") from None
        if len(set(expected_motion_entities)) != len(expected_motion_entities) or expected_motion_entities != tuple(
            sorted(expected_motion_entities, key=str.encode)
        ):
            raise PlanningCaptureError(
                "CAPTURE_AUTHORIZATION_MISMATCH",
                "expected motion set must be unique and canonical",
            ) from None
        allowed_entities = frozenset(str(value) for value in self._binding.bindings.values())
        if any(entity not in allowed_entities for entity in expected_motion_entities):
            raise PlanningCaptureError(
                "CAPTURE_AUTHORIZATION_MISMATCH",
                "expected motion entity is outside the plugin binding",
            ) from None

        async def revalidate() -> _PlanningRevalidationLease:
            composite = await asyncio.to_thread(self._provider.capture_composite)
            with self._lock:
                if not self._active:
                    raise PlanningCaptureError("CAPTURE_REVOKED", "planning capture service was revoked") from None
                self._counter += 1
                ordinal = self._counter
            validated = self._build_view(
                composite,
                session_id=lease.view.session_id,
                capture_ordinal=ordinal,
                profile=lease.view.profile,
            )
            planned = lease.view
            if validated.generation != planned.generation:
                raise PlanningCaptureError("CAPTURE_RESET", "simulation reset during planning") from None
            if (
                validated.profile,
                validated.authorization_digest,
                validated.targets,
            ) != (
                planned.profile,
                planned.authorization_digest,
                planned.targets,
            ) or not _planning_world_equivalent(
                lease._composite,
                composite,
                profile=planned.profile,
            ):
                raise PlanningCaptureError("CAPTURE_STALE", "planning dependency changed during planning") from None
            target_digest = self._target_digest
            revalidation_digest = _canonical_digest(
                {
                    "planned_from": planned.capture_id,
                    "validated_at": validated.capture_id,
                    "run_id": planned.run_id,
                    "plan_digest": planned.plan_digest,
                    "generation": planned.generation,
                    "session_id": planned.session_id,
                    "profile": planned.profile,
                    "authorization_digest": planned.authorization_digest,
                    "planned_publication": planned.publication,
                    "validated_publication": validated.publication,
                    "dependency": validated.dependency,
                    "observation": validated.observation_ref.observation_id,
                    "target_catalog_digest": target_digest,
                    "expected_motion_entities": expected_motion_entities,
                }
            )
            result = PlanningRevalidation(
                schema_version="fastsim-planning-revalidation/1",
                planned_from_capture_id=planned.capture_id,
                validated_at_capture_id=validated.capture_id,
                run_id=planned.run_id,
                plan_digest=planned.plan_digest,
                generation=planned.generation,
                session_id=planned.session_id,
                profile=cast(str, planned.profile),
                authorization_digest=planned.authorization_digest,
                revalidation_digest=revalidation_digest,
                planned_publication=planned.publication,
                validated_publication=validated.publication,
                dependency=validated.dependency,
                validated_observation_ref=validated.observation_ref,
                target_catalog_digest=target_digest,
                expected_motion_entities=expected_motion_entities,
            )
            # Both profiles originate from the coherent planning publication
            # plane, whose observation identity is intentionally separate from
            # Runtime's ordinary observation registry.  A one-shot authority
            # handle therefore seals static and collision-aware submissions;
            # geometry presence remains governed by the profile itself.
            expires = time.monotonic_ns() + _CAPTURE_TTL_NS
            submission = PlanningSubmissionHandle(
                schema_version="fastsim-planning-submission/1",
                handle_id=f"planning-submit-{ordinal:08d}",
                run_id=planned.run_id,
                generation=planned.generation,
                plugin_instance_id=planned.plugin_instance_id,
                session_id=planned.session_id,
                expires_at_monotonic_ns=expires,
            )

            def validate_chunk(chunk: ControlChunk) -> None:
                details = chunk.provenance.details.get("fastsim.planning_dependency")
                if not isinstance(details, Mapping) or dict(details) != dict(result.provenance_details):
                    raise PlanningCaptureError(
                        "PLANNING_SUBMISSION_MISMATCH",
                        "control chunk planning provenance does not match revalidation",
                    ) from None
                if chunk.dependency != result.dependency or chunk.observation != result.validated_observation_ref:
                    raise PlanningCaptureError(
                        "PLANNING_SUBMISSION_MISMATCH",
                        "control chunk planning facts do not match revalidation",
                    ) from None

            register_planning_submission(submission, planned.plan_digest, validate_chunk)
            with self._lock:
                self._counters.submissions_issued += 1
            result_lease = _PlanningRevalidationLease(self, lease, validated, result, submission)
            try:
                lease._retain_revalidation(result_lease)
            except BaseException:
                await result_lease.close()
                raise
            with self._lock:
                self._counters.revalidations_opened += 1
            return result_lease

        try:
            return await revalidate() if timeout is None else await asyncio.wait_for(revalidate(), timeout)
        except TimeoutError:
            raise PlanningCaptureError("CAPTURE_TIMEOUT", "planning revalidation timed out") from None

    def _discard_capture(self, lease: _PlanningCaptureLease) -> None:
        with self._lock:
            if lease in self._captures:
                self._captures.remove(lease)
                self._counters.captures_closed += 1

    def _resource_closed(self) -> None:
        with self._lock:
            self._counters.resources_closed += 1

    def _revalidation_closed(self) -> None:
        with self._lock:
            self._counters.revalidations_closed += 1

    async def _revoke(self, deadline: float) -> None:
        del deadline
        with self._lock:
            if not self._active:
                return
            self._active = False
            captures = tuple(self._captures)
        for capture in captures:
            await capture._revoke()


class _PlanningCaptureLease:
    __slots__ = (
        "_closed",
        "_composite",
        "_expires",
        "_grant",
        "_lock",
        "_resources",
        "_revalidations",
        "_revoked",
        "_view",
    )

    def __init__(
        self,
        grant: ScopedPlanningCaptureGrant,
        view: PlanningCaptureView,
        composite: _Composite,
    ) -> None:
        self._grant = grant
        self._view = view
        self._composite = composite
        self._expires = time.monotonic_ns() + _CAPTURE_TTL_NS
        self._closed = False
        self._lock = threading.RLock()
        self._revoked = False
        self._resources: list[ResolvedGeometryResource] = []
        self._revalidations: set[_PlanningRevalidationLease] = set()

    @property
    def view(self) -> PlanningCaptureView:
        with self._lock:
            if self._closed:
                code = "CAPTURE_REVOKED" if self._revoked else "CAPTURE_CLOSED"
                raise PlanningCaptureError(code, "planning capture lease is closed") from None
        return self._view

    @property
    def expires_at_monotonic_ns(self) -> int:
        return self._expires

    async def heartbeat(self) -> int:
        with self._lock:
            if self._closed:
                code = "CAPTURE_REVOKED" if self._revoked else "CAPTURE_CLOSED"
                raise PlanningCaptureError(code, "planning capture lease is closed") from None
        self._grant._token.require_active(self._grant.service_id)
        self._expires = time.monotonic_ns() + _CAPTURE_TTL_NS
        return self._expires

    async def resolve_resource(
        self,
        ref: PlanningGeometryResourceRef,
        *,
        timeout: float | None = None,
    ) -> ResolvedGeometryResource:
        return await self._grant._resolve(self, ref, timeout)

    async def revalidate(
        self,
        *,
        expected_motion_entities: tuple[str, ...] = (),
        timeout: float | None = None,
    ) -> _PlanningRevalidationLease:
        with self._lock:
            if self._closed:
                code = "CAPTURE_REVOKED" if self._revoked else "CAPTURE_CLOSED"
                raise PlanningCaptureError(code, "planning capture lease is closed") from None
        return await self._grant._revalidate(self, expected_motion_entities, timeout)

    async def _revoke(self) -> None:
        with self._lock:
            self._revoked = True
        await self.close()

    def _retain_resource(self, resource: ResolvedGeometryResource) -> None:
        with self._lock:
            if self._closed:
                resource.close()
                raise PlanningCaptureError("CAPTURE_CLOSED", "planning capture lease is closed") from None
            self._resources.append(resource)

    def _retain_revalidation(self, lease: _PlanningRevalidationLease) -> None:
        with self._lock:
            if self._closed:
                raise PlanningCaptureError("CAPTURE_CLOSED", "planning capture lease is closed") from None
            self._revalidations.add(lease)

    def _discard_revalidation(self, lease: _PlanningRevalidationLease) -> None:
        with self._lock:
            self._revalidations.discard(lease)

    async def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            resources = tuple(self._resources)
            self._resources.clear()
            revalidations = tuple(self._revalidations)
            self._revalidations.clear()
        failure: BaseException | None = None
        for revalidation in revalidations:
            try:
                await revalidation.close()
            except BaseException as error:
                if failure is None:
                    failure = error
        for resource in resources:
            try:
                if not resource.closed:
                    resource.close()
                    self._grant._resource_closed()
            except BaseException as error:
                if failure is None:
                    failure = error
        self._grant._discard_capture(self)
        if failure is not None:
            raise failure


class _PlanningRevalidationLease:
    __slots__ = (
        "_closed",
        "_grant",
        "_lock",
        "_owner",
        "_resources",
        "_result",
        "_submission",
        "_view",
    )

    def __init__(
        self,
        grant: ScopedPlanningCaptureGrant,
        owner: _PlanningCaptureLease,
        view: PlanningCaptureView,
        result: PlanningRevalidation,
        submission: PlanningSubmissionHandle | None,
    ) -> None:
        self._grant = grant
        self._owner = owner
        self._view = view
        self._result = result
        self._submission = submission
        self._closed = False
        self._lock = threading.RLock()
        self._resources: list[ResolvedGeometryResource] = []

    @property
    def view(self) -> PlanningCaptureView:
        return self._view

    @property
    def result(self) -> PlanningRevalidation:
        return self._result

    @property
    def validated_at(self) -> PlanningCaptureView:
        return self._view

    @property
    def submission(self) -> PlanningSubmissionHandle | None:
        return self._submission

    @property
    def provenance_details(self) -> Mapping[str, object]:
        return self._result.provenance_details

    @property
    def expires_at_monotonic_ns(self) -> int:
        return (
            time.monotonic_ns() + _CAPTURE_TTL_NS
            if self._submission is None
            else self._submission.expires_at_monotonic_ns
        )

    async def heartbeat(self) -> int:
        with self._lock:
            if self._closed:
                raise PlanningCaptureError("CAPTURE_CLOSED", "planning revalidation lease is closed") from None
        return self.expires_at_monotonic_ns

    async def resolve_resource(
        self,
        ref: PlanningGeometryResourceRef,
        *,
        timeout: float | None = None,
    ) -> ResolvedGeometryResource:
        return await self._grant._resolve(self, ref, timeout)

    def _retain_resource(self, resource: ResolvedGeometryResource) -> None:
        with self._lock:
            if self._closed:
                resource.close()
                raise PlanningCaptureError("CAPTURE_CLOSED", "planning revalidation lease is closed") from None
            self._resources.append(resource)

    async def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            resources = tuple(self._resources)
            self._resources.clear()
            submission = self._submission
        failure: BaseException | None = None
        for resource in resources:
            try:
                if not resource.closed:
                    resource.close()
                    self._grant._resource_closed()
            except BaseException as error:
                if failure is None:
                    failure = error
        try:
            if submission is not None:
                revoke_planning_submission(submission)
        except BaseException as error:
            if failure is None:
                failure = error
        self._owner._discard_revalidation(self)
        self._grant._revalidation_closed()
        if failure is not None:
            raise failure


__all__ = ("ScopedPlanningCaptureGrant",)
