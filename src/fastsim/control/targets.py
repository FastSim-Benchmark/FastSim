"""Backend-neutral discovery values for one controllable resource.

This module lowers the same capability and registry objects used by control
admission into immutable, read-only descriptions.  It never inspects a native
simulator object and never guesses constraints from an entity or robot name.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from .contracts import (
    ActuatorResource,
    CommandSpaceId,
    ControllerId,
    ControlTrack,
    EmbeddedBaseJointCapability,
    ResourceCapability,
    TerminalPolicy,
)
from .controllers import ControllerRegistry
from .errors import ControlValidationError, UnsupportedControlError
from .spaces import CommandSpaceDefinition, FrameRequirement, UnitRule

_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
_UNIT = re.compile(r"^[A-Za-z][A-Za-z0-9*/^_.-]*$")


def _identifier(value: object, label: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise ControlValidationError(f"{label} must be a stable non-empty identifier")
    return value


@dataclass(frozen=True, slots=True)
class ControlAxisCapability:
    """One ordered command axis and every unit accepted for that axis."""

    name: str
    units: tuple[str, ...]

    def __post_init__(self) -> None:
        _identifier(self.name, "control target axis")
        if (
            not isinstance(self.units, tuple)
            or not self.units
            or any(not isinstance(unit, str) or _UNIT.fullmatch(unit) is None for unit in self.units)
            or len(set(self.units)) != len(self.units)
        ):
            raise ControlValidationError("control target axis units must be a non-empty unique tuple")
        object.__setattr__(self, "units", tuple(sorted(self.units)))


@dataclass(frozen=True, slots=True)
class ControlCommandSpaceCapability:
    """Resource-specific track constraints for one registered command space.

    Chunk-level terminal policy and convergence completion remain controller
    execution concerns and are exposed separately by the enclosing target.
    """

    command_space_id: CommandSpaceId
    controller_ids: tuple[ControllerId, ...]
    axes: tuple[ControlAxisCapability, ...]
    unit_rule: UnitRule
    supports_linear: bool
    frame_requirement: FrameRequirement
    allowed_frames: tuple[str, ...] | None
    default_frame: str | None
    required_semantics: Mapping[str, tuple[str, ...]]

    def __post_init__(self) -> None:
        if not isinstance(self.command_space_id, CommandSpaceId):
            raise ControlValidationError("control target command space requires CommandSpaceId")
        if (
            not isinstance(self.controller_ids, tuple)
            or not self.controller_ids
            or any(not isinstance(item, ControllerId) for item in self.controller_ids)
            or len(set(self.controller_ids)) != len(self.controller_ids)
        ):
            raise ControlValidationError("control target command space requires unique controllers")
        if tuple(sorted(self.controller_ids)) != self.controller_ids:
            raise ControlValidationError("control target command space controllers must be canonical")
        if (
            not isinstance(self.axes, tuple)
            or any(not isinstance(axis, ControlAxisCapability) for axis in self.axes)
            or len({axis.name for axis in self.axes}) != len(self.axes)
        ):
            raise ControlValidationError("control target command axes must be an ordered unique tuple")
        if not isinstance(self.unit_rule, UnitRule):
            raise ControlValidationError("control target unit rule is invalid")
        if self.unit_rule is UnitRule.EXACT and any(len(axis.units) != 1 for axis in self.axes):
            raise ControlValidationError("exact-unit control targets require one unit per axis")
        if self.unit_rule is UnitRule.UNIFORM and (
            not self.axes or any(axis.units != self.axes[0].units for axis in self.axes[1:])
        ):
            raise ControlValidationError("uniform-unit control targets require one shared unit set")
        if not isinstance(self.supports_linear, bool):
            raise ControlValidationError("control target supports_linear must be boolean")
        if not isinstance(self.frame_requirement, FrameRequirement):
            raise ControlValidationError("control target frame requirement is invalid")
        if self.allowed_frames is not None:
            if (
                not isinstance(self.allowed_frames, tuple)
                or any(not isinstance(frame, str) for frame in self.allowed_frames)
                or len(set(self.allowed_frames)) != len(self.allowed_frames)
            ):
                raise ControlValidationError("control target allowed frames must be a unique tuple or None")
            for frame in self.allowed_frames:
                _identifier(frame, "control target allowed frame")
            if tuple(sorted(self.allowed_frames)) != self.allowed_frames:
                raise ControlValidationError("control target allowed frames must be canonical")
        if self.default_frame is not None:
            _identifier(self.default_frame, "control target default frame")
            if self.allowed_frames is None or self.default_frame not in self.allowed_frames:
                raise ControlValidationError("control target default frame must belong to allowed frames")
        if self.frame_requirement is FrameRequirement.FORBIDDEN and (
            self.allowed_frames not in (None, ()) or self.default_frame is not None
        ):
            raise ControlValidationError("frame-forbidden command spaces cannot declare frames")
        if self.frame_requirement is not FrameRequirement.FORBIDDEN and self.allowed_frames is None:
            raise ControlValidationError("frame-capable command spaces require an explicit allowed-frame set")
        if self.frame_requirement is FrameRequirement.REQUIRED and not self.allowed_frames:
            raise ControlValidationError("frame-required command spaces require at least one allowed frame")
        if not isinstance(self.required_semantics, Mapping):
            raise ControlValidationError("control target required semantics must be a mapping")
        semantics: dict[str, tuple[str, ...]] = {}
        for key, choices in sorted(self.required_semantics.items()):
            if (
                not isinstance(key, str)
                or not key
                or not isinstance(choices, tuple)
                or not choices
                or any(not isinstance(choice, str) or not choice for choice in choices)
                or len(set(choices)) != len(choices)
            ):
                raise ControlValidationError("control target required semantics are invalid")
            semantics[key] = tuple(sorted(choices))
        object.__setattr__(self, "required_semantics", MappingProxyType(semantics))


@dataclass(frozen=True, slots=True)
class ControlControllerExecutionCapability:
    """Chunk-execution choices supported by one target-compatible controller."""

    controller_id: ControllerId
    terminal_policies: tuple[TerminalPolicy, ...]
    supports_convergence: bool

    def __post_init__(self) -> None:
        if not isinstance(self.controller_id, ControllerId):
            raise ControlValidationError("control execution capability requires ControllerId")
        if (
            not isinstance(self.terminal_policies, tuple)
            or not self.terminal_policies
            or any(not isinstance(policy, TerminalPolicy) for policy in self.terminal_policies)
            or len(set(self.terminal_policies)) != len(self.terminal_policies)
            or tuple(sorted(self.terminal_policies)) != self.terminal_policies
        ):
            raise ControlValidationError("control execution terminal policies must be canonical")
        if not isinstance(self.supports_convergence, bool):
            raise ControlValidationError("control execution supports_convergence must be boolean")


@dataclass(frozen=True, slots=True)
class ControlTargetCapability:
    """Complete discoverable capability for one actuator resource."""

    resource: ActuatorResource
    controller_ids: tuple[ControllerId, ...]
    controller_executions: tuple[ControlControllerExecutionCapability, ...]
    command_spaces: tuple[ControlCommandSpaceCapability, ...]
    max_command_rate_hz: float
    embedded_base_joints: EmbeddedBaseJointCapability | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.resource, ActuatorResource):
            raise ControlValidationError("control target capability requires an actuator resource")
        if (
            not isinstance(self.controller_ids, tuple)
            or not self.controller_ids
            or any(not isinstance(item, ControllerId) for item in self.controller_ids)
            or len(set(self.controller_ids)) != len(self.controller_ids)
            or tuple(sorted(self.controller_ids)) != self.controller_ids
        ):
            raise ControlValidationError("control target capability controllers must be canonical")
        if (
            not isinstance(self.controller_executions, tuple)
            or not self.controller_executions
            or any(not isinstance(item, ControlControllerExecutionCapability) for item in self.controller_executions)
            or tuple(item.controller_id for item in self.controller_executions) != self.controller_ids
        ):
            raise ControlValidationError(
                "control target controller IDs and execution capabilities must be exactly consistent"
            )
        if (
            not isinstance(self.command_spaces, tuple)
            or not self.command_spaces
            or any(not isinstance(item, ControlCommandSpaceCapability) for item in self.command_spaces)
            or len({item.command_space_id for item in self.command_spaces}) != len(self.command_spaces)
            or tuple(sorted(item.command_space_id for item in self.command_spaces))
            != tuple(item.command_space_id for item in self.command_spaces)
        ):
            raise ControlValidationError("control target command spaces must be canonical")
        if (
            not isinstance(self.max_command_rate_hz, (int, float))
            or isinstance(self.max_command_rate_hz, bool)
            or not math.isfinite(float(self.max_command_rate_hz))
            or float(self.max_command_rate_hz) <= 0.0
        ):
            raise ControlValidationError("control target maximum command rate must be finite and positive")
        declared_controllers = {
            controller for command_space in self.command_spaces for controller in command_space.controller_ids
        }
        if declared_controllers != set(self.controller_ids):
            raise ControlValidationError("control target controllers and command spaces are inconsistent")
        if self.embedded_base_joints is not None and not isinstance(
            self.embedded_base_joints,
            EmbeddedBaseJointCapability,
        ):
            raise ControlValidationError("control target embedded base declaration must be typed")
        object.__setattr__(self, "max_command_rate_hz", float(self.max_command_rate_hz))


@runtime_checkable
class ControlTargetProvider(Protocol):
    """Trusted core-only lookup consumed by :class:`ControlService`."""

    def describe_control_target(self, resource: ActuatorResource) -> ControlTargetCapability: ...


@runtime_checkable
class ControlTargetCatalogProvider(Protocol):
    """Trusted core-only enumeration implemented by complete capability tables.

    This stays separate from :class:`ControlTargetProvider` so existing lookup-only
    providers and test doubles do not acquire a new structural requirement.
    """

    @property
    def resources(self) -> tuple[ActuatorResource, ...]: ...


def describe_control_target(
    capability: ResourceCapability,
    controllers: ControllerRegistry,
) -> ControlTargetCapability:
    """Lower admission capability through the actual sealed registries."""

    if not isinstance(capability, ResourceCapability):
        raise TypeError("control target description requires ResourceCapability")
    if not isinstance(controllers, ControllerRegistry):
        raise TypeError("control target description requires ControllerRegistry")

    command_spaces = tuple(
        _command_space_capability(capability, controllers, command_space_id)
        for command_space_id in sorted(capability.command_spaces)
    )
    used_controllers = tuple(
        sorted({controller_id for command_space in command_spaces for controller_id in command_space.controller_ids})
    )
    unused_controllers = tuple(sorted(set(capability.controllers) - set(used_controllers)))
    if unused_controllers:
        joined = ", ".join(str(item) for item in unused_controllers)
        raise UnsupportedControlError(f"resource capability controllers support none of its command spaces: {joined}")
    execution_capabilities: list[ControlControllerExecutionCapability] = []
    for controller_id in used_controllers:
        controller_descriptor = controllers.resolve(controller_id).descriptor
        if controller_descriptor.controller_id != controller_id:
            raise UnsupportedControlError("controller registry returned mismatched descriptor identity")
        execution_capabilities.append(
            ControlControllerExecutionCapability(
                controller_id=controller_id,
                terminal_policies=tuple(sorted(controller_descriptor.terminal_policies)),
                supports_convergence=controller_descriptor.supports_convergence,
            )
        )
    return ControlTargetCapability(
        resource=capability.resource,
        controller_ids=used_controllers,
        controller_executions=tuple(execution_capabilities),
        command_spaces=command_spaces,
        max_command_rate_hz=capability.max_command_rate_hz,
        embedded_base_joints=capability.embedded_base_joints,
    )


def normalize_control_target_track(
    capability: ResourceCapability,
    controllers: ControllerRegistry,
    track: ControlTrack,
) -> ControlTrack:
    """Normalize and validate a track against its discoverable target contract.

    Discovery and admission deliberately pass through the same descriptor
    builder.  In particular, a resource default frame is inserted before the
    command-space registry validates a frame-required track, while an authored
    frame outside the advertised set is rejected without reaching a backend.
    """

    if not isinstance(capability, ResourceCapability):
        raise TypeError("control target normalization requires ResourceCapability")
    if not isinstance(controllers, ControllerRegistry):
        raise TypeError("control target normalization requires ControllerRegistry")
    if not isinstance(track, ControlTrack):
        raise TypeError("control target normalization requires ControlTrack")
    target = describe_control_target(capability, controllers)
    if track.resource != target.resource:
        raise UnsupportedControlError("control track resource differs from its resolved capability")
    # Preserve the registry's precise unknown-controller error before applying
    # the narrower resource/controller compatibility check.
    controllers.resolve(track.controller)
    try:
        command = next(item for item in target.command_spaces if item.command_space_id == track.command_space)
    except StopIteration:
        raise UnsupportedControlError(
            f"resource {track.resource} does not support command space {track.command_space}"
        ) from None
    if track.controller not in command.controller_ids:
        raise UnsupportedControlError(
            f"resource {track.resource} controller {track.controller} is incompatible with {track.command_space}"
        )

    sample = track.frames[0]
    advertised_axes = tuple(axis.name for axis in command.axes)
    if sample.axes != advertised_axes:
        unknown_axes = tuple(axis for axis in sample.axes if axis not in advertised_axes)
        if unknown_axes:
            raise UnsupportedControlError(
                f"resource {track.resource} does not declare axis {unknown_axes[0]!r} for {track.command_space}"
            )
        raise UnsupportedControlError(
            f"resource {track.resource} {track.command_space} requires advertised axes {advertised_axes}"
        )
    for authored_unit, axis in zip(sample.units, command.axes, strict=True):
        if authored_unit not in axis.units:
            raise UnsupportedControlError(
                f"resource {track.resource} axis {axis.name!r} does not support unit {authored_unit!r}"
            )

    normalized_frame = sample.frame
    if normalized_frame is None and command.default_frame is not None:
        normalized_frame = command.default_frame
    if command.frame_requirement is FrameRequirement.REQUIRED and normalized_frame is None:
        raise ControlValidationError(f"command space {track.command_space} requires an explicit frame")
    if command.frame_requirement is FrameRequirement.FORBIDDEN and normalized_frame is not None:
        raise ControlValidationError(f"command space {track.command_space} forbids a coordinate frame")
    if (
        command.allowed_frames is not None
        and normalized_frame is not None
        and normalized_frame not in command.allowed_frames
    ):
        raise UnsupportedControlError(
            f"resource {track.resource} frame {normalized_frame!r} is outside the advertised frame set"
        )
    normalized = track
    if normalized_frame != sample.frame:
        normalized = replace(
            track,
            frames=tuple(replace(frame, frame=normalized_frame) for frame in track.frames),
        )

    # The command-space definition is the single authority for unit coupling,
    # semantics, interpolation, and frame shape.  Calling it here makes this
    # standalone normalizer and ControlChunkExecutor admission share the same path.
    controllers.resolve_command_space(normalized.command_space).validate(normalized)
    return normalized


def validate_control_target_track(
    capability: ResourceCapability,
    controllers: ControllerRegistry,
    track: ControlTrack,
) -> None:
    """Validate a track against the same exact contract exposed by discovery."""

    normalize_control_target_track(capability, controllers, track)


def _command_space_capability(
    capability: ResourceCapability,
    controllers: ControllerRegistry,
    command_space_id: CommandSpaceId,
) -> ControlCommandSpaceCapability:
    definition = controllers.resolve_command_space(command_space_id)
    compatible_controllers = tuple(
        controller_id
        for controller_id in sorted(capability.controllers)
        if command_space_id in controllers.resolve(controller_id).descriptor.command_spaces
    )
    if not compatible_controllers:
        raise UnsupportedControlError(
            f"resource capability command space {command_space_id} has no compatible controller"
        )
    axes = _axes(capability, definition)
    if definition.frame is FrameRequirement.FORBIDDEN:
        if command_space_id in capability.allowed_frames or command_space_id in capability.default_frames:
            raise UnsupportedControlError(
                f"frame-forbidden command space {command_space_id} has resource frame declarations"
            )
        allowed_frames: tuple[str, ...] | None = ()
        default_frame = None
    else:
        if command_space_id not in capability.allowed_frames:
            raise UnsupportedControlError(
                f"frame-capable command space {command_space_id} requires an explicit allowed-frame declaration"
            )
        allowed_frames = capability.allowed_frames[command_space_id]
        default_frame = capability.default_frames.get(command_space_id)
        if definition.frame is FrameRequirement.REQUIRED and not allowed_frames:
            raise UnsupportedControlError(f"frame-required command space {command_space_id} declares no allowed frames")
    required_semantics = MappingProxyType(
        {key: tuple(sorted(choices)) for key, choices in sorted(definition.required_semantics.items())}
    )
    return ControlCommandSpaceCapability(
        command_space_id=command_space_id,
        controller_ids=compatible_controllers,
        axes=axes,
        unit_rule=definition.unit_rule,
        supports_linear=definition.supports_linear,
        frame_requirement=definition.frame,
        allowed_frames=allowed_frames,
        default_frame=default_frame,
        required_semantics=required_semantics,
    )


def _axes(
    capability: ResourceCapability,
    definition: CommandSpaceDefinition,
) -> tuple[ControlAxisCapability, ...]:
    if definition.exact_axes is not None:
        if definition.space_id in capability.axis_units or definition.space_id in capability.ordered_axes:
            raise UnsupportedControlError(
                f"exact-axis command space {definition.space_id} cannot be overridden by resource axis metadata"
            )
        assert definition.exact_units is not None
        return tuple(
            ControlAxisCapability(name=axis, units=(unit,))
            for axis, unit in zip(definition.exact_axes, definition.exact_units, strict=True)
        )

    resource_axis_units = capability.axis_units.get(definition.space_id)
    if resource_axis_units is None:
        raise UnsupportedControlError(
            f"resource capability does not declare axes for dynamic command space {definition.space_id}"
        )
    ordered_axes = capability.ordered_axes.get(definition.space_id)
    if ordered_axes is None:
        raise UnsupportedControlError(
            f"resource capability does not declare ordered axes for dynamic command space {definition.space_id}"
        )
    if definition.unit_rule is UnitRule.UNIFORM:
        common_units = set(definition.allowed_uniform_units)
        for axis in ordered_axes:
            common_units.intersection_update(resource_axis_units[axis])
        if not common_units:
            raise UnsupportedControlError(
                f"resource axes have no shared uniform unit compatible with command space {definition.space_id}"
            )
        advertised = tuple(sorted(common_units))
        return tuple(ControlAxisCapability(name=axis, units=advertised) for axis in ordered_axes)

    result: list[ControlAxisCapability] = []
    for axis in ordered_axes:
        resource_units = resource_axis_units[axis]
        command_units = definition.allowed_axis_units
        units = resource_units if not command_units else resource_units & command_units
        if not units:
            raise UnsupportedControlError(
                f"resource axis {axis!r} has no unit compatible with command space {definition.space_id}"
            )
        result.append(ControlAxisCapability(name=axis, units=tuple(sorted(units))))
    return tuple(result)


__all__ = (
    "ControlAxisCapability",
    "ControlCommandSpaceCapability",
    "ControlControllerExecutionCapability",
    "ControlTargetCapability",
    "ControlTargetCatalogProvider",
    "ControlTargetProvider",
    "describe_control_target",
    "normalize_control_target_track",
    "validate_control_target_track",
)
