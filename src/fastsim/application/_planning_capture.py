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
    ResolvedGeometryResourceBatch,
)
from fastsim.api.planning import (
    PLANNING_CAPTURE_SERVICE_ID,
    PlanningCaptureError,
    PlanningCaptureView,
    PlanningGeometryResourceRef,
    PlanningMotionContract,
    PlanningPublicationIdentity,
    PlanningRevalidation,
    PlanningSubmissionHandle,
    _motion_contract,
)
from fastsim.api.scene import (
    ArticulationState,
    AttachmentState,
    EntityState,
    LinkState,
    Pose,
    SceneCatalogSnapshot,
    SceneStateSnapshot,
)
from fastsim.api.services import ControlTargetDescriptor
from fastsim.control import ControlChunk, ControlObservationRef, WorldDependencyStamp
from fastsim.control._planning_submission import (
    register_planning_submission,
    revoke_planning_submission,
)
from fastsim.plan import content_digest
from fastsim.plugins.spi import PluginBinding

from ._planning_capture_tolerances import (
    CaptureTolerance,
    ObjectCaptureTolerance,
    ResolvedCaptureTolerances,
    resolve_capture_tolerances,
)
from ._planning_closures import closure_submission_validator
from ._planning_joint_limits import physical_joint_submission_validator
from ._planning_physical import _PhysicalPatch, _PhysicalRevisionToken
from ._planning_services import PlanningReadProvider

_CAPTURE_TTL_NS = 300_000_000_000
_RESOURCE_LIMIT_BYTES = 64 * 1024 * 1024
_MAX_EXPECTED_MOTION = 4096
_PLANNING_DIGEST_MAX_NODES = 10_000_000
_PLANNING_DIGEST_MAX_DEPTH = 64

# Planning revalidation compares the geometric facts consumed by the static
# planner in their declared SI units.  A continuously stepped physics solver
# does not publish bit-stable resting poses: drives, contacts, and constraints
# settle around their equilibrium even though the planner-visible world has
# not meaningfully moved.  Keep this deadband below the ordinary collision
# margin while staying above the measured Isaac/PhysX resting envelope.
_LINEAR_POSITION_TOLERANCE_M = 1.0e-3
_ANGULAR_POSITION_TOLERANCE_RAD = 1.0e-3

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


def _physical_revision_token(composite: _Composite) -> object:
    token = getattr(composite, "physical_revision_token", None)
    return token if type(token) is _PhysicalRevisionToken else composite


def _composite_generation(composite: _Composite) -> int:
    value = getattr(composite, "generation", None)
    return composite.scene_state.generation if type(value) is not int else value


def _composite_sequence(composite: _Composite) -> int:
    value = getattr(composite, "sequence", None)
    return composite.scene_state.sequence if type(value) is not int else value


def _composite_sim_tick(composite: _Composite) -> int:
    value = getattr(composite, "sim_tick", None)
    return composite.scene_state.sim_tick if type(value) is not int else value


def _composite_sim_time_s(composite: _Composite) -> float:
    value = getattr(composite, "sim_time_s", None)
    return composite.scene_state.sim_time_s if type(value) is not float else value


def _composite_captured_monotonic_ns(composite: _Composite) -> int:
    value = getattr(composite, "_captured_monotonic_ns", None)
    return composite.scene_state.captured_monotonic_ns if type(value) is not int else value


def _composite_run_id(composite: _Composite) -> str:
    return composite.scene_catalog.run_id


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


def _pose_equivalent(
    first: Pose, second: Pose, angular_tolerance: float = _ANGULAR_POSITION_TOLERANCE_RAD
) -> bool:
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
    if angular_tolerance == 0.0:
        return first.quat_xyzw == second.quat_xyzw
    dot = abs(sum(left * right for left, right in zip(first.quat_xyzw, second.quat_xyzw, strict=True)))
    angular_distance = 2.0 * math.acos(min(1.0, max(0.0, dot)))
    return angular_distance <= angular_tolerance


def _entity_state_equivalent(
    first: EntityState, second: EntityState, tolerances: ResolvedCaptureTolerances | None = None
) -> bool:
    return first == second or (
        first.entity_id == second.entity_id
        and _pose_equivalent(
            first.pose, second.pose,
            tolerances.entity_angles.get(first.entity_id, _ANGULAR_POSITION_TOLERANCE_RAD)
            if tolerances else _ANGULAR_POSITION_TOLERANCE_RAD,
        )
        # Raw PhysX velocity includes constraint/drive correction terms that
        # need not integrate into pose motion.  Static cuRobo captures do not
        # consume it, so velocity-only solver noise must not invalidate the
        # geometric planning dependency.
        and first.twist.frame_id == second.twist.frame_id
    )


