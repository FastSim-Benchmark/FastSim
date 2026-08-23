"""Versioned command-space registry and built-in validation rules."""

from __future__ import annotations

import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType

from .contracts import CommandSpaceId, ControlTrack, InterpolationMode
from .errors import ControlValidationError, UnknownCommandSpaceError


def _sequence(value: object, label: str) -> tuple[object, ...]:
    if isinstance(value, (str, bytes, bytearray)):
        raise ControlValidationError(f"{label} must be a sequence, not text or bytes")
    try:
        return tuple(value)  # type: ignore[arg-type]
    except TypeError as error:
        raise ControlValidationError(f"{label} must be a sequence") from error


class FrameRequirement(StrEnum):
    REQUIRED = "required"
    OPTIONAL = "optional"
    FORBIDDEN = "forbidden"


class UnitRule(StrEnum):
    """How unit choices across the axes of one control frame are coupled."""

    EXACT = "exact"
    UNIFORM = "uniform"
    PER_AXIS = "per_axis"


@dataclass(frozen=True, slots=True)
class CommandSpaceDefinition:
    space_id: CommandSpaceId
    frame: FrameRequirement
    exact_axes: tuple[str, ...] | None = None
    exact_units: tuple[str, ...] | None = None
    allowed_uniform_units: frozenset[str] = frozenset()
    allowed_axis_units: frozenset[str] = frozenset()
    required_semantics: Mapping[str, frozenset[str]] = field(default_factory=lambda: MappingProxyType({}))
    supports_linear: bool = True

    def __post_init__(self) -> None:
        if isinstance(self.space_id, str):
            object.__setattr__(self, "space_id", CommandSpaceId(self.space_id))
        if not isinstance(self.space_id, CommandSpaceId):
            raise ControlValidationError("command-space definition requires CommandSpaceId")
        try:
            frame = self.frame if isinstance(self.frame, FrameRequirement) else FrameRequirement(self.frame)
        except (TypeError, ValueError) as error:
            raise ControlValidationError("command-space frame requirement is invalid") from error
        object.__setattr__(self, "frame", frame)
        axes = None if self.exact_axes is None else _sequence(self.exact_axes, "exact command-space axes")
        units = None if self.exact_units is None else _sequence(self.exact_units, "exact command-space units")
        if axes is not None and (not axes or any(not isinstance(axis, str) or not axis for axis in axes)):
            raise ControlValidationError("exact command-space axes cannot be empty")
        if axes is not None and len(set(axes)) != len(axes):
            raise ControlValidationError("exact command-space axes must be unique")
        if units is not None and any(not isinstance(unit, str) or not unit for unit in units):
            raise ControlValidationError("exact command-space units must be non-empty strings")
        if self.exact_units is not None and self.exact_axes is None:
            raise ControlValidationError("exact command-space units require exact axes")
        if axes is not None and units is None:
            raise ControlValidationError("exact command-space axes require exact units")
        if units is not None and len(units) != len(axes or ()):
            raise ControlValidationError("exact command-space axes and units must have equal lengths")
        uniform_units = frozenset(_sequence(self.allowed_uniform_units, "allowed uniform units"))
        axis_units = frozenset(_sequence(self.allowed_axis_units, "allowed axis units"))
        if any(not isinstance(unit, str) or not unit for unit in uniform_units | axis_units):
            raise ControlValidationError("allowed command-space units must be non-empty strings")
        rules = sum(bool(value) for value in (units, uniform_units, axis_units))
        if rules > 1:
            raise ControlValidationError("command space must use exactly one unit-validation rule")
        if not isinstance(self.required_semantics, Mapping):
            raise ControlValidationError("required command-space semantics must be a mapping")
        normalized_semantics: dict[str, frozenset[str]] = {}
        for key, values in self.required_semantics.items():
            choices = frozenset(_sequence(values, "required semantic choices"))
            if (
                not isinstance(key, str)
                or not key
                or not choices
                or any(not isinstance(value, str) or not value for value in choices)
            ):
                raise ControlValidationError("required command-space semantics must declare non-empty choices")
            normalized_semantics[key] = choices
        if not isinstance(self.supports_linear, bool):
            raise ControlValidationError("command-space supports_linear must be boolean")
        object.__setattr__(self, "exact_axes", axes)
        object.__setattr__(self, "exact_units", units)
        object.__setattr__(self, "allowed_uniform_units", uniform_units)
        object.__setattr__(self, "allowed_axis_units", axis_units)
        object.__setattr__(self, "required_semantics", MappingProxyType(normalized_semantics))

    @property
    def unit_rule(self) -> UnitRule:
        """Return the unit rule used by both discovery and admission."""

        if self.exact_units is not None:
            return UnitRule.EXACT
        if self.allowed_uniform_units:
            return UnitRule.UNIFORM
        return UnitRule.PER_AXIS

    def validate(self, track: ControlTrack) -> None:
        if track.command_space != self.space_id:
            raise ControlValidationError(
                f"track {track.track_id!r} uses {track.command_space}, expected {self.space_id}"
            )
        sample = track.frames[0]
        if self.frame is FrameRequirement.REQUIRED and sample.frame is None:
            raise ControlValidationError(f"command space {self.space_id} requires an explicit frame")
        if self.frame is FrameRequirement.FORBIDDEN and sample.frame is not None:
            raise ControlValidationError(f"command space {self.space_id} forbids a coordinate frame")
        if self.exact_axes is not None and sample.axes != self.exact_axes:
            raise ControlValidationError(
                f"command space {self.space_id} requires axes {self.exact_axes}, got {sample.axes}"
            )
        if self.exact_units is not None and sample.units != self.exact_units:
            raise ControlValidationError(
                f"command space {self.space_id} requires units {self.exact_units}, got {sample.units}"
            )
        if self.allowed_uniform_units and (
            len(set(sample.units)) != 1 or sample.units[0] not in self.allowed_uniform_units
        ):
            allowed = ", ".join(sorted(self.allowed_uniform_units))
            raise ControlValidationError(f"command space {self.space_id} requires one uniform unit from [{allowed}]")
        if self.allowed_axis_units and any(unit not in self.allowed_axis_units for unit in sample.units):
            allowed = ", ".join(sorted(self.allowed_axis_units))
            raise ControlValidationError(f"command space {self.space_id} requires every axis unit from [{allowed}]")
        for key, choices in self.required_semantics.items():
            value = track.semantics.get(key)
            if value not in choices:
                allowed = ", ".join(sorted(choices))
                raise ControlValidationError(f"command space {self.space_id} requires semantics.{key} from [{allowed}]")
        if track.interpolation is InterpolationMode.LINEAR and not self.supports_linear:
            raise ControlValidationError(f"command space {self.space_id} does not support linear interpolation")


