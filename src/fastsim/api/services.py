"""Stable, capability-limited services available to runtime plugins.

The concrete implementations live in :mod:`fastsim.application.services`.
Keeping the public contracts here lets an independently distributed plugin
type-check against FastSim without importing the application composition root.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, Protocol, runtime_checkable

from fastsim.control import (
    ChunkTicket,
    ControlChunk,
    ControlContext,
    ControlOperationTicket,
    ControlSessionState,
    ControlSubmission,
    TerminalPolicy,
)
from fastsim.runtime import (
    ObservationChannelStreamItem,
    ObservationDescriptor,
    ObservationKey,
    ObservationSample,
    ObservationSnapshot,
    ObservationStreamItem,
    SubscriptionOverflowPolicy,
)

CONTROL_SERVICE_ID = "fastsim.control@1"
CONTROL_TARGET_SERVICE_ID = "fastsim.control.targets@1"
OBSERVATION_SERVICE_ID = "fastsim.observations@1"
RUN_INFO_SERVICE_ID = "fastsim.run.info@1"
EVENT_PUBLISH_SERVICE_ID = "fastsim.event.publish@1"

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_EVENT_TOPIC = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:[._:/-][A-Za-z0-9]+)*$")
_EVENT_TOPIC_LENGTH = 256
_EVENT_PAYLOAD_DEPTH = 16
_EVENT_PAYLOAD_NODES = 2048
_EVENT_PAYLOAD_TEXT_BYTES = 65_536
_EVENT_PAYLOAD_INTEGER_BITS = 4096
_FROZEN_MAPPING_TYPE = type(MappingProxyType({}))
_STABLE_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
_VERSIONED_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_.-]*@[1-9][0-9]*$")
_UNIT_IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9*/^_.-]*$")


def _stable_identifier(value: object, label: str) -> str:
    if type(value) is not str or _STABLE_IDENTIFIER.fullmatch(value) is None:
        raise TypeError(f"{label} must be an exact stable identifier")
    return value


def _versioned_identifiers(value: object, label: str) -> tuple[str, ...]:
    if (
        type(value) is not tuple
        or not value
        or any(type(item) is not str or _VERSIONED_IDENTIFIER.fullmatch(item) is None for item in value)
        or len(set(value)) != len(value)
    ):
        raise TypeError(f"{label} must be a non-empty unique tuple of versioned identifiers")
    result = tuple(value)
    if result != tuple(sorted(result)):
        raise ValueError(f"{label} must use canonical order")
    return result


@dataclass(frozen=True, slots=True)
class ControlAxisDescriptor:
    """One ordered command axis and its accepted units."""

    name: str
    units: tuple[str, ...]

    def __post_init__(self) -> None:
        _stable_identifier(self.name, "control target axis")
        if (
            type(self.units) is not tuple
            or not self.units
            or any(type(unit) is not str or _UNIT_IDENTIFIER.fullmatch(unit) is None for unit in self.units)
            or len(set(self.units)) != len(self.units)
        ):
            raise TypeError("control target axis units must be a non-empty unique tuple")
        if self.units != tuple(sorted(self.units)):
            raise ValueError("control target axis units must use canonical order")


@dataclass(frozen=True, slots=True)
class ControlCommandSpaceDescriptor:
    """Portable resource-specific contract for one command space.

    Frame-capable spaces always carry an explicit ``allowed_frames`` tuple.
    A required-frame space needs at least one entry; an optional space may use
    an empty tuple to advertise frameless-only operation.  Frame-forbidden
    spaces may use either ``None`` or an empty tuple.
    ``unit_rule`` states whether the advertised per-axis unit choices are
    fixed, must be selected uniformly across all axes, or may be selected per
    axis.

    This is a track-target contract.  Terminal policies and controller
    convergence are exposed separately by the enclosing target's controller
    execution descriptors.
    """

    command_space_id: str
    controller_ids: tuple[str, ...]
    axes: tuple[ControlAxisDescriptor, ...]
    frame_requirement: str
    allowed_frames: tuple[str, ...] | None
    default_frame: str | None
    required_semantics: Mapping[str, tuple[str, ...]]
    unit_rule: str = "per_axis"
    supports_linear: bool = True

    def __post_init__(self) -> None:
        if type(self.command_space_id) is not str or _VERSIONED_IDENTIFIER.fullmatch(self.command_space_id) is None:
            raise TypeError("control target command_space_id must be a versioned identifier")
        object.__setattr__(
            self,
            "controller_ids",
            _versioned_identifiers(self.controller_ids, "control target controller_ids"),
        )
        if (
            type(self.axes) is not tuple
            or any(type(axis) is not ControlAxisDescriptor for axis in self.axes)
            or len({axis.name for axis in self.axes}) != len(self.axes)
        ):
            raise TypeError("control target axes must be an ordered unique tuple")
        if self.unit_rule not in {"exact", "uniform", "per_axis"}:
            raise ValueError("control target unit_rule is invalid")
        if self.unit_rule == "exact" and any(len(axis.units) != 1 for axis in self.axes):
            raise ValueError("exact-unit control targets require one unit per axis")
        if self.unit_rule == "uniform" and (
            not self.axes or any(axis.units != self.axes[0].units for axis in self.axes[1:])
        ):
            raise ValueError("uniform-unit control targets require one shared unit set")
        if type(self.supports_linear) is not bool:
            raise TypeError("control target supports_linear must be boolean")
        if self.frame_requirement not in {"required", "optional", "forbidden"}:
            raise ValueError("control target frame_requirement is invalid")
        if self.allowed_frames is not None:
            if (
                type(self.allowed_frames) is not tuple
                or any(type(frame) is not str for frame in self.allowed_frames)
                or len(set(self.allowed_frames)) != len(self.allowed_frames)
            ):
                raise TypeError("control target allowed_frames must be a unique tuple or None")
            for frame in self.allowed_frames:
                _stable_identifier(frame, "control target allowed frame")
            if self.allowed_frames != tuple(sorted(self.allowed_frames)):
                raise ValueError("control target allowed_frames must use canonical order")
        if self.default_frame is not None:
            _stable_identifier(self.default_frame, "control target default frame")
            if self.allowed_frames is None or self.default_frame not in self.allowed_frames:
                raise ValueError("control target default_frame must belong to allowed_frames")
        if self.frame_requirement == "forbidden" and (
            self.allowed_frames not in (None, ()) or self.default_frame is not None
        ):
            raise ValueError("frame-forbidden command spaces cannot declare frames")
        if self.frame_requirement != "forbidden" and self.allowed_frames is None:
            raise ValueError("frame-capable command spaces require an explicit allowed-frame tuple")
        if self.frame_requirement == "required" and not self.allowed_frames:
            raise ValueError("frame-required command spaces require at least one allowed frame")
        if not isinstance(self.required_semantics, Mapping):
            raise TypeError("control target required_semantics must be a mapping")
        semantics: dict[str, tuple[str, ...]] = {}
        for key, choices in sorted(self.required_semantics.items()):
            if (
                type(key) is not str
                or not key
                or type(choices) is not tuple
                or not choices
                or any(type(choice) is not str or not choice for choice in choices)
                or len(set(choices)) != len(choices)
            ):
                raise TypeError("control target required_semantics entries are invalid")
            semantics[key] = tuple(sorted(choices))
        object.__setattr__(self, "required_semantics", MappingProxyType(semantics))


@dataclass(frozen=True, slots=True)
class ControlControllerExecutionDescriptor:
    """Portable chunk-execution choices for one target-compatible controller."""

    controller_id: str
    terminal_policies: tuple[str, ...]
    supports_convergence: bool

    def __post_init__(self) -> None:
        if type(self.controller_id) is not str or _VERSIONED_IDENTIFIER.fullmatch(self.controller_id) is None:
            raise TypeError("control execution controller_id must be a versioned identifier")
        allowed_policies = frozenset(policy.value for policy in TerminalPolicy)
        if (
            type(self.terminal_policies) is not tuple
            or not self.terminal_policies
            or any(type(policy) is not str or policy not in allowed_policies for policy in self.terminal_policies)
            or len(set(self.terminal_policies)) != len(self.terminal_policies)
        ):
            raise TypeError("control execution terminal_policies must be a non-empty unique tuple")
        if self.terminal_policies != tuple(sorted(self.terminal_policies)):
            raise ValueError("control execution terminal_policies must use canonical order")
        if type(self.supports_convergence) is not bool:
            raise TypeError("control execution supports_convergence must be boolean")


@dataclass(frozen=True, slots=True)
class ControlEmbeddedBaseJointDescriptor:
    """Capture-safe manifest declaration for an embedded physical SE(2) base."""

    declaration_id: str
    physical_joint_names: tuple[str, str, str]
    units: tuple[str, str, str]
    supported_models: tuple[str, ...]
    controller_id: str

    def __post_init__(self) -> None:
        _stable_identifier(self.declaration_id, "embedded base declaration ID")
        if (
            type(self.physical_joint_names) is not tuple
            or len(self.physical_joint_names) != 3
            or len(set(self.physical_joint_names)) != 3
        ):
            raise TypeError("embedded base descriptor requires three unique physical joint names")
        for name in self.physical_joint_names:
            _stable_identifier(name, "embedded base physical joint name")
        if self.units != ("m", "m", "rad"):
            raise ValueError("embedded base x/y/yaw units must be exactly (m, m, rad)")
        allowed_models = frozenset({"ackermann", "differential_drive", "holonomic"})
        if (
            type(self.supported_models) is not tuple
            or not self.supported_models
            or any(type(model) is not str or model not in allowed_models for model in self.supported_models)
            or len(set(self.supported_models)) != len(self.supported_models)
            or self.supported_models != tuple(sorted(self.supported_models))
        ):
            raise TypeError("embedded base supported models must be canonical known model names")
        if type(self.controller_id) is not str or _VERSIONED_IDENTIFIER.fullmatch(self.controller_id) is None:
            raise TypeError("embedded base controller_id must be a versioned identifier")


@dataclass(frozen=True, slots=True)
class ControlTargetDescriptor:
    """One immutable target visible through a plugin's exact control grant."""

    binding_role: str
    entity_id: str
    resource_group: str
    controller_ids: tuple[str, ...]
    controller_executions: tuple[ControlControllerExecutionDescriptor, ...]
    command_space_ids: tuple[str, ...]
    command_spaces: tuple[ControlCommandSpaceDescriptor, ...]
    max_command_rate_hz: float
    embedded_base_joints: ControlEmbeddedBaseJointDescriptor | None = None

    def __post_init__(self) -> None:
        _stable_identifier(self.binding_role, "control target binding role")
        _stable_identifier(self.entity_id, "control target entity ID")
        _stable_identifier(self.resource_group, "control target resource group")
        object.__setattr__(
            self,
            "controller_ids",
            _versioned_identifiers(self.controller_ids, "control target controller_ids"),
        )
        if (
            type(self.controller_executions) is not tuple
            or not self.controller_executions
            or any(type(item) is not ControlControllerExecutionDescriptor for item in self.controller_executions)
        ):
            raise TypeError("control target controller_executions must be a non-empty immutable tuple")
        if tuple(item.controller_id for item in self.controller_executions) != self.controller_ids:
            raise ValueError("control target controller_ids and controller_executions must be exactly consistent")
        object.__setattr__(
            self,
            "command_space_ids",
            _versioned_identifiers(self.command_space_ids, "control target command_space_ids"),
        )
        if (
            type(self.command_spaces) is not tuple
            or not self.command_spaces
            or any(type(item) is not ControlCommandSpaceDescriptor for item in self.command_spaces)
        ):
            raise TypeError("control target command_spaces must be a non-empty immutable tuple")
        actual_spaces = tuple(item.command_space_id for item in self.command_spaces)
        if actual_spaces != self.command_space_ids:
            raise ValueError("control target command_space_ids do not match command_spaces")
        actual_controllers = tuple(
            sorted({controller for item in self.command_spaces for controller in item.controller_ids})
        )
        if actual_controllers != self.controller_ids:
            raise ValueError("control target controller_ids do not match command_spaces")
        if (
            not isinstance(self.max_command_rate_hz, (int, float))
            or isinstance(self.max_command_rate_hz, bool)
            or not math.isfinite(float(self.max_command_rate_hz))
            or float(self.max_command_rate_hz) <= 0.0
        ):
            raise ValueError("control target max_command_rate_hz must be finite and positive")
        embedded = self.embedded_base_joints
        if embedded is not None:
            if type(embedded) is not ControlEmbeddedBaseJointDescriptor:
                raise TypeError("control target embedded base declaration must be exact")
            spaces = tuple(item for item in self.command_spaces if item.command_space_id == "joint.trajectory_point@1")
            if len(spaces) != 1:
                raise ValueError("embedded base descriptor requires a trajectory command space")
            space = spaces[0]
            if (
                embedded.controller_id not in space.controller_ids
                or tuple(axis.name for axis in space.axes) != embedded.physical_joint_names
                or tuple(axis.units for axis in space.axes) != tuple((unit,) for unit in embedded.units)
            ):
                raise ValueError("embedded base descriptor differs from its physical target contract")
        object.__setattr__(self, "max_command_rate_hz", float(self.max_command_rate_hz))


