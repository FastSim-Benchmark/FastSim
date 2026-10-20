"""Privileged root service and fixed-policy control clients.

Only the application composition root owns :class:`ControlService`.  Plugins
receive a :class:`BoundControlService` whose principal, resource scope, and
precedence were fixed before the plugin started.
"""

from __future__ import annotations

import asyncio
import math
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol, runtime_checkable

from fastsim.plan import ExecutionPlan, FrozenDict
from fastsim.plan._plugin_configuration import _configuration_lock_is_canonical

from .audit import ControlAuditHub
from .contracts import (
    ActuatorResource,
    ChunkResult,
    ControlChunk,
    ControlCompletionBoundaryReceipt,
    ControlContext,
    ResourceGroupId,
    ResourceSet,
    SessionPolicy,
)
from .errors import ControlSessionError, ControlTicketTimeoutError, ControlValidationError
from .targets import ControlTargetCapability, ControlTargetCatalogProvider, ControlTargetProvider
from .tickets import ChunkCompletionSink, ChunkTicket, ControlOperationTicket, ControlRequest, _normalize_timeout

_IDENTITY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
_SCOPE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:[._:/-][A-Za-z0-9]+)*$")
_PLAN_PLUGIN_FIELDS = frozenset(
    {
        "access",
        "bindings",
        "component",
        "config",
        "requirements",
        "role",
        "session",
    }
)
_PLAN_PLUGIN_OPTIONAL_FIELDS = frozenset({"configuration"})
_ACCESS_FIELDS = frozenset({"control", "observe", "services"})
_LEGACY_ACCESS_FIELDS = frozenset({"entity", "entities", "robot", "robots"})
_SESSION_FIELDS = frozenset({"freshness", "heartbeat", "lease"})


def _identity(value: object, label: str) -> str:
    if not isinstance(value, str) or not _IDENTITY.fullmatch(value):
        raise ControlValidationError(f"{label} must be a stable non-empty identifier")
    return value


@dataclass(frozen=True, slots=True)
class ExecutorSessionHandle:
    """Core-only capability returned by authority-linearized session opening."""

    session_id: str
    run_id: str
    opened_generation: int
    source_id: str
    _capability: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        _identity(self.session_id, "executor session ID")
        _identity(self.run_id, "executor run ID")
        _identity(self.source_id, "executor source ID")
        if (
            not isinstance(self.opened_generation, int)
            or isinstance(self.opened_generation, bool)
            or self.opened_generation <= 0
        ):
            raise ControlValidationError("executor session generation must be positive")
        if self._capability is None:
            raise ControlValidationError("executor session handle requires an opaque capability")


@dataclass(frozen=True, slots=True)
class ChunkAdmission:
    chunk_id: str
    session_id: str
    accepted_sequence: int
    accepted_tick: int
    generation: int
    received_monotonic_ns: int

    def __post_init__(self) -> None:
        _identity(self.chunk_id, "chunk admission chunk ID")
        _identity(self.session_id, "chunk admission session ID")
        counters = (
            self.accepted_sequence,
            self.accepted_tick,
            self.generation,
            self.received_monotonic_ns,
        )
        if any(not isinstance(value, int) or isinstance(value, bool) for value in counters):
            raise ControlValidationError("chunk admission counters must be integers")
        if (
            self.accepted_sequence <= 0
            or self.accepted_tick < 0
            or self.generation <= 0
            or self.received_monotonic_ns <= 0
        ):
            raise ControlValidationError("chunk admission sequence/tick/generation are invalid")


@dataclass(frozen=True, slots=True)
class ControlSubmission:
    """Short admission and long execution are deliberately separate tickets."""

    admission: ControlRequest[ControlOperationTicket[ChunkAdmission]]
    execution: ChunkTicket

    def __post_init__(self) -> None:
        if not isinstance(self.admission, ControlRequest):
            raise ControlValidationError("control submission requires an admission request")
        if not isinstance(self.execution, ChunkTicket):
            raise ControlValidationError("control submission requires a chunk execution ticket")

    def wait_admitted(self, timeout: float | None = None) -> ChunkAdmission:
        deadline = _deadline(timeout)
        runtime_ticket = self.admission.result(_remaining(deadline))
        return runtime_ticket.result(_remaining(deadline))

    async def wait_admitted_async(self, timeout: float | None = None) -> ChunkAdmission:
        deadline = _deadline(timeout)
        runtime_ticket = await self.admission.async_result(_remaining(deadline))
        return await asyncio.to_thread(runtime_ticket.result, _remaining(deadline))

    def wait_result(self, timeout: float | None = None) -> ChunkResult:
        return self.execution.result(timeout)

    async def wait_result_async(self, timeout: float | None = None) -> ChunkResult:
        return await self.execution.async_result(timeout)


