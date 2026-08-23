"""Scoped implementation of ``fastsim.planning.capture@1``."""

from __future__ import annotations

import asyncio
import hashlib
import math
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Protocol, cast

from fastsim.api.frames import FrameCatalogSnapshot, TransformStamped
from fastsim.api.geometry import (
    GeometryCatalogSnapshot,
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
from fastsim.api.scene import SceneCatalogSnapshot, SceneStateSnapshot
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


def _target_catalog_digest(targets: tuple[ControlTargetDescriptor, ...]) -> str:
    return _canonical_digest({"schema": "fastsim-control-target-catalog/1", "targets": targets})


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
            "catalog": composite.scene_catalog,
            "entity_states": composite.scene_state.entity_states,
            "link_states": composite.scene_state.link_states,
            "articulation_states": composite.scene_state.articulation_states,
            "attachments": composite.scene_state.attachments,
        }
    )
    if profile == "static":
        return (), WorldDependencyStamp(composite.scene_state.generation, scene_revision, "collision.static")

    collision_revision = "collision." + _canonical_digest(
        {
            "catalog": composite.geometry_catalog,
            "transforms": composite.geometry_transforms.transforms,
            "attachments": composite.geometry_transforms.attachments,
        }
    )
    entity_ids = tuple(sorted({item.entity_id for item in composite.geometry_catalog.entries}, key=str.encode))
    scopes = tuple(f"entity:{entity_id}" for entity_id in entity_ids)
    scoped_revisions = tuple(
        (
            scope,
            "revision."
            + _canonical_digest(
                {
                    "scope": scope,
                    "catalog": tuple(
                        item for item in composite.geometry_catalog.entries if f"entity:{item.entity_id}" == scope
                    ),
                    "transforms": tuple(
                        item
                        for item in composite.geometry_transforms.transforms
                        if any(
                            entry.geometry_id == item.geometry_id and f"entity:{entry.entity_id}" == scope
                            for entry in composite.geometry_catalog.entries
                        )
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
            lease = _PlanningCaptureLease(self, view)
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
        target_digest = _target_catalog_digest(self._targets)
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
                "targets": target_digest,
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
                validated.dependency,
                _target_catalog_digest(validated.targets),
            ) != (
                planned.profile,
                planned.authorization_digest,
                planned.dependency,
                _target_catalog_digest(planned.targets),
            ):
                raise PlanningCaptureError("CAPTURE_STALE", "planning dependency changed during planning") from None
            target_digest = _target_catalog_digest(planned.targets)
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
                    "dependency": planned.dependency,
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
                dependency=planned.dependency,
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
        "_expires",
        "_grant",
        "_lock",
        "_resources",
        "_revalidations",
        "_revoked",
        "_view",
    )

    def __init__(self, grant: ScopedPlanningCaptureGrant, view: PlanningCaptureView) -> None:
        self._grant = grant
        self._view = view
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
