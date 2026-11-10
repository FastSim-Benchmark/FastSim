"""Portable coherent planning-capture contracts.

The capture service pins the scene, frame graph, articulation state, collision
catalog, and control target catalog at one committed publication.  Heavy
geometry bytes stay behind :meth:`PlanningCaptureLease.resolve_resource` and
are therefore never copied through the observation hot path.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, Protocol, cast, runtime_checkable

from fastsim.control import ControlObservationRef, WorldDependencyStamp

from .frames import FrameCatalogSnapshot, TransformStamped
from .geometry import (
    GeometryCatalogSnapshot,
    GeometryContentProfile,
    GeometryRepresentation,
    GeometryTransformSnapshot,
    ResolvedGeometryResource,
    ResolvedGeometryResourceBatch,
)
from .scene import SceneCatalogSnapshot, SceneStateSnapshot
from .services import ControlTargetDescriptor

PlanningMotionContract = Literal["tree-planned", "physical-joints"]


def _motion_contract(value: object) -> PlanningMotionContract:
    if type(value) is not str or value not in ("tree-planned", "physical-joints"):
        raise ValueError("motion_contract must be tree-planned or physical-joints")
    return cast(PlanningMotionContract, value)


PLANNING_CAPTURE_SERVICE_KEY = "planning.capture"
PLANNING_CAPTURE_SERVICE_ID = "fastsim.planning.capture@1"

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MAX_TEXT_BYTES = 4096


def _identifier(value: object, label: str) -> str:
    if type(value) is not str or _ID.fullmatch(value) is None:
        raise TypeError(f"{label} must be an exact stable identifier")
    if len(value.encode("utf-8")) > _MAX_TEXT_BYTES:
        raise ValueError(f"{label} exceeds {_MAX_TEXT_BYTES} UTF-8 bytes")
    return value


def _sha256(value: object, label: str) -> str:
    if type(value) is not str or _SHA256.fullmatch(value) is None:
        raise TypeError(f"{label} must be a lowercase SHA-256 string")
    return value


def _positive_int(value: object, label: str) -> int:
    if type(value) is not int or value <= 0:
        raise TypeError(f"{label} must be a positive exact integer")
    return value


def _canonical_ids(value: object, label: str, *, allow_empty: bool = True) -> tuple[str, ...]:
    if type(value) is not tuple:
        raise TypeError(f"{label} must be an immutable tuple")
    result = tuple(_identifier(item, label) for item in value)
    if not allow_empty and not result:
        raise ValueError(f"{label} must not be empty")
    if len(result) > 100_000:
        raise ValueError(f"{label} exceeds the planning capture limit")
    if len(set(result)) != len(result) or result != tuple(sorted(result, key=lambda item: item.encode("utf-8"))):
        raise ValueError(f"{label} must be unique and canonically ordered")
    return result


@dataclass(frozen=True, slots=True)
class PlanningPublicationIdentity:
    run_id: str
    plan_digest: str
    provider_id: str
    world_id: str
    environment_index: int
    generation: int
    raw_sequence: int
    sim_tick: int
    publication_sha256: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _identifier(self.run_id, "publication run_id"))
        object.__setattr__(self, "plan_digest", _sha256(self.plan_digest, "publication plan_digest"))
        object.__setattr__(self, "provider_id", _identifier(self.provider_id, "publication provider_id"))
        object.__setattr__(self, "world_id", _identifier(self.world_id, "publication world_id"))
        if type(self.environment_index) is not int or self.environment_index < 0:
            raise TypeError("publication environment_index must be a non-negative exact integer")
        object.__setattr__(self, "generation", _positive_int(self.generation, "publication generation"))
        if type(self.raw_sequence) is not int or self.raw_sequence < 0:
            raise TypeError("publication raw_sequence must be a non-negative exact integer")
        if type(self.sim_tick) is not int or self.sim_tick < 0:
            raise TypeError("publication sim_tick must be a non-negative exact integer")
        object.__setattr__(
            self,
            "publication_sha256",
            _sha256(self.publication_sha256, "publication sha256"),
        )


@dataclass(frozen=True, slots=True)
class PlanningGeometryResourceRef:
    resource_ref_id: str
    geometry_id: str
    representation: GeometryRepresentation
    content_profile: GeometryContentProfile
    sha256: str
    catalog_revision: int
    geometry_revision: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "resource_ref_id", _identifier(self.resource_ref_id, "resource ref ID"))
        object.__setattr__(self, "geometry_id", _identifier(self.geometry_id, "geometry ID"))
        if type(self.representation) is not GeometryRepresentation:
            raise TypeError("planning resource representation must be an exact GeometryRepresentation")
        if type(self.content_profile) is not GeometryContentProfile:
            raise TypeError("planning resource content_profile must be an exact GeometryContentProfile")
        object.__setattr__(self, "sha256", _sha256(self.sha256, "planning resource sha256"))
        object.__setattr__(
            self,
            "catalog_revision",
            _positive_int(self.catalog_revision, "planning resource catalog_revision"),
        )
        object.__setattr__(
            self,
            "geometry_revision",
            _positive_int(self.geometry_revision, "planning resource geometry_revision"),
        )


@dataclass(frozen=True, slots=True)
class PlanningCaptureView:
    schema_version: Literal["fastsim-planning-capture/1"]
    capture_id: str
    run_id: str
    plan_digest: str
    generation: int
    plugin_instance_id: str
    session_id: str
    profile: Literal["static", "collision-aware"]
    publication: PlanningPublicationIdentity
    authorization_digest: str
    dependency_scope_universe: tuple[str, ...]
    dependency: WorldDependencyStamp
    observation_ref: ControlObservationRef
    targets: tuple[ControlTargetDescriptor, ...]
    scene_catalog: SceneCatalogSnapshot
    scene_state: SceneStateSnapshot
    frame_catalog: FrameCatalogSnapshot
    frame_transforms: tuple[TransformStamped, ...]
    geometry_catalog: GeometryCatalogSnapshot | None
    geometry_transforms: GeometryTransformSnapshot | None
    geometry_resources: tuple[PlanningGeometryResourceRef, ...]
    object_angular_tolerances: tuple[tuple[str, float], ...] = ()

    def __post_init__(self) -> None:
        if self.schema_version != "fastsim-planning-capture/1":
            raise ValueError("unsupported planning capture schema")
        for name in ("capture_id", "run_id", "plugin_instance_id", "session_id"):
            object.__setattr__(self, name, _identifier(getattr(self, name), f"planning capture {name}"))
        object.__setattr__(self, "plan_digest", _sha256(self.plan_digest, "planning capture plan_digest"))
        object.__setattr__(self, "generation", _positive_int(self.generation, "planning capture generation"))
        if self.profile not in {"static", "collision-aware"}:
            raise ValueError("planning capture profile is invalid")
        if type(self.publication) is not PlanningPublicationIdentity:
            raise TypeError("planning capture publication must be exact")
        object.__setattr__(
            self,
            "authorization_digest",
            _sha256(self.authorization_digest, "planning capture authorization_digest"),
        )
        scopes = _canonical_ids(self.dependency_scope_universe, "planning dependency scopes")
        object.__setattr__(self, "dependency_scope_universe", scopes)
        if type(self.dependency) is not WorldDependencyStamp:
            raise TypeError("planning capture dependency must be WorldDependencyStamp")
        if type(self.observation_ref) is not ControlObservationRef:
            raise TypeError("planning capture observation_ref must be ControlObservationRef")
        if (
            type(self.targets) is not tuple
            or not self.targets
            or any(type(item) is not ControlTargetDescriptor for item in self.targets)
        ):
            raise TypeError("planning capture targets must be a non-empty exact descriptor tuple")
        if len(self.targets) > 100_000:
            raise ValueError("planning capture target catalog exceeds its limit")
        target_keys = tuple((item.entity_id, item.resource_group, item.binding_role) for item in self.targets)
        if len(set(target_keys)) != len(target_keys):
            raise ValueError("planning capture target catalog contains duplicates")
        exact_values = (
            (self.run_id, self.plan_digest, self.generation),
            (self.publication.run_id, self.publication.plan_digest, self.publication.generation),
            (self.scene_catalog.run_id, self.scene_catalog.plan_digest, self.scene_catalog.generation),
            (self.frame_catalog.run_id, self.frame_catalog.plan_digest, self.frame_catalog.generation),
        )
        if len(set(exact_values)) != 1:
            raise ValueError("planning capture static publications do not share one identity")
        if (self.scene_state.run_id, self.scene_state.generation) != (self.run_id, self.generation):
            raise ValueError("planning capture scene state identity differs")
        if (self.dependency.generation, self.observation_ref.generation) != (
            self.generation,
            self.generation,
        ) or self.observation_ref.run_id != self.run_id:
            raise ValueError("planning capture control envelope differs")
        if self.profile == "static":
            if (
                scopes
                or self.geometry_catalog is not None
                or self.geometry_transforms is not None
                or self.geometry_resources
            ):
                raise ValueError("static planning capture cannot contain collision geometry")
        else:
            if not scopes or self.geometry_catalog is None or self.geometry_transforms is None:
                raise ValueError("collision-aware planning capture requires the complete geometry publication")
            geometry_identity = (
                self.geometry_catalog.run_id,
                self.geometry_catalog.plan_digest,
                self.geometry_catalog.generation,
            )
            if geometry_identity != exact_values[0]:
                raise ValueError("planning capture geometry publication differs")
        if type(self.frame_transforms) is not tuple or any(
            type(item) is not TransformStamped for item in self.frame_transforms
        ):
            raise TypeError("planning capture frame_transforms must be an exact immutable tuple")
        if type(self.geometry_resources) is not tuple or any(
            type(item) is not PlanningGeometryResourceRef for item in self.geometry_resources
        ):
            raise TypeError("planning capture geometry_resources must be an exact immutable tuple")
        policies = self.object_angular_tolerances
        if type(policies) is not tuple or len(policies) > 100_000:
            raise TypeError("planning capture object angular policies must be a bounded immutable tuple")
        objects = (
            {item.entity_id for item in self.scene_catalog.entities if item.kind == "object" and item.enabled}
            if policies else set()
        )
        canonical = []
        for item in policies:
            if type(item) is not tuple or len(item) != 2:
                raise TypeError("planning capture object angular policy must be an exact pair")
            entity_id, angle = item
            entity_id = _identifier(entity_id, "planning capture object angular policy entity")
            if entity_id not in objects:
                raise ValueError("planning capture angular policy requires an enabled captured object")
            if type(angle) is not float or not math.isfinite(angle) or angle < 0.0:
                raise ValueError("planning capture object angle must be a finite nonnegative canonical float")
            canonical.append((entity_id, angle))
        if len({entity_id for entity_id, _ in canonical}) != len(canonical):
            raise ValueError("planning capture object angular policies contain duplicates")
        object.__setattr__(self, "object_angular_tolerances", tuple(sorted(canonical)))


@dataclass(frozen=True, slots=True, weakref_slot=True)
class PlanningSubmissionHandle:
    schema_version: Literal["fastsim-planning-submission/1"]
    handle_id: str
    run_id: str
    generation: int
    plugin_instance_id: str
    session_id: str
    expires_at_monotonic_ns: int
    motion_contract: PlanningMotionContract = "tree-planned"

    def __post_init__(self) -> None:
        _motion_contract(self.motion_contract)
        if self.schema_version != "fastsim-planning-submission/1":
            raise ValueError("unsupported planning submission schema")
        for name in ("handle_id", "run_id", "plugin_instance_id", "session_id"):
            object.__setattr__(self, name, _identifier(getattr(self, name), f"planning submission {name}"))
        object.__setattr__(self, "generation", _positive_int(self.generation, "planning submission generation"))
        object.__setattr__(
            self,
            "expires_at_monotonic_ns",
            _positive_int(self.expires_at_monotonic_ns, "planning submission expiry"),
        )


@dataclass(frozen=True, slots=True)
class PlanningRevalidation:
    schema_version: Literal["fastsim-planning-revalidation/1"]
    planned_from_capture_id: str
    validated_at_capture_id: str
    run_id: str
    plan_digest: str
    generation: int
    session_id: str
    profile: Literal["static", "collision-aware"]
    authorization_digest: str
    revalidation_digest: str
    planned_publication: PlanningPublicationIdentity
    validated_publication: PlanningPublicationIdentity
    dependency: WorldDependencyStamp
    validated_observation_ref: ControlObservationRef
    target_catalog_digest: str
    expected_motion_entities: tuple[str, ...]
    motion_contract: PlanningMotionContract = "tree-planned"

    def __post_init__(self) -> None:
        _motion_contract(self.motion_contract)
        if self.schema_version != "fastsim-planning-revalidation/1":
            raise ValueError("unsupported planning revalidation schema")
        for name in ("planned_from_capture_id", "validated_at_capture_id", "run_id", "session_id"):
            object.__setattr__(self, name, _identifier(getattr(self, name), f"planning revalidation {name}"))
        object.__setattr__(self, "plan_digest", _sha256(self.plan_digest, "planning revalidation plan_digest"))
        object.__setattr__(self, "generation", _positive_int(self.generation, "planning revalidation generation"))
        if self.profile not in {"static", "collision-aware"}:
            raise ValueError("planning revalidation profile is invalid")
        for name in ("authorization_digest", "revalidation_digest", "target_catalog_digest"):
            object.__setattr__(self, name, _sha256(getattr(self, name), f"planning revalidation {name}"))
        if (
            type(self.planned_publication) is not PlanningPublicationIdentity
            or type(self.validated_publication) is not PlanningPublicationIdentity
        ):
            raise TypeError("planning revalidation requires exact publication identities")
        expected_static = (self.run_id, self.plan_digest, self.generation)
        if any(
            (publication.run_id, publication.plan_digest, publication.generation) != expected_static
            for publication in (self.planned_publication, self.validated_publication)
        ):
            raise ValueError("planning revalidation publication identity differs")
        if (
            self.planned_publication.provider_id,
            self.planned_publication.world_id,
            self.planned_publication.environment_index,
        ) != (
            self.validated_publication.provider_id,
            self.validated_publication.world_id,
            self.validated_publication.environment_index,
        ):
            raise ValueError("planning provider identity changed during revalidation")
        if (
            type(self.dependency) is not WorldDependencyStamp
            or type(self.validated_observation_ref) is not ControlObservationRef
        ):
            raise TypeError("planning revalidation requires exact dependency and observation values")
        object.__setattr__(
            self,
            "expected_motion_entities",
            _canonical_ids(self.expected_motion_entities, "expected motion entities"),
        )

    @property
    def provenance_details(self) -> Mapping[str, object]:
        return MappingProxyType(
            {
                "authorization_digest": self.authorization_digest,
                "expected_motion_entities": self.expected_motion_entities,
                "environment_index": self.validated_publication.environment_index,
                "plan_digest": self.plan_digest,
                "planned_from_capture_id": self.planned_from_capture_id,
                "planned_publication_sha256": self.planned_publication.publication_sha256,
                "profile": self.profile,
                "motion_contract": self.motion_contract,
                "provider_id": self.validated_publication.provider_id,
                "revalidation_digest": self.revalidation_digest,
                "run_id": self.run_id,
                "schema_version": "fastsim-planning-dependency/1",
                "target_catalog_digest": self.target_catalog_digest,
                "validated_at_capture_id": self.validated_at_capture_id,
                "validated_publication_sha256": self.validated_publication.publication_sha256,
                "validated_raw_sequence": self.validated_publication.raw_sequence,
                "validated_sim_tick": self.validated_publication.sim_tick,
                "world_id": self.validated_publication.world_id,
            }
        )


class PlanningCaptureError(RuntimeError):
    """Stable non-native failure returned by the coherent capture authority."""

    def __init__(self, code: str, message: str) -> None:
        self.code = _identifier(code, "planning capture error code")
        if type(message) is not str or not message or len(message.encode("utf-8")) > _MAX_TEXT_BYTES:
            raise TypeError("planning capture error message must be bounded UTF-8")
        self.message = message
        super().__init__(message)
        self.__cause__ = None
        self.__context__ = None


@runtime_checkable
class PlanningRevalidationLease(Protocol):
    @property
    def result(self) -> PlanningRevalidation: ...

    @property
    def validated_at(self) -> PlanningCaptureView: ...

    @property
    def submission(self) -> PlanningSubmissionHandle | None: ...

    @property
    def provenance_details(self) -> Mapping[str, object]: ...

    @property
    def expires_at_monotonic_ns(self) -> int: ...

    async def heartbeat(self) -> int: ...

    async def resolve_resource(
        self,
        ref: PlanningGeometryResourceRef,
        *,
        timeout: float | None = None,
    ) -> ResolvedGeometryResource: ...

    async def close(self) -> None: ...


@runtime_checkable
class PlanningGeometryBatchRevalidationLease(PlanningRevalidationLease, Protocol):
    """Optional additive batch-resource extension for revalidation leases."""

    async def resolve_many(
        self,
        refs: tuple[PlanningGeometryResourceRef, ...] | None = None,
        *,
        timeout: float | None = None,
    ) -> ResolvedGeometryResourceBatch: ...


@runtime_checkable
class PlanningCaptureLease(Protocol):
    @property
    def view(self) -> PlanningCaptureView: ...

    @property
    def expires_at_monotonic_ns(self) -> int: ...

    async def heartbeat(self) -> int: ...

    async def resolve_resource(
        self,
        ref: PlanningGeometryResourceRef,
        *,
        timeout: float | None = None,
    ) -> ResolvedGeometryResource: ...

    async def revalidate(
        self,
        *,
        expected_motion_entities: tuple[str, ...] = (),
        motion_contract: PlanningMotionContract = "tree-planned",
        timeout: float | None = None,
    ) -> PlanningRevalidationLease: ...

    async def close(self) -> None: ...


@runtime_checkable
class PlanningGeometryBatchCaptureLease(PlanningCaptureLease, Protocol):
    """Optional additive batch-resource extension for coherent captures."""

    async def resolve_many(
        self,
        refs: tuple[PlanningGeometryResourceRef, ...] | None = None,
        *,
        timeout: float | None = None,
    ) -> ResolvedGeometryResourceBatch: ...


@runtime_checkable
class PlanningCaptureService(Protocol):
    @property
    def service_id(self) -> str: ...

    async def capture(
        self,
        *,
        session_id: str,
        geometry: bool | None = None,
        timeout: float | None = None,
    ) -> PlanningCaptureLease: ...


__all__ = (
    "PLANNING_CAPTURE_SERVICE_ID",
    "PLANNING_CAPTURE_SERVICE_KEY",
    "PlanningCaptureError",
    "PlanningCaptureLease",
    "PlanningCaptureService",
    "PlanningCaptureView",
    "PlanningGeometryBatchCaptureLease",
    "PlanningGeometryBatchRevalidationLease",
    "PlanningGeometryResourceRef",
    "PlanningMotionContract",
    "PlanningPublicationIdentity",
    "PlanningRevalidation",
    "PlanningRevalidationLease",
    "PlanningSubmissionHandle",
)