@runtime_checkable
class ControlChunkExecutorPort(Protocol):
    """Handoff implemented by the independent ControlChunkExecutor/authority owner.

    Every ``request_*`` method only enqueues bounded work on ControlChunkExecutor's
    coordination loop and returns immediately.  The resulting ControlRequest
    resolves when that loop has produced a control-owned authority operation
    ticket (or a committed read result). Caller timeouts never cancel either layer.
    """

    @property
    def run_id(self) -> str: ...

    @property
    def completion_sink(self) -> ChunkCompletionSink: ...

    def request_start(self) -> ControlRequest[None]: ...

    def request_open_session(
        self,
        policy: SessionPolicy,
    ) -> ControlRequest[ControlOperationTicket[ExecutorSessionHandle]]: ...

    def reclaim_abandoned_session(self, handle: ExecutorSessionHandle) -> None: ...

    def request_submit(
        self,
        handle: ExecutorSessionHandle,
        chunk: ControlChunk,
        ticket: ChunkTicket,
        planning_submission: object | None = None,
    ) -> ControlRequest[ControlOperationTicket[ChunkAdmission]]: ...

    def request_cancel(
        self,
        handle: ExecutorSessionHandle,
        chunk_id: str,
    ) -> ControlRequest[ControlOperationTicket[bool]]: ...

    def request_heartbeat(
        self,
        handle: ExecutorSessionHandle,
    ) -> ControlRequest[ControlOperationTicket[None]]: ...

    def request_close_session(
        self,
        handle: ExecutorSessionHandle,
    ) -> ControlRequest[ControlOperationTicket[None]]: ...

    def request_context(
        self,
        handle: ExecutorSessionHandle,
    ) -> ControlRequest[ControlContext]: ...

    def request_query(
        self,
        handle: ExecutorSessionHandle,
        chunk_id: str,
    ) -> ControlRequest[ChunkTicket]: ...

    def request_close(self) -> ControlRequest[None]: ...


@runtime_checkable
class ControlCompletionBoundaryPort(Protocol):
    """Additive trusted seam implemented by completion-aware executors."""

    def request_completion_boundary(
        self,
    ) -> ControlRequest[ControlOperationTicket[ControlCompletionBoundaryReceipt]]: ...


class ControlPolicyFactory:
    """Trusted conversion from immutable plan precedence and plugin scope."""

    def __init__(
        self,
        plan: ExecutionPlan,
        *,
        max_observation_age_sim_s: float | None = None,
        lease_timeout_wall_s: float | None = None,
        heartbeat_timeout_wall_s: float | None = None,
    ) -> None:
        if not isinstance(plan, ExecutionPlan):
            raise TypeError("control policy factory requires ExecutionPlan")
        self._plan = plan
        self._max_observation_age_sim_s = _optional_positive_seconds(
            max_observation_age_sim_s,
            "deployment max_observation_age_sim_s override",
        )
        self._lease_timeout_wall_s = _optional_positive_seconds(
            lease_timeout_wall_s,
            "deployment lease_timeout_wall_s override",
        )
        self._heartbeat_timeout_wall_s = _optional_positive_seconds(
            heartbeat_timeout_wall_s,
            "deployment heartbeat_timeout_wall_s override",
        )

    def for_plugin(self, plugin_name: str) -> SessionPolicy:
        component, requirements, bindings, access, session = _compiled_plugin_policy_blocks(self._plan, plugin_name)
        _require_locked_control_capability(self._plan, plugin_name, component)

        precedence_value = self._plan.control.get("precedence", ())
        if not isinstance(precedence_value, tuple):
            raise ControlValidationError("ExecutionPlan.control.precedence must be an immutable tuple")
        if any(not isinstance(item, str) for item in precedence_value):
            raise ControlValidationError("ExecutionPlan.control.precedence entries must be plugin instance names")
        precedence = tuple(precedence_value)
        if len(set(precedence)) != len(precedence):
            raise ControlValidationError("ExecutionPlan.control.precedence must not contain duplicates")
        if plugin_name not in precedence:
            raise ControlValidationError(f"plugin {plugin_name!r} has no configured control precedence")

        services, control_groups, observation_channels = _validated_access_scope(access, plugin_name)
        _validate_access_within_requirements(
            plugin_name=plugin_name,
            requirements=requirements,
            services=services,
            control_groups=control_groups,
            observation_channels=observation_channels,
        )

        resources: list[ActuatorResource] = []
        for role, groups in sorted(control_groups.items()):
            entity = bindings.get(role)
            if not isinstance(role, str) or not isinstance(entity, str):
                raise ControlValidationError(f"plugin {plugin_name!r} has unresolved control role {role!r}")
            _identity(role, f"plugin {plugin_name!r} control binding role")
            _identity(entity, f"plugin {plugin_name!r} bound entity")
            if (
                not isinstance(groups, tuple)
                or not groups
                or any(not isinstance(group, str) for group in groups)
                or len(set(groups)) != len(groups)
            ):
                raise ControlValidationError(
                    f"plugin {plugin_name!r} access.control.{role} must contain unique actuator groups"
                )
            for group in groups:
                resources.append(ActuatorResource(entity, ResourceGroupId(group)))
        if not resources:
            raise ControlValidationError(f"plugin {plugin_name!r} has no authorized actuator resources")

        unexpected_session = sorted(set(session) - _SESSION_FIELDS)
        if unexpected_session:
            raise ControlValidationError(
                f"plugin {plugin_name!r} session contains unsupported fields: {', '.join(unexpected_session)}"
            )
        session_max_age = _session_positive_seconds(
            session,
            section="freshness",
            field_name="max_observation_age_sim_s",
            plugin_name=plugin_name,
        )
        session_lease_timeout = _session_positive_seconds(
            session,
            section="lease",
            field_name="timeout_s",
            plugin_name=plugin_name,
        )
        session_heartbeat_timeout = _session_positive_seconds(
            session,
            section="heartbeat",
            field_name="timeout_s",
            plugin_name=plugin_name,
        )
        # Replay commands may span many wall-clock seconds while the backend
        # advances recorded simulation time. Keep their active chunk lease
        # bounded but long enough for the replay contract; catalog defaults
        # from older installed plugin builds must not silently collapse it.
        if plugin_name == "replay":
            session_lease_timeout = max(session_lease_timeout, 120.0)
        return SessionPolicy(
            principal_id=f"plugin:{plugin_name}",
            source_id=plugin_name,
            allowed_resources=ResourceSet(tuple(resources)),
            observation_channels=observation_channels,
            precedence_tier=precedence.index(plugin_name),
            priority=0,
            max_observation_age_sim_s=(
                self._max_observation_age_sim_s if self._max_observation_age_sim_s is not None else session_max_age
            ),
            lease_timeout_wall_s=(
                self._lease_timeout_wall_s if self._lease_timeout_wall_s is not None else session_lease_timeout
            ),
            heartbeat_timeout_wall_s=(
                self._heartbeat_timeout_wall_s
                if self._heartbeat_timeout_wall_s is not None
                else session_heartbeat_timeout
            ),
        )