class CommandSpaceRegistry:
    """Instance-scoped registry with explicit duplicate and sealing behavior."""

    def __init__(self, definitions: Iterable[CommandSpaceDefinition] = ()) -> None:
        self._lock = threading.RLock()
        self._definitions: dict[CommandSpaceId, CommandSpaceDefinition] = {}
        self._sealed = False
        for definition in definitions:
            self.register(definition)

    @classmethod
    def with_builtins(cls) -> CommandSpaceRegistry:
        return cls(builtin_command_spaces())

    def register(self, definition: CommandSpaceDefinition) -> None:
        if not isinstance(definition, CommandSpaceDefinition):
            raise TypeError("definition must be CommandSpaceDefinition")
        with self._lock:
            if self._sealed:
                raise RuntimeError("command-space registry is sealed")
            if definition.space_id in self._definitions:
                raise ControlValidationError(f"duplicate command space: {definition.space_id}")
            self._definitions[definition.space_id] = definition

    def seal(self) -> None:
        with self._lock:
            self._sealed = True

    @property
    def identifiers(self) -> tuple[CommandSpaceId, ...]:
        with self._lock:
            return tuple(sorted(self._definitions))

    def resolve(self, space_id: CommandSpaceId | str) -> CommandSpaceDefinition:
        identity = CommandSpaceId(space_id) if isinstance(space_id, str) else space_id
        with self._lock:
            try:
                return self._definitions[identity]
            except KeyError as error:
                raise UnknownCommandSpaceError(f"unknown command space: {identity}") from error

    def validate(self, track: ControlTrack) -> None:
        self.resolve(track.command_space).validate(track)


