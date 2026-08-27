"""Portable values for the beginner-friendly plugin control facade."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import TracebackType
from typing import Literal, Protocol, Self, runtime_checkable

from fastsim.api import ControlTargetDescriptor, TransformStamped
from fastsim.api.geometry import ResolvedGeometryResource, ResolvedGeometryResourceBatch
from fastsim.api.planning import PlanningCaptureView, PlanningGeometryResourceRef
from fastsim.control import ChunkAdmission, ChunkResult, ProjectionCapabilityProvider

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]*$")
_ERROR_CODE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_TEXT_BYTES = 4096


def _identifier(value: object, label: str) -> str:
    if type(value) is not str or _ID.fullmatch(value) is None:
        raise TypeError(f"{label} must be an exact stable identifier")
    if len(value.encode("utf-8")) > _TEXT_BYTES:
        raise ValueError(f"{label} exceeds {_TEXT_BYTES} UTF-8 bytes")
    return value


def _finite_tuple(value: object, label: str, *, limit: int = 256) -> tuple[float, ...]:
    if type(value) is not tuple or not 1 <= len(value) <= limit:
        raise TypeError(f"{label} must be a bounded immutable tuple")
    result: list[float] = []
    for item in value:
        if type(item) not in (int, float) or not math.isfinite(float(item)):
            raise TypeError(f"{label} values must be finite numbers")
        result.append(float(item))
    return tuple(result)


class PluginClientError(RuntimeError):
    """A stable, backend-neutral local plugin input or selection error."""

    code: str
    message: str
    choices: tuple[str, ...]

    def __init__(
        self,
        code: str,
        message: str,
        *,
        choices: Sequence[str] = (),
    ) -> None:
        if type(code) is not str or _ERROR_CODE.fullmatch(code) is None:
            raise TypeError("plugin client error code must be stable uppercase ASCII")
        if type(message) is not str or not message or len(message.encode("utf-8")) > _TEXT_BYTES:
            raise TypeError("plugin client error message must be bounded non-empty UTF-8")
        try:
            values = tuple(choices)
        except TypeError:
            raise TypeError("plugin client error choices must be a sequence") from None
        if len(values) > 32 or any(type(item) is not str for item in values):
            raise TypeError("plugin client error choices must contain at most 32 strings")
        canonical = tuple(sorted((_identifier(item, "plugin client error choice") for item in values), key=str.encode))
        if len(set(canonical)) != len(canonical):
            raise ValueError("plugin client error choices must be unique")
        self.code = code
        self.message = message
        self.choices = canonical
        super().__init__(message)
        self.__cause__ = None
        self.__context__ = None


@dataclass(frozen=True, slots=True)
class CaptureTarget:
    actor: str
    group: str
    ee: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "actor", _identifier(self.actor, "capture actor"))
        object.__setattr__(self, "group", _identifier(self.group, "capture group"))
        if self.ee is not None:
            object.__setattr__(self, "ee", _identifier(self.ee, "capture EE"))


@dataclass(frozen=True, slots=True)
class JointPath:
    actor: str
    group: str
    positions: tuple[tuple[float, ...], ...]
    times_s: tuple[float, ...] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "actor", _identifier(self.actor, "joint path actor"))
        object.__setattr__(self, "group", _identifier(self.group, "joint path group"))
        if type(self.positions) is not tuple or not 1 <= len(self.positions) <= 4096:
            raise TypeError("joint path positions must contain 1..4096 immutable waypoints")
        positions = tuple(_finite_tuple(row, "joint path waypoint") for row in self.positions)
        object.__setattr__(self, "positions", positions)
        if self.times_s is not None:
            times = _finite_tuple(self.times_s, "joint path times", limit=4096)
            if len(times) != len(positions):
                raise ValueError("joint path times must align with waypoints")
            object.__setattr__(self, "times_s", times)


@dataclass(frozen=True, slots=True)
class PluginTargetView:
    actor: str
    entity_id: str
    group: str
    controller_id: str
    command_space_id: Literal["joint.position@1"]
    joint_ids: tuple[str, ...]
    positions: tuple[float, ...]
    velocities: tuple[float, ...]
    position_units: tuple[Literal["m", "rad"], ...]
    velocity_units: tuple[Literal["m/s", "rad/s"], ...]
    lower_limits: tuple[float | None, ...]
    upper_limits: tuple[float | None, ...]
    ee_frame_id: str | None
    world_T_ee: TransformStamped | None
    descriptor: ControlTargetDescriptor

    def __post_init__(self) -> None:
        for name in ("actor", "entity_id", "group", "controller_id"):
            object.__setattr__(self, name, _identifier(getattr(self, name), f"plugin target {name}"))
        if self.command_space_id != "joint.position@1":
            raise ValueError("plugin target command space must be joint.position@1")
        if type(self.joint_ids) is not tuple or not 1 <= len(self.joint_ids) <= 256:
            raise TypeError("plugin target joint_ids must be a bounded immutable tuple")
        joint_ids = tuple(_identifier(item, "plugin target joint ID") for item in self.joint_ids)
        if len(set(joint_ids)) != len(joint_ids):
            raise ValueError("plugin target joint_ids must be unique")
        object.__setattr__(self, "joint_ids", joint_ids)
        count = len(joint_ids)
        positions = _finite_tuple(self.positions, "plugin target positions")
        velocities = _finite_tuple(self.velocities, "plugin target velocities")
        if len(positions) != count or len(velocities) != count:
            raise ValueError("plugin target state must align with joint_ids")
        object.__setattr__(self, "positions", positions)
        object.__setattr__(self, "velocities", velocities)
        if type(self.position_units) is not tuple or type(self.velocity_units) is not tuple:
            raise TypeError("plugin target units must be immutable tuples")
        if len(self.position_units) != count or any(unit not in {"m", "rad"} for unit in self.position_units):
            raise ValueError("plugin target position units must align and use m/rad")
        expected_velocity = tuple("m/s" if unit == "m" else "rad/s" for unit in self.position_units)
        if self.velocity_units != expected_velocity:
            raise ValueError("plugin target velocity units must align with position units")
        if type(self.lower_limits) is not tuple or type(self.upper_limits) is not tuple:
            raise TypeError("plugin target limits must be immutable tuples")
        if len(self.lower_limits) != count or len(self.upper_limits) != count:
            raise ValueError("plugin target limits must align with joint_ids")
        for lower, upper in zip(self.lower_limits, self.upper_limits, strict=True):
            if (lower is None) != (upper is None):
                raise ValueError("plugin target lower/upper limits must both be present or absent")
            if lower is not None:
                if type(lower) not in (int, float) or type(upper) not in (int, float):
                    raise TypeError("plugin target limits must be finite numbers")
                assert upper is not None
                if not math.isfinite(float(lower)) or not math.isfinite(float(upper)) or lower > upper:
                    raise ValueError("plugin target limits are invalid")
        if (self.ee_frame_id is None) != (self.world_T_ee is None):
            raise ValueError("plugin target EE frame and transform must both be present or absent")
        if self.ee_frame_id is not None:
            _identifier(self.ee_frame_id, "plugin target EE frame")
            if type(self.world_T_ee) is not TransformStamped or self.world_T_ee.source_frame != self.ee_frame_id:
                raise ValueError("plugin target EE transform does not match ee_frame_id")
        if type(self.descriptor) is not ControlTargetDescriptor:
            raise TypeError("plugin target descriptor must be exact")
        if (
            self.descriptor.binding_role,
            self.descriptor.entity_id,
            self.descriptor.resource_group,
        ) != (self.actor, self.entity_id, self.group):
            raise ValueError("plugin target descriptor identity differs from the view")


@dataclass(frozen=True, slots=True)
class PluginCaptureView:
    schema_version: Literal["fastsim-plugin-capture/1"]
    planning: PlanningCaptureView
    targets: tuple[PluginTargetView, ...]

    def __post_init__(self) -> None:
        if self.schema_version != "fastsim-plugin-capture/1":
            raise ValueError("unsupported plugin capture schema")
        if type(self.planning) is not PlanningCaptureView:
            raise TypeError("plugin capture planning value must be exact")
        if (
            type(self.targets) is not tuple
            or not 1 <= len(self.targets) <= 16
            or any(type(item) is not PluginTargetView for item in self.targets)
        ):
            raise TypeError("plugin capture targets must contain 1..16 exact values")
        keys = tuple((item.actor, item.group) for item in self.targets)
        if len(set(keys)) != len(keys):
            raise ValueError("plugin capture target selectors must be unique")
        order = tuple(
            sorted(
                self.targets,
                key=lambda item: (
                    item.entity_id.encode("utf-8"),
                    item.group.encode("utf-8"),
                    item.controller_id.encode("utf-8"),
                ),
            )
        )
        if self.targets != order:
            raise ValueError("plugin capture targets must use canonical physical order")
        if any(item.descriptor not in self.planning.targets for item in self.targets):
            raise ValueError("plugin capture target descriptor is outside the planning view")

    def target(self, actor: str, group: str) -> PluginTargetView:
        actor = _identifier(actor, "target actor")
        group = _identifier(group, "target group")
        result = tuple(item for item in self.targets if (item.actor, item.group) == (actor, group))
        if len(result) != 1:
            raise PluginClientError("TARGET_NOT_IN_SOURCE", "target is not present in this capture") from None
        return result[0]

    @property
    def single(self) -> PluginTargetView:
        if len(self.targets) != 1:
            raise PluginClientError(
                "SOURCE_TARGET_AMBIGUOUS",
                "capture contains more than one control target",
                choices=tuple(f"{item.actor}:{item.group}" for item in self.targets),
            ) from None
        return self.targets[0]

    @property
    def actor(self) -> str:
        return self.single.actor

    @property
    def group(self) -> str:
        return self.single.group

    @property
    def joints(self) -> tuple[float, ...]:
        return self.single.positions

    @property
    def ee(self) -> TransformStamped | None:
        return self.single.world_T_ee

    @property
    def geometry(self):
        return self.planning.geometry_catalog


@runtime_checkable
class PluginCapture(Protocol):
    @property
    def view(self) -> PluginCaptureView: ...

    @property
    def closed(self) -> bool: ...

    @property
    def expires_at_monotonic_ns(self) -> int: ...

    @property
    def projection_capabilities(self) -> ProjectionCapabilityProvider: ...

    async def resolve(
        self,
        ref: PlanningGeometryResourceRef,
        *,
        timeout: float | None = None,
    ) -> ResolvedGeometryResource: ...

    async def close(self) -> None: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...


@runtime_checkable
class PluginGeometryBatchCapture(PluginCapture, Protocol):
    """Optional additive batch-resource extension for beginner captures."""

    async def resolve_many(
        self,
        refs: tuple[PlanningGeometryResourceRef, ...] | None = None,
        *,
        timeout: float | None = None,
    ) -> ResolvedGeometryResourceBatch: ...


class PluginControlStatus(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    CAPTURE_STALE = "CAPTURE_STALE"
    RESET_DURING_PLAN = "RESET_DURING_PLAN"
    SERVICE_REVOKED = "SERVICE_REVOKED"
    CONTROL_REJECTED = "CONTROL_REJECTED"
    CONTROL_FAILED = "CONTROL_FAILED"
    CONTROL_PREEMPTED = "CONTROL_PREEMPTED"
    CONTROL_EXPIRED = "CONTROL_EXPIRED"
    CONTROL_CANCELLED = "CONTROL_CANCELLED"
    CONTROL_TIMEOUT = "CONTROL_TIMEOUT"


@dataclass(frozen=True, slots=True)
class TrackResult:
    actor: str
    group: str
    track_id: str
    planned_frames: int
    applied_frames: int
    applied_batches: int
    final_frame_index: int | None


@dataclass(frozen=True, slots=True)
class RawControlResult:
    schema_version: Literal["fastsim-plugin-control-raw/1"]
    admission: ChunkAdmission | None
    terminal: ChunkResult | None

    def __post_init__(self) -> None:
        if self.schema_version != "fastsim-plugin-control-raw/1":
            raise ValueError("unsupported raw plugin control schema")
        if self.admission is not None and type(self.admission) is not ChunkAdmission:
            raise TypeError("raw control admission must be exact or None")
        if self.terminal is not None and type(self.terminal) is not ChunkResult:
            raise TypeError("raw control terminal must be exact or None")
        if (
            self.admission is not None
            and self.terminal is not None
            and (
                self.admission.chunk_id,
                self.admission.session_id,
            )
            != (self.terminal.chunk_id, self.terminal.session_id)
        ):
            raise ValueError("raw control admission and terminal identities differ")


@dataclass(frozen=True, slots=True)
class ControlResult:
    ok: bool
    status: PluginControlStatus
    message: str
    chunk_id: str | None
    track_results: tuple[TrackResult, ...]
    raw: RawControlResult

    def __post_init__(self) -> None:
        if type(self.ok) is not bool or type(self.status) is not PluginControlStatus:
            raise TypeError("control result ok/status values are invalid")
        if self.ok is not (self.status is PluginControlStatus.SUCCEEDED):
            raise ValueError("control result ok must exactly match SUCCEEDED status")
        if type(self.message) is not str or not self.message or len(self.message.encode("utf-8")) > _TEXT_BYTES:
            raise TypeError("control result message must be bounded non-empty UTF-8")
        if self.chunk_id is not None:
            _identifier(self.chunk_id, "control result chunk ID")
        if (
            type(self.track_results) is not tuple
            or len(self.track_results) > 16
            or any(type(item) is not TrackResult for item in self.track_results)
        ):
            raise TypeError("control result track_results must be a bounded exact tuple")
        if type(self.raw) is not RawControlResult:
            raise TypeError("control result raw value must be exact")


__all__ = (
    "CaptureTarget",
    "ControlResult",
    "JointPath",
    "PluginCapture",
    "PluginCaptureView",
    "PluginClientError",
    "PluginControlStatus",
    "PluginGeometryBatchCapture",
    "PluginTargetView",
    "RawControlResult",
    "TrackResult",
)