@dataclass(frozen=True, slots=True)
class RunInfoSnapshot:
    """Immutable run identity and frozen Plan clock metadata.

    Clock fields are available from Core 0.1.0a44. ``None`` means unavailable,
    never a default frequency or scheduling policy.
    """

    run_id: str
    plan_digest: str
    name: str
    backend: str
    physics_hz: float | None = None
    rate_policy: Literal["exact", "accumulate"] | None = None

    def __post_init__(self) -> None:
        for field_name in ("run_id", "name", "backend"):
            value = getattr(self, field_name)
            if type(value) is not str or not value:
                raise TypeError(f"run info {field_name} must be an exact non-empty string")
        if type(self.plan_digest) is not str or _SHA256.fullmatch(self.plan_digest) is None:
            raise TypeError("run info plan_digest must be a lowercase SHA-256 string")
        if self.physics_hz is not None:
            if type(self.physics_hz) not in (int, float):
                raise TypeError("run info physics_hz must be a positive finite number or None")
            try:
                physics_hz = float(self.physics_hz)
            except OverflowError:
                raise ValueError("run info physics_hz must be positive and finite") from None
            if not math.isfinite(physics_hz) or physics_hz <= 0:
                raise ValueError("run info physics_hz must be positive and finite")
            object.__setattr__(self, "physics_hz", physics_hz)
        if self.rate_policy is not None and (
            type(self.rate_policy) is not str or self.rate_policy not in ("exact", "accumulate")
        ):
            raise ValueError("run info rate_policy must be exact, accumulate or None")