def _compiled_plugin_policy_blocks(
    plan: ExecutionPlan,
    plugin_name: str,
) -> tuple[
    FrozenDict[str, object],
    FrozenDict[str, object],
    FrozenDict[str, object],
    FrozenDict[str, object],
    FrozenDict[str, object],
]:
    _identity(plugin_name, "plugin instance name")
    raw = plan.plugins.get(plugin_name)
    if not isinstance(raw, FrozenDict):
        raise ControlValidationError(f"plugin {plugin_name!r} is absent from ExecutionPlan.plugins")
    fields = frozenset(raw)
    unexpected_fields = fields - _PLAN_PLUGIN_FIELDS - _PLAN_PLUGIN_OPTIONAL_FIELDS
    if not fields >= _PLAN_PLUGIN_FIELDS or unexpected_fields:
        missing = ", ".join(sorted(_PLAN_PLUGIN_FIELDS - fields)) or "<none>"
        unexpected = ", ".join(sorted(unexpected_fields)) or "<none>"
        raise ControlValidationError(
            f"plugin {plugin_name!r} has invalid compiled contract; missing: {missing}; unexpected: {unexpected}"
        )
    if "configuration" in fields and not _configuration_lock_is_canonical(raw["configuration"]):
        raise ControlValidationError(
            f"plugin {plugin_name!r} compiled configuration must be a canonical immutable configuration-lock/1"
        )
    role = raw.get("role")
    if not isinstance(role, str):
        raise ControlValidationError(f"plugin {plugin_name!r} has invalid compiled role")
    blocks = tuple(raw.get(name) for name in ("component", "requirements", "bindings", "access", "session", "config"))
    if any(not isinstance(value, FrozenDict) for value in blocks):
        raise ControlValidationError(f"plugin {plugin_name!r} compiled contract blocks must be immutable mappings")
    component, requirements, bindings, access, session, _ = blocks
    assert isinstance(component, FrozenDict)
    assert isinstance(requirements, FrozenDict)
    assert isinstance(bindings, FrozenDict)
    assert isinstance(access, FrozenDict)
    assert isinstance(session, FrozenDict)
    return component, requirements, bindings, access, session