def builtin_command_spaces() -> tuple[CommandSpaceDefinition, ...]:
    pose_axes = ("x", "y", "z", "qx", "qy", "qz", "qw")
    pose_units = ("m", "m", "m", "dimensionless", "dimensionless", "dimensionless", "dimensionless")
    twist_axes = ("vx", "vy", "vz", "wx", "wy", "wz")
    twist_units = ("m/s", "m/s", "m/s", "rad/s", "rad/s", "rad/s")
    return (
        CommandSpaceDefinition(
            CommandSpaceId("joint.position@1"),
            FrameRequirement.FORBIDDEN,
            allowed_axis_units=frozenset({"m", "rad"}),
        ),
        CommandSpaceDefinition(
            CommandSpaceId("joint.velocity@1"),
            FrameRequirement.FORBIDDEN,
            allowed_axis_units=frozenset({"m/s", "rad/s"}),
        ),
        CommandSpaceDefinition(
            CommandSpaceId("joint.effort@1"),
            FrameRequirement.FORBIDDEN,
            allowed_axis_units=frozenset({"N", "N*m"}),
        ),
        CommandSpaceDefinition(
            CommandSpaceId("joint.trajectory_point@1"),
            FrameRequirement.FORBIDDEN,
            allowed_axis_units=frozenset({"m", "rad", "m/s", "rad/s", "N", "N*m"}),
        ),
        CommandSpaceDefinition(
            CommandSpaceId("ee.pose@1"),
            FrameRequirement.REQUIRED,
            exact_axes=pose_axes,
            exact_units=pose_units,
            supports_linear=False,
        ),
        CommandSpaceDefinition(
            CommandSpaceId("ee.delta_pose@1"),
            FrameRequirement.REQUIRED,
            exact_axes=pose_axes,
            exact_units=pose_units,
            supports_linear=False,
            required_semantics=MappingProxyType(
                {
                    "composition": frozenset({"measured_pose", "previous_target"}),
                    "rotation_representation": frozenset({"quaternion_xyzw"}),
                    "scale_semantics": frozenset({"physical_si"}),
                }
            ),
        ),
        CommandSpaceDefinition(
            CommandSpaceId("ee.twist@1"),
            FrameRequirement.REQUIRED,
            exact_axes=twist_axes,
            exact_units=twist_units,
        ),
        CommandSpaceDefinition(
            CommandSpaceId("base.pose@1"),
            FrameRequirement.REQUIRED,
            exact_axes=pose_axes,
            exact_units=pose_units,
            supports_linear=False,
        ),
        CommandSpaceDefinition(
            CommandSpaceId("base.velocity@1"),
            FrameRequirement.REQUIRED,
            exact_axes=twist_axes,
            exact_units=twist_units,
        ),
        CommandSpaceDefinition(
            CommandSpaceId("base.path_point@1"),
            FrameRequirement.REQUIRED,
            exact_axes=pose_axes,
            exact_units=pose_units,
            supports_linear=False,
        ),
        CommandSpaceDefinition(
            CommandSpaceId("base.trajectory_point@1"),
            FrameRequirement.REQUIRED,
            exact_axes=pose_axes,
            exact_units=pose_units,
            supports_linear=False,
        ),
        CommandSpaceDefinition(
            CommandSpaceId("gripper.position@1"),
            FrameRequirement.FORBIDDEN,
            allowed_axis_units=frozenset({"dimensionless", "m", "rad"}),
        ),
        CommandSpaceDefinition(
            CommandSpaceId("gripper.effort@1"),
            FrameRequirement.FORBIDDEN,
            allowed_axis_units=frozenset({"N", "N*m"}),
        ),
        CommandSpaceDefinition(
            CommandSpaceId("articulation.position@1"),
            FrameRequirement.FORBIDDEN,
            allowed_axis_units=frozenset({"m", "rad"}),
        ),
        CommandSpaceDefinition(
            CommandSpaceId("articulation.velocity@1"),
            FrameRequirement.FORBIDDEN,
            allowed_axis_units=frozenset({"m/s", "rad/s"}),
        ),
        CommandSpaceDefinition(
            CommandSpaceId("articulation.effort@1"),
            FrameRequirement.FORBIDDEN,
            allowed_axis_units=frozenset({"N", "N*m"}),
        ),
    )


__all__ = (
    "CommandSpaceDefinition",
    "CommandSpaceRegistry",
    "FrameRequirement",
    "UnitRule",
    "builtin_command_spaces",
)