@dataclass(frozen=True, slots=True)
class PublishedPluginEvent:
    """One immutable, core-namespaced event emitted by a plugin."""

    run_id: str
    plan_digest: str
    instance: str
    topic: str
    sequence: int
    published_monotonic_ns: int
    payload: Mapping[str, object]

    def __post_init__(self) -> None:
        for field_name in ("run_id", "instance", "topic"):
            value = getattr(self, field_name)
            if type(value) is not str or not value:
                raise TypeError(f"published event {field_name} must be an exact non-empty string")
        if type(self.plan_digest) is not str or _SHA256.fullmatch(self.plan_digest) is None:
            raise TypeError("published event plan_digest must be a lowercase SHA-256 string")
        if len(self.topic) > _EVENT_TOPIC_LENGTH or _EVENT_TOPIC.fullmatch(self.topic) is None:
            raise ValueError("published event topic must be a stable bounded local ASCII identifier")
        if type(self.sequence) is not int or self.sequence <= 0:
            raise TypeError("published event sequence must be a positive exact integer")
        if type(self.published_monotonic_ns) is not int or self.published_monotonic_ns <= 0:
            raise TypeError("published event timestamp must be a positive exact integer")
        if type(self.payload) is not _FROZEN_MAPPING_TYPE:
            raise TypeError("published event payload must be a deeply frozen portable mapping")
        payload = _copy_frozen_payload(self.payload, depth=0, budget=[0, 0])
        assert type(payload) is _FROZEN_MAPPING_TYPE
        object.__setattr__(self, "payload", payload)

    @property
    def qualified_topic(self) -> str:
        """Return the unspoofable instance namespace followed by the local topic."""

        return f"plugin/{self.instance}/{self.topic}"