def _require_locked_control_capability(
    plan: ExecutionPlan,
    plugin_name: str,
    component: FrozenDict[str, object],
) -> None:
    identity = component.get("identity")
    version = component.get("version")
    variant = component.get("variant")
    manifest_sha256 = component.get("manifest_sha256")
    if not all(isinstance(value, str) and value for value in (identity, version, variant, manifest_sha256)):
        raise ControlValidationError(f"plugin {plugin_name!r} has invalid compiled component identity")
    matches = tuple(
        resolved
        for resolved in plan.components
        if resolved.identity == identity
        and resolved.version == version
        and resolved.variant == variant
        and resolved.manifest_sha256 == manifest_sha256
    )
    if len(matches) != 1:
        raise ControlValidationError(
            f"plugin {plugin_name!r} component identity must resolve to exactly one locked Plugin component"
        )
    resolved = matches[0]
    if resolved.kind != "plugin":
        raise ControlValidationError(f"plugin {plugin_name!r} component identity resolved to non-Plugin kind")
    if "plugin.control_producer" not in resolved.capabilities:
        raise ControlValidationError(
            f"plugin {plugin_name!r} does not declare plugin.control_producer in its locked component capabilities"
        )


def _validated_access_scope(
    access: FrozenDict[str, object],
    plugin_name: str,
) -> tuple[tuple[str, ...], FrozenDict[str, object], tuple[str, ...]]:
    fields = frozenset(access)
    obsolete = sorted(fields & _LEGACY_ACCESS_FIELDS)
    if obsolete:
        raise ControlValidationError(
            f"plugin {plugin_name!r} uses obsolete access fields {', '.join(obsolete)}; "
            "entity selection belongs in bindings"
        )
    if not fields >= _ACCESS_FIELDS or fields - _ACCESS_FIELDS - {"planning"}:
        missing = ", ".join(sorted(_ACCESS_FIELDS - fields)) or "<none>"
        unexpected = ", ".join(sorted(fields - _ACCESS_FIELDS)) or "<none>"
        raise ControlValidationError(
            f"plugin {plugin_name!r} access must contain exactly services/control/observe; "
            f"missing: {missing}; unexpected: {unexpected}"
        )
    from fastsim._planning_scope import expected_motion_scope

    try:
        expected_motion_scope(access)
    except ValueError as error:
        raise ControlValidationError(str(error)) from error
    services = access.get("services")
    control_groups = access.get("control")
    observation_channels = access.get("observe")
    if not _is_stable_scope_tuple(services):
        raise ControlValidationError(
            f"plugin {plugin_name!r} access.services must be an immutable unique stable string tuple"
        )
    if not isinstance(control_groups, FrozenDict):
        raise ControlValidationError(f"plugin {plugin_name!r} access.control must be an immutable role mapping")
    if (
        not isinstance(observation_channels, tuple)
        or any(not isinstance(channel, str) for channel in observation_channels)
        or len(set(observation_channels)) != len(observation_channels)
    ):
        raise ControlValidationError(f"plugin {plugin_name!r} access.observe must be an immutable unique string tuple")
    assert isinstance(services, tuple)
    return services, control_groups, observation_channels


def _session_positive_seconds(
    session: FrozenDict[str, object],
    *,
    section: str,
    field_name: str,
    plugin_name: str,
) -> float | None:
    if section not in session:
        return None
    value = session[section]
    if not isinstance(value, FrozenDict):
        raise ControlValidationError(f"plugin {plugin_name!r} session.{section} must be an immutable mapping")
    fields = frozenset(value)
    expected = frozenset({field_name})
    if fields != expected:
        missing = ", ".join(sorted(expected - fields)) or "<none>"
        unexpected = ", ".join(sorted(fields - expected)) or "<none>"
        raise ControlValidationError(
            f"plugin {plugin_name!r} session.{section} must contain exactly {field_name}; "
            f"missing: {missing}; unexpected: {unexpected}"
        )
    result = _optional_positive_seconds(
        value.get(field_name),
        f"plugin {plugin_name!r} session.{section}.{field_name}",
    )
    if result is None:
        raise ControlValidationError(
            f"plugin {plugin_name!r} session.{section}.{field_name} must be finite and positive when provided"
        )
    return result