def _link_state_equivalent(
    first: LinkState, second: LinkState, tolerances: ResolvedCaptureTolerances | None = None
) -> bool:
    return first == second or (
        first.link_id == second.link_id
        and _pose_equivalent(
            first.pose,
            second.pose,
            tolerances.link_angles.get(first.link_id, _ANGULAR_POSITION_TOLERANCE_RAD)
            if tolerances else _ANGULAR_POSITION_TOLERANCE_RAD,
        )
        and first.twist.frame_id == second.twist.frame_id
    )


def _joint_position_tolerance(unit: str) -> float:
    return _LINEAR_POSITION_TOLERANCE_M if unit == "m" else _ANGULAR_POSITION_TOLERANCE_RAD


def _articulation_state_equivalent(
    first: ArticulationState, second: ArticulationState, tolerances: ResolvedCaptureTolerances | None = None
) -> bool:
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
    # The static planner consumes the joint configuration, not instantaneous
    # solver velocities.  Position deltas still reject genuine articulation
    # motion; velocity-only changes are retained in the validated publication
    # for observation/audit without making the capture stale.
    return all(
        abs(left - right) <= (
            tolerances.joint_values.get((first.entity_id, joint_id, unit), _joint_position_tolerance(unit))
            if tolerances else _joint_position_tolerance(unit)
        )
        for left, right, unit, joint_id in zip(
            first.positions, second.positions, first.position_units, first.joint_ids, strict=True
        )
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


def _scene_state_equivalent(
    first: SceneStateSnapshot, second: SceneStateSnapshot, tolerances: ResolvedCaptureTolerances | None = None
) -> bool:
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
        _ordered_values_equivalent(
            first.entity_states, second.entity_states,
            lambda left, right: _entity_state_equivalent(left, right, tolerances),
        )
        and _ordered_values_equivalent(
            first.link_states, second.link_states, lambda left, right: _link_state_equivalent(left, right, tolerances)
        )
        and _ordered_values_equivalent(
            first.articulation_states,
            second.articulation_states,
            lambda left, right: _articulation_state_equivalent(left, right, tolerances),
        )
        and _ordered_values_equivalent(first.attachments, second.attachments, _attachment_state_equivalent)
    )


def _frame_transform_equivalent(
    first: TransformStamped, second: TransformStamped, tolerances: ResolvedCaptureTolerances | None = None
) -> bool:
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
    ) and _pose_equivalent(
        first.target_T_source,
        second.target_T_source,
        tolerances.frame_angle(first.target_frame, first.source_frame)
        if tolerances else _ANGULAR_POSITION_TOLERANCE_RAD,
    )


def _geometry_transform_equivalent(
    first: GeometryTransform, second: GeometryTransform, tolerances: ResolvedCaptureTolerances | None = None
) -> bool:
    return first == second or (
        first.geometry_id == second.geometry_id and _pose_equivalent(
            first.world_pose,
            second.world_pose,
            tolerances.geometry_angles.get(first.geometry_id, _ANGULAR_POSITION_TOLERANCE_RAD)
            if tolerances else _ANGULAR_POSITION_TOLERANCE_RAD,
        )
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
    tolerances: ResolvedCaptureTolerances | None = None,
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
        lambda left, right: _geometry_transform_equivalent(left, right, tolerances),
    ) and _ordered_values_equivalent(
        first.attachments,
        second.attachments,
        _geometry_attachment_equivalent,
    )