def _copy_frozen_payload(value: object, *, depth: int, budget: list[int]) -> object:
    if depth > _EVENT_PAYLOAD_DEPTH:
        raise ValueError(f"published event payload exceeds maximum depth {_EVENT_PAYLOAD_DEPTH}")
    budget[0] += 1
    if budget[0] > _EVENT_PAYLOAD_NODES:
        raise ValueError(f"published event payload exceeds maximum node count {_EVENT_PAYLOAD_NODES}")
    value_type = type(value)
    if value is None or value_type is bool:
        return value
    if value_type is int:
        if abs(value).bit_length() > _EVENT_PAYLOAD_INTEGER_BITS:
            raise ValueError("published event payload integer is too large")
        return value
    if value_type is float:
        if not math.isfinite(value):
            raise ValueError("published event payload floats must be finite")
        return value
    if value_type is str:
        _validate_payload_text(value, budget)
        return value
    if value_type is tuple:
        return tuple(_copy_frozen_payload(item, depth=depth + 1, budget=budget) for item in value)
    if value_type is _FROZEN_MAPPING_TYPE:
        copied: dict[str, object] = {}
        for key, item in value.items():
            if type(key) is not str:
                raise TypeError("published event payload mappings require exact string keys")
            _validate_payload_text(key, budget)
            copied[key] = _copy_frozen_payload(item, depth=depth + 1, budget=budget)
        return MappingProxyType(copied)
    raise TypeError("published event payload must be a deeply frozen portable mapping")