def _validate_access_within_requirements(
    *,
    plugin_name: str,
    requirements: FrozenDict[str, object],
    services: tuple[str, ...],
    control_groups: FrozenDict[str, object],
    observation_channels: tuple[object, ...],
) -> None:
    allowed_services = requirements.get("services")
    allowed_control = requirements.get("control_groups")
    allowed_observe = requirements.get("observation_channels")
    if not _is_stable_scope_tuple(allowed_services):
        raise ControlValidationError(
            f"plugin {plugin_name!r} requirement services must be an immutable unique stable string tuple"
        )
    if not isinstance(allowed_control, FrozenDict) or not isinstance(allowed_observe, tuple):
        raise ControlValidationError(
            f"plugin {plugin_name!r} requirements must declare immutable control_groups and observation_channels"
        )

    assert isinstance(allowed_services, tuple)
    unauthorized_services = sorted(set(services) - set(allowed_services))
    if unauthorized_services:
        raise ControlValidationError(
            f"plugin {plugin_name!r} access.services exceeds manifest requirements: {', '.join(unauthorized_services)}"
        )

    for role, groups in control_groups.items():
        allowed_groups = allowed_control.get(role)
        if (
            not isinstance(groups, tuple)
            or any(not isinstance(group, str) for group in groups)
            or len(set(groups)) != len(groups)
            or not isinstance(allowed_groups, tuple)
            or any(not isinstance(group, str) for group in allowed_groups)
            or len(set(allowed_groups)) != len(allowed_groups)
        ):
            raise ControlValidationError(
                f"plugin {plugin_name!r} access.control.{role} is not authorized by manifest requirements"
            )
        unauthorized = sorted(set(groups) - set(allowed_groups))
        if unauthorized:
            raise ControlValidationError(
                f"plugin {plugin_name!r} access.control.{role} exceeds manifest requirements: "
                f"{', '.join(str(group) for group in unauthorized)}"
            )

    if any(not isinstance(channel, str) for channel in allowed_observe) or len(set(allowed_observe)) != len(
        allowed_observe
    ):
        raise ControlValidationError(
            f"plugin {plugin_name!r} requirement observation_channels must be an immutable string sequence"
        )
    unauthorized_observe = sorted(set(observation_channels) - set(allowed_observe))
    if unauthorized_observe:
        raise ControlValidationError(
            f"plugin {plugin_name!r} access.observe exceeds manifest requirements: "
            f"{', '.join(str(channel) for channel in unauthorized_observe)}"
        )


def _is_stable_scope_tuple(value: object) -> bool:
    return (
        isinstance(value, tuple)
        and all(isinstance(item, str) and _SCOPE_NAME.fullmatch(item) is not None for item in value)
        and len(set(value)) == len(value)
    )


def _optional_positive_seconds(value: object | None, label: str) -> float | None:
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ControlValidationError(f"{label} must be finite and positive when provided")
    try:
        result = float(value)
    except (OverflowError, ValueError) as error:
        raise ControlValidationError(f"{label} must be finite and positive when provided") from error
    if not math.isfinite(result) or result <= 0.0:
        raise ControlValidationError(f"{label} must be finite and positive when provided")
    return result