def _planning_world_equivalent(
    first: _Composite, second: _Composite, *, profile: str, tolerances: ResolvedCaptureTolerances | None = None
) -> bool:
    """Compare planner-visible facts without hashing stationary solver noise.

    Dynamic envelope counters intentionally do not participate. Static
    catalogs remain exact through their provider-validated revision/content
    identities. Planner-consumed positions are compared directly in SI units;
    raw solver velocities remain observable but do not invalidate a static
    geometric capture. No tolerance is accumulated across records or world
    magnitude.
    """

    if profile not in {"static", "collision-aware"}:
        return False
    if _physical_revision_token(first) is _physical_revision_token(second):
        return True
    if (
        first.provider_id,
        first.world_id,
        first.environment_index,
        first.scene_catalog.run_id,
        first.scene_catalog.plan_digest,
        first.scene_catalog.generation,
        first.scene_catalog.catalog_revision,
        first.scene_catalog.content_sha256,
        first.scene_catalog.point_closures,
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
        second.scene_catalog.point_closures,
        second.frame_catalog.run_id,
        second.frame_catalog.plan_digest,
        second.frame_catalog.generation,
        second.frame_catalog.catalog_revision,
        second.frame_catalog.content_sha256,
    ):
        return False
    if not _scene_state_equivalent(first.scene_state, second.scene_state, tolerances) or not _ordered_values_equivalent(
        first.frame_transforms,
        second.frame_transforms,
        lambda left, right: _frame_transform_equivalent(left, right, tolerances),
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
    return _geometry_transforms_equivalent(first.geometry_transforms, second.geometry_transforms, tolerances)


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
    run_id = _composite_run_id(composite)
    generation = _composite_generation(composite)
    raw_sequence = _composite_sequence(composite)
    sim_tick = _composite_sim_tick(composite)
    payload = {
        "run_id": run_id,
        "plan_digest": composite.scene_catalog.plan_digest,
        "provider_id": composite.provider_id,
        "world_id": composite.world_id,
        "environment_index": composite.environment_index,
        "generation": generation,
        "raw_sequence": raw_sequence,
        "sim_tick": sim_tick,
        "dependency": dependency,
    }
    return PlanningPublicationIdentity(
        run_id=run_id,
        plan_digest=composite.scene_catalog.plan_digest,
        provider_id=composite.provider_id,
        world_id=composite.world_id,
        environment_index=composite.environment_index,
        generation=generation,
        raw_sequence=raw_sequence,
        sim_tick=sim_tick,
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


@dataclass(frozen=True, slots=True)
class _CachedPlanningDependency:
    """Exact immutable dependency artifacts for one admitted publication.

    ``record_digests`` and ``scope_records`` are reserved for the changed-only
    v2 handoff.  They intentionally remain ``None`` until UniRoboSim publishes
    trusted dirty IDs; inferring changes from tick-level revisions would make a
    stationary world stale on every simulation tick.
    """

    composite: _Composite
    scopes: tuple[str, ...]
    dependency: WorldDependencyStamp
    publication: PlanningPublicationIdentity
    record_digests: Mapping[str, str] | None = None
    scope_records: Mapping[str, tuple[str, ...]] | None = None


@dataclass(frozen=True, slots=True)
class _SharedPhysicalDependency:
    """Provider-token-owned facts shared across every plugin grant."""

    scopes: tuple[str, ...]
    dependency: WorldDependencyStamp


def _chain_physical_revision(
    prefix: str,
    previous: str,
    patch_digest: str,
    scope: str | None = None,
) -> str:
    digest = hashlib.sha256()
    for value in ("fastsim-physical-revision-chain/1", prefix, previous, patch_digest, scope or ""):
        payload = value.encode("utf-8", "strict")
        digest.update(len(payload).to_bytes(4, "big"))
        digest.update(payload)
    return f"{prefix}.{digest.hexdigest()}"


def _incremental_physical_dependency(
    previous: _SharedPhysicalDependency,
    patch: _PhysicalPatch,
    *,
    generation: int,
    profile: str,
) -> _SharedPhysicalDependency:
    patch_digest = _stream_content_digest("fastsim-planning-physical-patch/1", patch)
    previous_dependency = previous.dependency
    scene_revision = previous_dependency.scene_revision
    if patch.affects_scene:
        scene_revision = _chain_physical_revision("scene", scene_revision, patch_digest)
    if profile == "static":
        dependency = WorldDependencyStamp(generation, scene_revision, "collision.static")
        return _SharedPhysicalDependency((), dependency)

    collision_revision = previous_dependency.collision_revision
    if patch.affects_collision:
        collision_revision = _chain_physical_revision(
            "collision",
            collision_revision,
            patch_digest,
        )
    affected_scopes = frozenset(f"entity:{entity_id}" for entity_id in patch.affected_geometry_entity_ids)
    scoped_revisions = tuple(
        (
            scope,
            (
                _chain_physical_revision("revision", revision, patch_digest, scope)
                if scope in affected_scopes
                else revision
            ),
        )
        for scope, revision in previous_dependency.scoped_revisions
    )
    dependency = WorldDependencyStamp(
        generation,
        scene_revision,
        collision_revision,
        scoped_revisions,
    )
    return _SharedPhysicalDependency(previous.scopes, dependency)


def _shared_physical_dependency(
    token: _PhysicalRevisionToken,
    composite: _Composite,
    profile: str,
) -> _SharedPhysicalDependency:
    """Single-flight cold or K-only dependency construction on a provider token."""

    while True:
        with token.condition:
            cached = token.artifacts.get(profile)
            if type(cached) is _SharedPhysicalDependency:
                return cached
            if profile not in token.building:
                token.building.add(profile)
                parent = token.parent
                patch = token.patch
                break
            token.condition.wait()

    try:
        parent_artifact: _SharedPhysicalDependency | None = None
        if parent is not None and patch is not None:
            with parent.condition:
                while profile in parent.building:
                    parent.condition.wait()
                candidate = parent.artifacts.get(profile)
                if type(candidate) is _SharedPhysicalDependency:
                    parent_artifact = candidate
        if parent_artifact is None or patch is None:
            scopes, dependency = _world_dependency(composite, profile=profile)
            built = _SharedPhysicalDependency(scopes, dependency)
        else:
            built = _incremental_physical_dependency(
                parent_artifact,
                patch,
                generation=_composite_generation(composite),
                profile=profile,
            )
    except BaseException:
        with token.condition:
            token.building.discard(profile)
            token.condition.notify_all()
        raise

    with token.condition:
        token.artifacts[profile] = built
        token.building.discard(profile)
        # One completed artifact is enough to break the strong lineage.  A
        # profile requested later can cold-build from this exact composite;
        # this prevents an unbounded token chain when only one profile is used.
        token.parent = None
        token.patch = None
        token.condition.notify_all()
        return built


class ScopedPlanningCaptureGrant:
    """One plugin's revocable coherent planning authority."""

    __slots__ = (
        "_active",
        "_binding",
        "_captures",
        "_counter",
        "_counters",
        "_dependency_authorizations",
        "_dependency_cache",
        "_dependency_composite",
        "_dependency_token",
        "_lock",
        "_owns_session",
        "_profile",
        "_provider",
        "_resolved_tolerances",
        "_resource_ref_catalog",
        "_resource_refs_cache",
        "_target_digest",
        "_targets",
        "_token",
        "_tolerance_catalogs",
        "_tolerance_profiles",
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
        tolerance_profiles: tuple[CaptureTolerance, ...] = (),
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
        self._tolerance_profiles = tolerance_profiles
        self._tolerance_catalogs: tuple[object, ...] = ()
        self._resolved_tolerances: ResolvedCaptureTolerances | None = None
        self._resource_ref_catalog: GeometryCatalogSnapshot | None = None
        self._resource_refs_cache: tuple[PlanningGeometryResourceRef, ...] = ()
        self._counter = 0
        self._lock = threading.RLock()
        self._dependency_composite: _Composite | None = None
        self._dependency_token: object | None = None
        self._dependency_cache: dict[str, _CachedPlanningDependency] = {}
        self._dependency_authorizations: dict[tuple[str, str], str] = {}
        self._captures: set[_PlanningCaptureLease] = set()
        self._active = True
        self._counters = _CaptureCounters()

    @property
    def service_id(self) -> str:
        return PLANNING_CAPTURE_SERVICE_ID

    def _capture_tolerances(self, composite: _Composite) -> ResolvedCaptureTolerances | None:
        if not self._tolerance_profiles:
            return None
        catalogs = (composite.scene_catalog, composite.frame_catalog, composite.geometry_catalog)
        with self._lock:
            if len(self._tolerance_catalogs) != len(catalogs) or any(
                left is not right for left, right in zip(self._tolerance_catalogs, catalogs, strict=False)
            ):
                self._resolved_tolerances = resolve_capture_tolerances(self._tolerance_profiles, *catalogs)
                self._tolerance_catalogs = catalogs
            return self._resolved_tolerances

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
            self._capture_tolerances(composite)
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

    def _validate_expected_motion_scope(self, composite: _Composite) -> None:
        entities = {entity.entity_id: entity for entity in composite.scene_catalog.entities}
        for entity_id in self._binding.planning_expected_motion_entities:
            entity = entities.get(entity_id)
            if entity is None or entity.kind != "object" or not entity.enabled:
                raise PlanningCaptureError(
                    "CAPTURE_AUTHORIZATION_MISMATCH",
                    "explicit expected motion scope is not an enabled scene object",
                ) from None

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
        self._validate_expected_motion_scope(composite)
        generation = _composite_generation(composite)
        if generation != self._provider.generation:
            raise PlanningCaptureError("CAPTURE_STALE", "planning publication changed during capture") from None
        cached = self._cached_dependency(composite, profile)
        scopes = cached.scopes
        dependency = cached.dependency
        publication = cached.publication
        authorization_digest = self._cached_authorization(
            composite,
            session_id=session_id,
            profile=profile,
            scopes=scopes,
        )
        capture_id = f"capture-{capture_ordinal:08d}"
        observation = ControlObservationRef(
            run_id=_composite_run_id(composite),
            generation=generation,
            sim_tick=_composite_sim_tick(composite),
            sim_time_s=_composite_sim_time_s(composite),
            sequence=_composite_sequence(composite),
            captured_monotonic_ns=_composite_captured_monotonic_ns(composite),
            schema_version="fastsim.planning.capture-observation@1",
        )
        geometry_catalog = composite.geometry_catalog if profile == "collision-aware" else None
        geometry_transforms = composite.geometry_transforms if profile == "collision-aware" else None
        resources = () if geometry_catalog is None else self._cached_resource_refs(geometry_catalog)
        return PlanningCaptureView(
            schema_version="fastsim-planning-capture/1",
            capture_id=capture_id,
            run_id=_composite_run_id(composite),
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
            object_angular_tolerances=tuple(sorted(
                (policy.entity_id, policy.angular_rad)
                for policy in self._tolerance_profiles if isinstance(policy, ObjectCaptureTolerance)
            )),
        )

    def _cached_dependency(
        self,
        composite: _Composite,
        profile: str,
    ) -> _CachedPlanningDependency:
        """Return exact artifacts without re-hashing one immutable publication."""

        token = _physical_revision_token(composite)
        with self._lock:
            if self._dependency_token is token:
                cached = self._dependency_cache.get(profile)
                if cached is not None:
                    if cached.composite is composite:
                        return cached
                    # A native unchanged update may advance observation/tick
                    # metadata while retaining the exact same physical facts.
                    # Reuse the dependency and build only its O(1) envelope.
                    refreshed = _CachedPlanningDependency(
                        composite=composite,
                        scopes=cached.scopes,
                        dependency=cached.dependency,
                        publication=_publication(composite, cached.dependency),
                        record_digests=cached.record_digests,
                        scope_records=cached.scope_records,
                    )
                    self._dependency_composite = composite
                    self._dependency_cache[profile] = refreshed
                    return refreshed
        if type(token) is _PhysicalRevisionToken:
            shared = _shared_physical_dependency(token, composite, profile)
            scopes, dependency = shared.scopes, shared.dependency
        else:
            scopes, dependency = _world_dependency(composite, profile=profile)
        cached = _CachedPlanningDependency(
            composite=composite,
            scopes=scopes,
            dependency=dependency,
            publication=_publication(composite, dependency),
        )
        with self._lock:
            if self._dependency_token is not token:
                self._dependency_token = token
                self._dependency_composite = composite
                self._dependency_cache.clear()
                self._dependency_authorizations.clear()
            else:
                self._dependency_composite = composite
            self._dependency_cache[profile] = cached
        return cached

    def _cached_authorization(
        self,
        composite: _Composite,
        *,
        session_id: str,
        profile: str,
        scopes: tuple[str, ...],
    ) -> str:
        key = (session_id, profile)
        with self._lock:
            if self._dependency_token is _physical_revision_token(composite):
                cached = self._dependency_authorizations.get(key)
                if cached is not None:
                    return cached
        authorization = _canonical_digest(
            {
                "schema": "fastsim-dependency-authorization/1",
                "run_id": _composite_run_id(composite),
                "plan_digest": composite.scene_catalog.plan_digest,
                "provider_id": composite.provider_id,
                "world_id": composite.world_id,
                "environment_index": composite.environment_index,
                "generation": _composite_generation(composite),
                "plugin": self._binding.instance,
                "session": session_id,
                "profile": profile,
                "scopes": scopes,
                "targets": self._target_digest,
                **(
                    {"expected_motion_entities": self._binding.planning_expected_motion_entities}
                    if self._binding.planning_expected_motion_entities
                    else {}
                ),
            }
        )
        with self._lock:
            if self._dependency_token is _physical_revision_token(composite):
                self._dependency_authorizations[key] = authorization
        return authorization

    def _cached_resource_refs(
        self,
        catalog: GeometryCatalogSnapshot,
    ) -> tuple[PlanningGeometryResourceRef, ...]:
        """Build immutable resource refs once per admitted catalog identity."""

        with self._lock:
            if self._resource_ref_catalog is catalog:
                return self._resource_refs_cache
        refs = _resource_refs(catalog)
        with self._lock:
            self._resource_ref_catalog = catalog
            self._resource_refs_cache = refs
        return refs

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

    async def _resolve_many(
        self,
        lease: _PlanningCaptureLease | _PlanningRevalidationLease,
        refs: tuple[PlanningGeometryResourceRef, ...] | None,
        timeout: float | None,
    ) -> ResolvedGeometryResourceBatch:
        timeout = _positive_timeout(timeout)
        view = lease.view
        geometry_ids: tuple[str, ...] | None
        if refs is None:
            # The provider's canonical all-resource selection corresponds to
            # this immutable capture catalog.  Keep the warm path O(1): do not
            # rebuild IDs or scan membership for the common full-world read.
            geometry_ids = () if view.geometry_catalog is None else None
        else:
            if type(refs) is not tuple:
                raise PlanningCaptureError(
                    "CAPTURE_RESOURCE_REVOKED",
                    "geometry resource refs must be an exact tuple or null",
                ) from None
            if any(type(ref) is not PlanningGeometryResourceRef for ref in refs):
                raise PlanningCaptureError(
                    "CAPTURE_RESOURCE_REVOKED",
                    "geometry resource ref does not belong to this live capture",
                ) from None
            available = frozenset(view.geometry_resources)
            if len(set(refs)) != len(refs) or any(ref not in available for ref in refs):
                raise PlanningCaptureError(
                    "CAPTURE_RESOURCE_REVOKED",
                    "geometry resource ref does not belong to this live capture",
                ) from None
            geometry_ids = tuple(ref.geometry_id for ref in refs)

        async def resolve() -> ResolvedGeometryResourceBatch:
            batch = await self._provider.resolve_geometry_many(geometry_ids)
            descriptors = batch.descriptors
            if refs is None:
                if len(descriptors) != len(view.geometry_resources):
                    batch.close()
                    raise PlanningCaptureError(
                        "CAPTURE_RESOURCE_REVOKED",
                        "resolved geometry batch differs from the captured catalog",
                    ) from None
                if descriptors:
                    first = descriptors[0]
                    if (
                        first.run_id != view.run_id
                        or first.generation != view.generation
                        or first.catalog_revision != view.geometry_catalog.catalog_revision
                        or first.geometry_revision != view.geometry_catalog.geometry_revision
                    ):
                        batch.close()
                        raise PlanningCaptureError(
                            "CAPTURE_RESOURCE_REVOKED",
                            "resolved geometry batch differs from the captured catalog",
                        ) from None
            else:
                if len(descriptors) != len(refs):
                    batch.close()
                    raise PlanningCaptureError(
                        "CAPTURE_RESOURCE_REVOKED",
                        "resolved geometry batch differs from the requested refs",
                    ) from None
                for descriptor, ref in zip(descriptors, refs, strict=True):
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
                        batch.close()
                        raise PlanningCaptureError(
                            "CAPTURE_RESOURCE_REVOKED",
                            "resolved geometry batch differs from the requested refs",
                        ) from None
            count = len(descriptors)
            lease._retain_batch(batch, count)
            with self._lock:
                self._counters.resources_opened += count
            return batch

        try:
            return await resolve() if timeout is None else await asyncio.wait_for(resolve(), timeout)
        except TimeoutError:
            raise PlanningCaptureError("CAPTURE_TIMEOUT", "geometry resource batch resolve timed out") from None

    async def _revalidate(
        self,
        lease: _PlanningCaptureLease,
        expected_motion_entities: tuple[str, ...],
        motion_contract: PlanningMotionContract,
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
        allowed_entities = frozenset(str(value) for value in self._binding.bindings.values()) | frozenset(
            self._binding.planning_expected_motion_entities
        )
        if any(entity not in allowed_entities for entity in expected_motion_entities):
            raise PlanningCaptureError(
                "CAPTURE_AUTHORIZATION_MISMATCH",
                "expected motion entity is outside the plugin binding",
            ) from None

        async def revalidate() -> _PlanningRevalidationLease:
            composite = await asyncio.to_thread(self._provider.capture_composite)
            self._validate_expected_motion_scope(composite)
            with self._lock:
                if not self._active:
                    raise PlanningCaptureError("CAPTURE_REVOKED", "planning capture service was revoked") from None
                self._counter += 1
                ordinal = self._counter
            planned = lease.view
            same_physical_revision = (
                _physical_revision_token(lease._composite) is _physical_revision_token(composite)
            )
            validated = (
                planned
                if same_physical_revision
                else self._build_view(
                    composite,
                    session_id=planned.session_id,
                    capture_ordinal=ordinal,
                    profile=planned.profile,
                )
            )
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
            ) or (
                not same_physical_revision
                and not _planning_world_equivalent(
                    lease._composite,
                    composite,
                    profile=planned.profile,
                    tolerances=self._capture_tolerances(lease._composite),
                )
            ):
                raise PlanningCaptureError("CAPTURE_STALE", "planning dependency changed during planning") from None
            target_digest = self._target_digest
            revalidation_digest = (
                lease._cached_revalidation_digest(expected_motion_entities)
                if same_physical_revision
                else None
            )
            if revalidation_digest is None:
                revalidation_digest = _canonical_digest(
                    {
                        "planned_from": planned.capture_id,
                        "validated_at": validated.capture_id,
                        "run_id": planned.run_id,
                        "plan_digest": planned.plan_digest,
                        "generation": planned.generation,
                        "session_id": planned.session_id,
                        "profile": planned.profile,
                        "motion_contract": motion_contract,
                        "authorization_digest": planned.authorization_digest,
                        "planned_publication": planned.publication,
                        "validated_publication": validated.publication,
                        "dependency": validated.dependency,
                        "observation": validated.observation_ref.observation_id,
                        "target_catalog_digest": target_digest,
                        "expected_motion_entities": expected_motion_entities,
                    }
                )
                if same_physical_revision:
                    lease._cache_revalidation_digest(expected_motion_entities, revalidation_digest)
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
                motion_contract=motion_contract,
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
                motion_contract=motion_contract,
            )

            validate_motion = (
                closure_submission_validator if motion_contract == "tree-planned"
                else physical_joint_submission_validator
            )(planned.scene_catalog, planned.scene_state, planned.targets)
            # Freeze facts before exposing the public result to the caller.
            expected_provenance = dict(result.provenance_details)
            expected_dependency = result.dependency
            expected_observation = result.validated_observation_ref

            def validate_chunk(chunk: ControlChunk) -> None:
                details = chunk.provenance.details.get("fastsim.planning_dependency")
                if not isinstance(details, Mapping) or dict(details) != expected_provenance:
                    raise PlanningCaptureError(
                        "PLANNING_SUBMISSION_MISMATCH",
                        "control chunk planning provenance does not match revalidation",
                    ) from None
                if chunk.dependency != expected_dependency or chunk.observation != expected_observation:
                    raise PlanningCaptureError(
                        "PLANNING_SUBMISSION_MISMATCH",
                        "control chunk planning facts do not match revalidation",
                    ) from None

                validate_motion(chunk)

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

    def _resource_closed(self, count: int = 1) -> None:
        with self._lock:
            self._counters.resources_closed += count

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
            self._dependency_composite = None
            self._dependency_token = None
            self._dependency_cache.clear()
            self._dependency_authorizations.clear()
            self._resource_ref_catalog = None
            self._resource_refs_cache = ()
            self._tolerance_catalogs = ()
            self._resolved_tolerances = None
        for capture in captures:
            await capture._revoke()


class _PlanningCaptureLease:
    __slots__ = (
        "_batches",
        "_closed",
        "_composite",
        "_expires",
        "_grant",
        "_lock",
        "_motion_contract",
        "_resources",
        "_revalidations",
        "_revoked",
        "_same_composite_revalidation_digests",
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
        self._batches: list[tuple[ResolvedGeometryResourceBatch, int]] = []
        self._resources: list[ResolvedGeometryResource] = []
        self._same_composite_revalidation_digests: dict[tuple[str, ...], str] = {}
        self._revalidations: set[_PlanningRevalidationLease] = set()
        self._motion_contract: PlanningMotionContract | None = None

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

    async def resolve_many(
        self,
        refs: tuple[PlanningGeometryResourceRef, ...] | None = None,
        *,
        timeout: float | None = None,
    ) -> ResolvedGeometryResourceBatch:
        return await self._grant._resolve_many(self, refs, timeout)

    async def revalidate(
        self,
        *,
        expected_motion_entities: tuple[str, ...] = (),
        motion_contract: PlanningMotionContract = "tree-planned",
        timeout: float | None = None,
    ) -> _PlanningRevalidationLease:
        with self._lock:
            if self._closed:
                code = "CAPTURE_REVOKED" if self._revoked else "CAPTURE_CLOSED"
                raise PlanningCaptureError(code, "planning capture lease is closed") from None
            try:
                selected = _motion_contract(motion_contract)
            except ValueError:
                raise PlanningCaptureError("PLANNING_MOTION_CONTRACT_INVALID", "invalid motion contract") from None
            if self._motion_contract is not None and self._motion_contract != selected:
                raise PlanningCaptureError(
                    "PLANNING_MOTION_CONTRACT_MISMATCH",
                    "capture lease motion contract is already sealed; capture again for a different contract",
                ) from None
            self._motion_contract = selected
        return await self._grant._revalidate(self, expected_motion_entities, selected, timeout)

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

    def _retain_batch(self, batch: ResolvedGeometryResourceBatch, count: int) -> None:
        with self._lock:
            if self._closed:
                batch.close()
                raise PlanningCaptureError("CAPTURE_CLOSED", "planning capture lease is closed") from None
            self._batches.append((batch, count))

    def _retain_revalidation(self, lease: _PlanningRevalidationLease) -> None:
        with self._lock:
            if self._closed:
                raise PlanningCaptureError("CAPTURE_CLOSED", "planning capture lease is closed") from None
            self._revalidations.add(lease)

    def _cached_revalidation_digest(self, expected_motion_entities: tuple[str, ...]) -> str | None:
        with self._lock:
            return self._same_composite_revalidation_digests.get(expected_motion_entities)

    def _cache_revalidation_digest(
        self,
        expected_motion_entities: tuple[str, ...],
        digest: str,
    ) -> None:
        with self._lock:
            if not self._closed:
                self._same_composite_revalidation_digests.setdefault(expected_motion_entities, digest)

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
            batches = tuple(self._batches)
            self._batches.clear()
            revalidations = tuple(self._revalidations)
            self._revalidations.clear()
            self._same_composite_revalidation_digests.clear()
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
        for batch, count in batches:
            try:
                if not batch.closed:
                    batch.close()
                    self._grant._resource_closed(count)
            except BaseException as error:
                if failure is None:
                    failure = error
        self._grant._discard_capture(self)
        if failure is not None:
            raise failure


class _PlanningRevalidationLease:
    __slots__ = (
        "_batches",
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
        self._batches: list[tuple[ResolvedGeometryResourceBatch, int]] = []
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

    async def resolve_many(
        self,
        refs: tuple[PlanningGeometryResourceRef, ...] | None = None,
        *,
        timeout: float | None = None,
    ) -> ResolvedGeometryResourceBatch:
        return await self._grant._resolve_many(self, refs, timeout)

    def _retain_resource(self, resource: ResolvedGeometryResource) -> None:
        with self._lock:
            if self._closed:
                resource.close()
                raise PlanningCaptureError("CAPTURE_CLOSED", "planning revalidation lease is closed") from None
            self._resources.append(resource)

    def _retain_batch(self, batch: ResolvedGeometryResourceBatch, count: int) -> None:
        with self._lock:
            if self._closed:
                batch.close()
                raise PlanningCaptureError("CAPTURE_CLOSED", "planning revalidation lease is closed") from None
            self._batches.append((batch, count))

    async def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            resources = tuple(self._resources)
            self._resources.clear()
            batches = tuple(self._batches)
            self._batches.clear()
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
        for batch, count in batches:
            try:
                if not batch.closed:
                    batch.close()
                    self._grant._resource_closed(count)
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