def _validate_payload_text(value: str, budget: list[int]) -> None:
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise ValueError("published event payload text must be valid UTF-8") from error
    budget[1] += size
    if budget[1] > _EVENT_PAYLOAD_TEXT_BYTES:
        raise ValueError(f"published event payload exceeds {_EVENT_PAYLOAD_TEXT_BYTES} UTF-8 bytes")


@runtime_checkable
class ScopedControlSession(Protocol):
    """Asynchronous control session with a policy fixed by the composition root."""

    @property
    def session_id(self) -> str: ...

    @property
    def run_id(self) -> str: ...

    @property
    def source_id(self) -> str: ...

    @property
    def closed(self) -> bool: ...

    @property
    def state(self) -> ControlSessionState: ...

    async def submit(
        self,
        chunk: ControlChunk,
        *,
        planning_submission: object | None = None,
    ) -> ControlSubmission: ...

    async def cancel(self, chunk_id: str, timeout: float | None = None) -> ControlOperationTicket[bool]: ...

    async def heartbeat(self, timeout: float | None = None) -> ControlOperationTicket[None]: ...

    async def observe(self, timeout: float | None = None) -> ControlContext: ...

    async def query(self, chunk_id: str, timeout: float | None = None) -> ChunkTicket: ...

    async def close(self, timeout: float | None = None) -> None: ...


@runtime_checkable
class ScopedControlService(Protocol):
    """Factory for plugin-scoped control sessions."""

    @property
    def service_id(self) -> str: ...

    async def open_session(self, timeout: float | None = None) -> ScopedControlSession: ...