class ControlService:
    """Privileged composition-root service; never place it in plugin context."""

    def __init__(self, executor: ControlChunkExecutorPort):
        if not isinstance(executor, ControlChunkExecutorPort):
            raise TypeError("executor does not implement ControlChunkExecutorPort")
        self._executor = executor

    @property
    def run_id(self) -> str:
        return self._executor.run_id

    @property
    def audit_hub(self) -> ControlAuditHub:
        """Return the trusted audit root without widening the executor protocol."""

        try:
            audit = self._executor.audit_hub
        except BaseException as error:
            raise ControlValidationError("control audit is unavailable") from error
        if not isinstance(audit, ControlAuditHub):
            raise ControlValidationError("control audit is unavailable")
        return audit

    @property
    def audit_subscriber_count(self) -> int:
        """Return the trusted live audit subscriber count for startup gating."""

        return self.audit_hub.subscriber_count

    @property
    def audit_sequence(self) -> int:
        """Return the trusted last control-audit source sequence, or zero."""

        return self.audit_hub.last_sequence

    def start(self, timeout: float | None = None) -> None:
        self._executor.request_start().result(timeout)

    def request_completion_boundary(
        self,
    ) -> ControlRequest[ControlOperationTicket[ControlCompletionBoundaryReceipt]]:
        """Atomically close control admission and request its terminal cut."""

        executor = self._executor
        if not isinstance(executor, ControlCompletionBoundaryPort):
            raise ControlValidationError("control completion boundary is unavailable")
        return executor.request_completion_boundary()

    async def start_async(self, timeout: float | None = None) -> None:
        await self._executor.request_start().async_result(timeout)

    def bind_session_factory(self, policy: SessionPolicy) -> BoundControlService:
        if not isinstance(policy, SessionPolicy):
            raise TypeError("bound control service requires trusted SessionPolicy")
        return BoundControlService(self, policy)

    def _native_pause_execution_ticket(self, session_id: str, chunk_id: str) -> ChunkTicket:
        prepare = getattr(self._executor, "_native_pause_execution_ticket", None)
        if not callable(prepare):
            raise ControlValidationError("native inference pause is unavailable on this executor")
        return prepare(session_id, chunk_id)

    @property
    def _native_pause_completing(self) -> bool:
        requested = getattr(self._executor, "_completion_requested", None)
        return requested is not None and requested.is_set()

    def _native_pause_execution_finish(self, session_id: str, chunk_id: str) -> None:
        self._executor._native_pause_execution_finish(session_id, chunk_id)

    @property
    def _native_pause_has_work(self) -> bool:
        inspect = getattr(self._executor, "_native_pause_has_work", None)
        return True if not callable(inspect) else inspect()

    def _native_pause_pending_chunks(self) -> tuple[tuple[str, str], ...]:
        inspect = getattr(self._executor, "_native_pause_pending_chunks", None)
        return () if not callable(inspect) else inspect()

    async def _native_pause_cancel(self, session_id: str, chunk_id: str, timeout: float) -> None:
        cancel = getattr(self._executor, "_native_pause_cancel", None)
        if not callable(cancel):
            raise ControlValidationError("native inference pause cancellation is unavailable")
        request = cancel(session_id, chunk_id)
        if request is not None:
            operation = await request.async_result(timeout)
            await operation.async_result(timeout)

    def describe_target(self, resource: ActuatorResource) -> ControlTargetCapability:
        """Resolve read-only target metadata for trusted composition code."""

        if not isinstance(resource, ActuatorResource):
            raise TypeError("control target lookup requires ActuatorResource")
        executor = self._executor
        if not isinstance(executor, ControlTargetProvider):
            raise ControlValidationError("control target discovery is unavailable")
        return executor.describe_control_target(resource)

    def target_resources(self) -> tuple[ActuatorResource, ...]:
        """Enumerate the immutable Plan target set for trusted composition code."""

        executor = self._executor
        if not isinstance(executor, ControlTargetCatalogProvider):
            raise ControlValidationError("control target enumeration is unavailable")
        resources = executor.resources
        if (
            type(resources) is not tuple
            or any(not isinstance(resource, ActuatorResource) for resource in resources)
            or len(set(resources)) != len(resources)
        ):
            raise ControlValidationError("control target enumeration returned an invalid catalog")
        canonical = tuple(sorted(resources))
        if resources != canonical:
            raise ControlValidationError("control target enumeration must use canonical order")
        return resources

    def close(self, timeout: float | None = None) -> None:
        self._executor.request_close().result(timeout)

    async def close_async(self, timeout: float | None = None) -> None:
        await self._executor.request_close().async_result(timeout)

    def _request_open(self, policy: SessionPolicy) -> ControlSessionOpening:
        return ControlSessionOpening(self._executor, self._executor.request_open_session(policy))


class BoundControlService:
    """Capability-limited plugin/client service with no policy override surface."""

    __slots__ = ("__policy", "__root")

    def __init__(self, root: ControlService, policy: SessionPolicy):
        self.__root = root
        self.__policy = policy

    @property
    def service_id(self) -> str:
        return "fastsim.control@1"

    def request_open_session(self) -> ControlSessionOpening:
        return self.__root._request_open(self.__policy)

    def open_session(self) -> ControlSession:
        return self.request_open_session().result()

    async def open_session_async(self) -> ControlSession:
        opening = self.request_open_session()
        try:
            return await opening.async_result()
        except asyncio.CancelledError:
            opening._abandon()
            raise


class _SessionOpeningOwnership:
    """Race-safe ownership handoff from caller to ControlChunkExecutor reclamation."""

    __slots__ = ("_abandoned", "_claimed", "_handle", "_lock", "_reclaim_requested", "_reclaimer")

    def __init__(self, reclaimer: Callable[[ExecutorSessionHandle], None]) -> None:
        self._reclaimer = reclaimer
        self._lock = threading.Lock()
        self._handle: ExecutorSessionHandle | None = None
        self._abandoned = False
        self._claimed = False
        self._reclaim_requested = False

    def publish(self, handle: ExecutorSessionHandle) -> None:
        reclaim: ExecutorSessionHandle | None = None
        with self._lock:
            if self._handle is not None and self._handle is not handle:
                raise ControlSessionError("session opening produced multiple handles")
            self._handle = handle
            if self._abandoned and not self._claimed and not self._reclaim_requested:
                self._reclaim_requested = True
                reclaim = handle
        if reclaim is not None:
            self._reclaimer(reclaim)

    def claim(self, handle: ExecutorSessionHandle) -> None:
        with self._lock:
            if self._handle is not None and self._handle is not handle:
                raise ControlSessionError("session opening handle changed before delivery")
            if self._abandoned:
                raise ControlSessionError("cancelled session opening cannot be reclaimed by its caller")
            self._handle = handle
            self._claimed = True

    def abandon(self) -> None:
        reclaim: ExecutorSessionHandle | None = None
        with self._lock:
            if self._claimed:
                return
            self._abandoned = True
            if self._handle is not None and not self._reclaim_requested:
                self._reclaim_requested = True
                reclaim = self._handle
        if reclaim is not None:
            self._reclaimer(reclaim)


class ControlSessionOpening:
    """Retained two-stage open request; timeout never orphans its future handle."""

    def __init__(
        self,
        executor: ControlChunkExecutorPort,
        request: ControlRequest[ControlOperationTicket[ExecutorSessionHandle]],
    ) -> None:
        self._executor = executor
        self._request = request
        self._lock = threading.Lock()
        self._session: ControlSession | None = None
        self._ownership = _SessionOpeningOwnership(executor.reclaim_abandoned_session)
        request._add_done_callback(self._request_finished)

    def _request_finished(
        self,
        request: ControlRequest[ControlOperationTicket[ExecutorSessionHandle]],
    ) -> None:
        try:
            admission = request.result(0.0)
        except BaseException:
            return
        admission._add_done_callback(self._admission_finished)

    def _admission_finished(self, admission: ControlOperationTicket[ExecutorSessionHandle]) -> None:
        try:
            handle = admission.result(0.0)
        except BaseException:
            return
        self._ownership.publish(handle)

    def _abandon(self) -> None:
        self._ownership.abandon()

    def _materialize(self, handle: ExecutorSessionHandle) -> ControlSession:
        with self._lock:
            if self._session is None:
                self._ownership.claim(handle)
                self._session = ControlSession(self._executor, handle)
            return self._session

    def result(self, timeout: float | None = None) -> ControlSession:
        with self._lock:
            if self._session is not None:
                return self._session
        deadline = _deadline(timeout)
        admission = self._request.result(_remaining(deadline))
        handle = admission.result(_remaining(deadline))
        return self._materialize(handle)

    async def async_result(self, timeout: float | None = None) -> ControlSession:
        with self._lock:
            if self._session is not None:
                return self._session
        deadline = _deadline(timeout)
        admission = await self._request.async_result(_remaining(deadline))
        handle = await asyncio.to_thread(admission.result, _remaining(deadline))
        return self._materialize(handle)


class ControlSessionState(StrEnum):
    OPEN = "open"
    CLOSING = "closing"
    CLOSED = "closed"