@runtime_checkable
class ScopedControlTargetService(Protocol):
    """Read-only exact-resource view of discoverable control targets."""

    @property
    def service_id(self) -> str: ...

    @property
    def descriptors(self) -> tuple[ControlTargetDescriptor, ...]: ...

    def get(self, binding_role: str, resource_group: str) -> ControlTargetDescriptor: ...


@runtime_checkable
class ScopedObservationSubscription(Protocol):
    """Bounded observation stream that cannot reveal ungranted channels.

    Application-loop plugins must use :meth:`get_async`; synchronous ``get``
    is retained only for a plugin-owned worker thread.
    """

    @property
    def closed(self) -> bool: ...

    @property
    def dropped(self) -> int: ...

    def get(self, timeout: float | None = None) -> ObservationStreamItem: ...

    async def get_async(self, timeout: float | None = None) -> ObservationStreamItem: ...

    def close(self) -> None: ...


@runtime_checkable
class ScopedObservationChannelSubscription(Protocol):
    """Bounded independently stamped observation-channel stream."""

    @property
    def closed(self) -> bool: ...

    @property
    def dropped(self) -> int: ...

    def get(self, timeout: float | None = None) -> ObservationChannelStreamItem: ...

    async def get_async(self, timeout: float | None = None) -> ObservationChannelStreamItem: ...

    def close(self) -> None: ...


@runtime_checkable
class ScopedObservationService(Protocol):
    """Read-only exact-channel view of the runtime observation service."""

    @property
    def service_id(self) -> str: ...

    @property
    def channels(self) -> tuple[str, ...]: ...

    @property
    def descriptors(self) -> tuple[ObservationDescriptor, ...]: ...

    def latest_snapshot(self, *, generation: int | None = None) -> ObservationSnapshot: ...

    def snapshot(self, tick: int, *, generation: int | None = None) -> ObservationSnapshot: ...

    def latest(
        self,
        key: ObservationKey | str,
        *,
        generation: int | None = None,
        current_tick: int | None = None,
        max_age_ticks: int | None = None,
        allow_stale: bool = False,
    ) -> ObservationSample: ...

    def subscribe(
        self,
        capacity: int = 16,
        overflow: SubscriptionOverflowPolicy = SubscriptionOverflowPolicy.DROP_OLDEST,
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
    ) -> ScopedObservationSubscription: ...

    def subscribe_channels(
        self,
        capacity: int = 16,
        overflow: SubscriptionOverflowPolicy = SubscriptionOverflowPolicy.DROP_OLDEST,
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
    ) -> ScopedObservationChannelSubscription: ...


@runtime_checkable
class RunInfoService(Protocol):
    """Read-only immutable metadata for the current run."""

    @property
    def service_id(self) -> str: ...

    @property
    def snapshot(self) -> RunInfoSnapshot: ...

    def get(self) -> RunInfoSnapshot: ...


@runtime_checkable
class EventPublishService(Protocol):
    """Namespaced, bounded and portable plugin event publisher."""

    @property
    def service_id(self) -> str: ...

    def publish(
        self,
        topic: str,
        payload: Mapping[str, object] | None = None,
    ) -> PublishedPluginEvent: ...


__all__ = (
    "CONTROL_SERVICE_ID",
    "CONTROL_TARGET_SERVICE_ID",
    "EVENT_PUBLISH_SERVICE_ID",
    "OBSERVATION_SERVICE_ID",
    "RUN_INFO_SERVICE_ID",
    "ControlAxisDescriptor",
    "ControlCommandSpaceDescriptor",
    "ControlControllerExecutionDescriptor",
    "ControlEmbeddedBaseJointDescriptor",
    "ControlTargetDescriptor",
    "EventPublishService",
    "PublishedPluginEvent",
    "RunInfoService",
    "RunInfoSnapshot",
    "ScopedControlService",
    "ScopedControlSession",
    "ScopedControlTargetService",
    "ScopedObservationChannelSubscription",
    "ScopedObservationService",
    "ScopedObservationSubscription",
)