class ControlSession:
    """Source-neutral observe/push/result/cancel/heartbeat session."""

    __slots__ = (
        "__close_admission",
        "__close_request",
        "__executor",
        "__handle",
        "__lock",
        "__state",
    )

    def __init__(self, executor: ControlChunkExecutorPort, handle: ExecutorSessionHandle):
        self.__executor = executor
        self.__handle = handle
        self.__state = ControlSessionState.OPEN
        self.__close_request: ControlRequest[ControlOperationTicket[None]] | None = None
        self.__close_admission: ControlOperationTicket[None] | None = None
        self.__lock = threading.Lock()

    @property
    def session_id(self) -> str:
        return self.__handle.session_id

    @property
    def run_id(self) -> str:
        return self.__handle.run_id

    @property
    def generation(self) -> int:
        return self.observe().generation

    @property
    def source_id(self) -> str:
        return self.__handle.source_id

    @property
    def closed(self) -> bool:
        with self.__lock:
            return self.__state is ControlSessionState.CLOSED

    @property
    def state(self) -> ControlSessionState:
        with self.__lock:
            return self.__state

    def submit(
        self,
        chunk: ControlChunk,
        *,
        planning_submission: object | None = None,
    ) -> ControlSubmission:
        self._validate_chunk(chunk)
        execution = ChunkTicket(
            chunk_id=chunk.chunk_id,
            session_id=chunk.session_id,
            generation=chunk.generation,
            planned_frames=chunk.planned_frame_count,
            completion_sink=self.__executor.completion_sink,
        )
        admission = (
            self.__executor.request_submit(self.__handle, chunk, execution)
            if planning_submission is None
            else self.__executor.request_submit(
                self.__handle,
                chunk,
                execution,
                planning_submission,
            )
        )
        return ControlSubmission(admission=admission, execution=execution)

    async def submit_async(
        self,
        chunk: ControlChunk,
        *,
        planning_submission: object | None = None,
    ) -> ControlSubmission:
        self._validate_chunk(chunk)
        execution = ChunkTicket(
            chunk_id=chunk.chunk_id,
            session_id=chunk.session_id,
            generation=chunk.generation,
            planned_frames=chunk.planned_frame_count,
            completion_sink=self.__executor.completion_sink,
        )
        admission = (
            self.__executor.request_submit(self.__handle, chunk, execution)
            if planning_submission is None
            else self.__executor.request_submit(
                self.__handle,
                chunk,
                execution,
                planning_submission,
            )
        )
        return ControlSubmission(admission=admission, execution=execution)

    def cancel(self, chunk_id: str, timeout: float | None = None) -> ControlOperationTicket[bool]:
        self._require_open()
        return self.__executor.request_cancel(self.__handle, chunk_id).result(timeout)

    async def cancel_async(self, chunk_id: str, timeout: float | None = None) -> ControlOperationTicket[bool]:
        self._require_open()
        return await self.__executor.request_cancel(self.__handle, chunk_id).async_result(timeout)

    def heartbeat(self, timeout: float | None = None) -> ControlOperationTicket[None]:
        self._require_open()
        return self.__executor.request_heartbeat(self.__handle).result(timeout)

    async def heartbeat_async(self, timeout: float | None = None) -> ControlOperationTicket[None]:
        self._require_open()
        return await self.__executor.request_heartbeat(self.__handle).async_result(timeout)

    def observe(self, timeout: float | None = None) -> ControlContext:
        self._require_open()
        return self.__executor.request_context(self.__handle).result(timeout)

    async def observe_async(self, timeout: float | None = None) -> ControlContext:
        self._require_open()
        return await self.__executor.request_context(self.__handle).async_result(timeout)

    def query(self, chunk_id: str, timeout: float | None = None) -> ChunkTicket:
        self._require_open()
        return self.__executor.request_query(self.__handle, chunk_id).result(timeout)

    async def query_async(self, chunk_id: str, timeout: float | None = None) -> ChunkTicket:
        self._require_open()
        return await self.__executor.request_query(self.__handle, chunk_id).async_result(timeout)

    def close(self, timeout: float | None = None) -> None:
        deadline = _deadline(timeout)
        with self.__lock:
            if self.__state is ControlSessionState.CLOSED:
                return
            if self.__close_request is None:
                self.__close_request = self.__executor.request_close_session(self.__handle)
                self.__state = ControlSessionState.CLOSING
            request = self.__close_request
            admission = self.__close_admission
        try:
            if admission is None:
                admission = request.result(_remaining(deadline))
                with self.__lock:
                    self.__close_admission = admission
            admission.result(_remaining(deadline))
        except ControlTicketTimeoutError:
            raise
        except BaseException:
            self._reset_failed_close()
            raise
        with self.__lock:
            self.__state = ControlSessionState.CLOSED

    async def close_async(self, timeout: float | None = None) -> None:
        deadline = _deadline(timeout)
        with self.__lock:
            if self.__state is ControlSessionState.CLOSED:
                return
            if self.__close_request is None:
                self.__close_request = self.__executor.request_close_session(self.__handle)
                self.__state = ControlSessionState.CLOSING
            request = self.__close_request
            admission = self.__close_admission
        try:
            if admission is None:
                admission = await request.async_result(_remaining(deadline))
                with self.__lock:
                    self.__close_admission = admission
            await asyncio.to_thread(admission.result, _remaining(deadline))
        except asyncio.CancelledError:
            # Cancellation belongs to the caller Task. The retained close
            # request continues and a later close call resumes the same work.
            raise
        except ControlTicketTimeoutError:
            raise
        except BaseException:
            self._reset_failed_close()
            raise
        with self.__lock:
            self.__state = ControlSessionState.CLOSED

    def _validate_chunk(self, chunk: ControlChunk) -> None:
        self._require_open()
        if not isinstance(chunk, ControlChunk):
            raise TypeError("session submit requires ControlChunk")
        expected = (self.run_id, self.session_id)
        actual = (chunk.run_id, chunk.session_id)
        if actual != expected:
            raise ControlSessionError(f"chunk run/session {actual!r} does not match session {expected!r}")

    def _require_open(self) -> None:
        if self.state is not ControlSessionState.OPEN:
            raise ControlSessionError(f"control session {self.session_id!r} is {self.state.value}")

    def _reset_failed_close(self) -> None:
        with self.__lock:
            self.__state = ControlSessionState.OPEN
            self.__close_request = None
            self.__close_admission = None

    def __enter__(self) -> ControlSession:
        self._require_open()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    async def __aenter__(self) -> ControlSession:
        self._require_open()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close_async()


def _deadline(timeout: float | None) -> float | None:
    normalized = _normalize_timeout(timeout)
    if normalized is None:
        return None
    return time.monotonic() + normalized


def _remaining(deadline: float | None) -> float | None:
    return None if deadline is None else max(0.0, deadline - time.monotonic())


__all__ = (
    "BoundControlService",
    "ChunkAdmission",
    "ControlChunkExecutorPort",
    "ControlCompletionBoundaryPort",
    "ControlPolicyFactory",
    "ControlService",
    "ControlSession",
    "ControlSessionOpening",
    "ControlSessionState",
    "ControlSubmission",
    "ExecutorSessionHandle",
)
