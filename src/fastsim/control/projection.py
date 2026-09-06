"""Planning-only virtual-joint projection into physical control tracks."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol, runtime_checkable

import numpy as np

from fastsim.runtime import Freshness

from .contracts import (
    ActuatorResource,
    CommandSpaceId,
    ControlContext,
    ControlFrame,
    ControllerId,
    ControlObservationRef,
    ControlTrack,
    InterpolationMode,
    WorldDependencyStamp,
)
from .errors import ControlValidationError, UnsupportedControlError

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
_POSE_AXES = ("x", "y", "z", "qx", "qy", "qz", "qw")
_POSE_UNITS = ("m", "m", "m", "dimensionless", "dimensionless", "dimensionless", "dimensionless")
_STEERING_ROUNDOFF_ULPS = 8


class BaseKinematicModel(StrEnum):
    HOLONOMIC = "holonomic"
    DIFFERENTIAL = "differential"
    ACKERMANN = "ackermann"


@dataclass(frozen=True, slots=True)
class VirtualBaseAxes:
    x: str
    y: str
    yaw: str

    def __post_init__(self) -> None:
        if any(not isinstance(value, str) or not _NAME.fullmatch(value) for value in (self.x, self.y, self.yaw)):
            raise ControlValidationError("virtual base axes must be non-empty names")
        if len({self.x, self.y, self.yaw}) != 3:
            raise ControlValidationError("virtual base axes must be unique")

    @property
    def names(self) -> tuple[str, str, str]:
        return (self.x, self.y, self.yaw)


@dataclass(frozen=True, slots=True)
class PlanningStateFieldBinding:
    """Explicit interpretation of one committed world-state vector path."""

    path: str
    axes: tuple[str, ...]
    units: tuple[str, ...]
    frame: str
    schema_unit: str
    max_age_ticks: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.path, str) or not _NAME.fullmatch(self.path):
            raise ControlValidationError("planning-state path must be a stable identifier")
        axes = tuple(self.axes)
        units = tuple(self.units)
        if not axes or any(not isinstance(axis, str) or not _NAME.fullmatch(axis) for axis in axes):
            raise ControlValidationError("planning-state axes must be stable identifiers")
        if len(set(axes)) != len(axes) or len(units) != len(axes):
            raise ControlValidationError("planning-state axes and units must be unique and aligned")
        if any(not isinstance(unit, str) or not unit for unit in units):
            raise ControlValidationError("planning-state units must be explicit")
        if not isinstance(self.frame, str) or not _NAME.fullmatch(self.frame):
            raise ControlValidationError("planning-state frame must be a stable identifier")
        if not isinstance(self.schema_unit, str) or not self.schema_unit:
            raise ControlValidationError("planning-state schema unit must be explicit")
        if not isinstance(self.max_age_ticks, int) or isinstance(self.max_age_ticks, bool) or self.max_age_ticks < 0:
            raise ControlValidationError("planning-state max age must be non-negative")
        object.__setattr__(self, "axes", axes)
        object.__setattr__(self, "units", units)


@dataclass(frozen=True, slots=True)
class PlanningStateBinding:
    base_pose: PlanningStateFieldBinding
    arm_joint_positions: PlanningStateFieldBinding

    def __post_init__(self) -> None:
        if not isinstance(self.base_pose, PlanningStateFieldBinding) or not isinstance(
            self.arm_joint_positions,
            PlanningStateFieldBinding,
        ):
            raise ControlValidationError("planning state requires explicit base and arm field bindings")
        if self.base_pose.path == self.arm_joint_positions.path:
            raise ControlValidationError("planning base pose and arm joints require distinct source paths")
        if self.base_pose.axes != _POSE_AXES or self.base_pose.units != _POSE_UNITS:
            raise ControlValidationError("planning base pose binding must use canonical xyz/quaternion axes and units")
        if any(unit not in {"m", "rad"} for unit in self.arm_joint_positions.units):
            raise ControlValidationError("planning arm joint units must be SI position units m or rad")


@dataclass(frozen=True, slots=True)
class PlanningState:
    observation: ControlObservationRef
    dependency: WorldDependencyStamp
    base_pose_world: tuple[float, ...]
    arm_joint_names: tuple[str, ...]
    arm_joint_positions: tuple[float, ...]
    arm_joint_units: tuple[str, ...]
    source_paths: tuple[str, str]

    def __post_init__(self) -> None:
        if not isinstance(self.observation, ControlObservationRef):
            raise ControlValidationError("planning state requires a committed observation reference")
        if not isinstance(self.dependency, WorldDependencyStamp):
            raise ControlValidationError("planning state requires a world dependency stamp")
        base = _finite_vector(self.base_pose_world, "planning base pose")
        names = tuple(self.arm_joint_names)
        positions = _finite_vector(self.arm_joint_positions, "planning arm joint positions")
        units = tuple(self.arm_joint_units)
        if len(base) != 7:
            raise ControlValidationError("planning base pose must have seven values")
        quaternion_norm = math.sqrt(sum(value * value for value in base[3:7]))
        if quaternion_norm <= 1e-12 or abs(quaternion_norm - 1.0) > 1e-4:
            raise ControlValidationError("planning base pose quaternion must be non-zero and unit length")
        if not names or len(names) != len(positions) or len(units) != len(names):
            raise ControlValidationError("planning arm names, positions, and units must be non-empty and aligned")
        if len(set(names)) != len(names):
            raise ControlValidationError("planning arm joint names must be unique")
        if any(unit not in {"m", "rad"} for unit in units):
            raise ControlValidationError("planning arm joint units must be m or rad")
        paths = tuple(self.source_paths)
        if len(paths) != 2 or any(not isinstance(path, str) or not _NAME.fullmatch(path) for path in paths):
            raise ControlValidationError("planning state requires two explicit source paths")
        if paths[0] == paths[1]:
            raise ControlValidationError("planning state source paths must be distinct")
        object.__setattr__(self, "base_pose_world", base)
        object.__setattr__(self, "arm_joint_names", names)
        object.__setattr__(self, "arm_joint_positions", positions)
        object.__setattr__(self, "arm_joint_units", units)
        object.__setattr__(self, "source_paths", paths)

    @classmethod
    def from_context(cls, context: ControlContext, binding: PlanningStateBinding) -> PlanningState:
        """Build one planner view from exactly one committed ControlContext."""

        if not isinstance(context, ControlContext):
            raise TypeError("planning state source must be ControlContext")
        if not isinstance(binding, PlanningStateBinding):
            raise TypeError("planning state source requires PlanningStateBinding")
        base = _read_context_vector(context, binding.base_pose)
        arm = _read_context_vector(context, binding.arm_joint_positions)
        return cls(
            observation=context.observation_ref,
            dependency=context.dependency,
            base_pose_world=base,
            arm_joint_names=binding.arm_joint_positions.axes,
            arm_joint_positions=arm,
            arm_joint_units=binding.arm_joint_positions.units,
            source_paths=(binding.base_pose.path, binding.arm_joint_positions.path),
        )


@dataclass(frozen=True, slots=True)
class PlanningTrajectoryPoint:
    time_from_start_s: float
    positions: tuple[float, ...]

    def __post_init__(self) -> None:
        if (
            not isinstance(self.time_from_start_s, (int, float))
            or isinstance(self.time_from_start_s, bool)
            or not math.isfinite(float(self.time_from_start_s))
            or self.time_from_start_s < 0.0
        ):
            raise ControlValidationError("planning point time must be finite and non-negative")
        try:
            positions = tuple(self.positions)
        except TypeError as error:
            raise ControlValidationError("planning positions must be a finite non-empty vector") from error
        if not positions or any(
            not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(float(value))
            for value in positions
        ):
            raise ControlValidationError("planning positions must be finite and non-empty")
        object.__setattr__(self, "time_from_start_s", float(self.time_from_start_s))
        object.__setattr__(self, "positions", tuple(float(value) for value in positions))


@dataclass(frozen=True, slots=True)
class PlanningJointTrajectory:
    joint_names: tuple[str, ...]
    points: tuple[PlanningTrajectoryPoint, ...]

    def __post_init__(self) -> None:
        try:
            names = tuple(self.joint_names)
            points = tuple(self.points)
        except TypeError as error:
            raise ControlValidationError("planning trajectory names and points must be sequences") from error
        if not names or any(not isinstance(name, str) or not _NAME.fullmatch(name) for name in names):
            raise ControlValidationError("planning joint names must be non-empty")
        if len(set(names)) != len(names):
            raise ControlValidationError("planning joint names must be unique")
        if not points or points[0].time_from_start_s != 0.0:
            raise ControlValidationError("planning trajectory must begin at time zero")
        previous = -1.0
        for point in points:
            if not isinstance(point, PlanningTrajectoryPoint):
                raise ControlValidationError("planning trajectory contains a non-point value")
            if len(point.positions) != len(names):
                raise ControlValidationError("planning point shape does not match joint names")
            if point.time_from_start_s <= previous:
                raise ControlValidationError("planning trajectory times must be strictly increasing")
            previous = point.time_from_start_s
        object.__setattr__(self, "joint_names", names)
        object.__setattr__(self, "points", points)


@dataclass(frozen=True, slots=True)
class EmbeddedBaseJointBinding:
    """Manifest-declared physical joints that realize planner base axes."""

    declaration_id: str
    physical_joint_names: tuple[str, str, str]
    units: tuple[str, str, str] = ("m", "m", "rad")
    controller: ControllerId = field(default_factory=lambda: ControllerId("joint.passthrough@1"))

    def __post_init__(self) -> None:
        if not isinstance(self.declaration_id, str) or not _NAME.fullmatch(self.declaration_id):
            raise ControlValidationError("embedded base-joint declaration requires a stable manifest ID")
        names = tuple(self.physical_joint_names)
        units = tuple(self.units)
        if len(names) != 3 or any(not isinstance(name, str) or not _NAME.fullmatch(name) for name in names):
            raise ControlValidationError("embedded base binding requires three physical joint names")
        if len(set(names)) != 3:
            raise ControlValidationError("embedded physical base joint names must be unique")
        if units != ("m", "m", "rad"):
            raise ControlValidationError("embedded x/y/yaw base joints must use units (m, m, rad)")
        if isinstance(self.controller, str):
            object.__setattr__(self, "controller", ControllerId(self.controller))
        if not isinstance(self.controller, ControllerId):
            raise ControlValidationError("embedded base-joint controller must be ControllerId")
        object.__setattr__(self, "physical_joint_names", names)
        object.__setattr__(self, "units", units)


@dataclass(frozen=True, slots=True)
class ProjectionBinding:
    virtual_base: VirtualBaseAxes
    arm_joint_names: tuple[str, ...]
    arm_joint_units: tuple[str, ...]
    base_resource: ActuatorResource
    arm_resource: ActuatorResource
    base_controller: ControllerId = field(default_factory=lambda: ControllerId("base.passthrough@1"))
    arm_controller: ControllerId = field(default_factory=lambda: ControllerId("joint.passthrough@1"))
    world_frame: str = "world"
    embedded_base_joints: EmbeddedBaseJointBinding | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.virtual_base, VirtualBaseAxes):
            raise ControlValidationError("projection requires VirtualBaseAxes")
        try:
            names = tuple(self.arm_joint_names)
            units = tuple(self.arm_joint_units)
        except TypeError as error:
            raise ControlValidationError("projection arm joints and units must be sequences") from error
        if not names or len(names) != len(units):
            raise ControlValidationError("projection arm joints and units must be non-empty and aligned")
        if len(set(names)) != len(names):
            raise ControlValidationError("projection arm joint names must be unique")
        if set(names) & set(self.virtual_base.names):
            raise ControlValidationError("physical arm joints cannot reuse planning-only virtual joint names")
        if self.embedded_base_joints is not None and not isinstance(
            self.embedded_base_joints,
            EmbeddedBaseJointBinding,
        ):
            raise ControlValidationError("embedded base joints must use EmbeddedBaseJointBinding")
        if self.embedded_base_joints is not None and set(names) & set(self.embedded_base_joints.physical_joint_names):
            raise ControlValidationError("embedded base joints cannot overlap physical arm joints")
        if any(unit not in {"m", "rad"} for unit in units):
            raise ControlValidationError("projection arm joint units must be SI position units m or rad")
        if not isinstance(self.base_resource, ActuatorResource) or not isinstance(self.arm_resource, ActuatorResource):
            raise ControlValidationError("projection requires physical base and arm resources")
        if self.base_resource == self.arm_resource:
            raise ControlValidationError("projection base and arm must use distinct semantic resource groups")
        if isinstance(self.base_controller, str):
            object.__setattr__(self, "base_controller", ControllerId(self.base_controller))
        if isinstance(self.arm_controller, str):
            object.__setattr__(self, "arm_controller", ControllerId(self.arm_controller))
        if not isinstance(self.base_controller, ControllerId) or not isinstance(self.arm_controller, ControllerId):
            raise ControlValidationError("projection controllers must use ControllerId")
        if not isinstance(self.world_frame, str) or not _NAME.fullmatch(self.world_frame):
            raise ControlValidationError("projection world frame must be non-empty")
        object.__setattr__(self, "arm_joint_names", names)
        object.__setattr__(self, "arm_joint_units", units)


@dataclass(frozen=True, slots=True)
class ProjectionCapability:
    """Projection support resolved from an immutable robot/entity manifest."""

    base_resource: ActuatorResource
    supported_models: frozenset[BaseKinematicModel]
    supports_pose_path: bool = True
    embedded_base_joints: tuple[EmbeddedBaseJointBinding, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.base_resource, ActuatorResource):
            raise ControlValidationError("projection capability requires a base resource")
        try:
            models = frozenset(
                item if isinstance(item, BaseKinematicModel) else BaseKinematicModel(item)
                for item in self.supported_models
            )
        except (TypeError, ValueError) as error:
            raise ControlValidationError("projection capability contains an unknown kinematic model") from error
        if not models:
            raise ControlValidationError("projection capability must support at least one kinematic model")
        if not isinstance(self.supports_pose_path, bool):
            raise ControlValidationError("projection supports_pose_path must be boolean")
        embedded = tuple(self.embedded_base_joints)
        if any(not isinstance(item, EmbeddedBaseJointBinding) for item in embedded):
            raise ControlValidationError("projection embedded capabilities require typed bindings")
        if len({item.declaration_id for item in embedded}) != len(embedded):
            raise ControlValidationError("projection embedded declaration IDs must be unique")
        object.__setattr__(self, "supported_models", models)
        object.__setattr__(self, "embedded_base_joints", embedded)


@runtime_checkable
class ProjectionCapabilityProvider(Protocol):
    def resolve_projection(self, resource: ActuatorResource) -> ProjectionCapability: ...


def validate_projection_binding(
    binding: ProjectionBinding,
    options: ProjectionOptions,
    provider: ProjectionCapabilityProvider,
) -> ProjectionCapability:
    """Validate projection support before a chunk can produce side effects."""

    if not isinstance(binding, ProjectionBinding) or not isinstance(options, ProjectionOptions):
        raise TypeError("projection admission requires typed binding and options")
    if not isinstance(provider, ProjectionCapabilityProvider):
        raise TypeError("projection admission requires ProjectionCapabilityProvider")
    capability = provider.resolve_projection(binding.base_resource)
    if not isinstance(capability, ProjectionCapability) or capability.base_resource != binding.base_resource:
        raise UnsupportedControlError("projection provider returned no matching base capability")
    if options.model not in capability.supported_models:
        raise UnsupportedControlError(f"base resource does not support {options.model.value} projection")
    embedded = binding.embedded_base_joints
    if embedded is None:
        if not capability.supports_pose_path:
            raise UnsupportedControlError("base resource does not support physical pose-path projection")
        return capability
    declared = {item.declaration_id: item for item in capability.embedded_base_joints}
    if declared.get(embedded.declaration_id) != embedded:
        raise UnsupportedControlError("embedded virtual joints are not declared by the entity manifest")
    return capability


@dataclass(frozen=True, slots=True)
class ProjectionOptions:
    """Physical base feasibility options with explicit independent units.

    ``feasibility_tolerance_m`` bounds each segment's absolute perpendicular
    position error from its unicycle chord, not relative travel error. For
    initial-heading displacement ``(f, l)`` and half heading change ``h``, the
    distance is ``abs(l*cos(h) - f*sin(h))``. This is unrelated to
    collision or stale-capture tolerances.

    Ackermann steering is bounded independently in radians, with only eight
    ulps of the configured angle for floating-point round-off. The spatial
    tolerance is neither steering slack nor a minimum legal travel distance.
    """

    model: BaseKinematicModel = BaseKinematicModel.HOLONOMIC
    feasibility_tolerance_m: float = 1e-5
    wheelbase_m: float | None = None
    max_steering_angle_rad: float | None = None

    def __post_init__(self) -> None:
        try:
            model = self.model if isinstance(self.model, BaseKinematicModel) else BaseKinematicModel(self.model)
        except (TypeError, ValueError) as error:
            raise ControlValidationError("unknown base kinematic model") from error
        object.__setattr__(self, "model", model)
        if (
            not isinstance(self.feasibility_tolerance_m, (int, float))
            or isinstance(self.feasibility_tolerance_m, bool)
            or not math.isfinite(float(self.feasibility_tolerance_m))
            or self.feasibility_tolerance_m <= 0.0
        ):
            raise ControlValidationError("projection feasibility tolerance must be finite and positive")
        object.__setattr__(self, "feasibility_tolerance_m", float(self.feasibility_tolerance_m))
        if model is BaseKinematicModel.ACKERMANN:
            if not _positive_finite(self.wheelbase_m) or not _positive_finite(self.max_steering_angle_rad):
                raise ControlValidationError("Ackermann projection requires wheelbase and maximum steering angle")
            if float(self.max_steering_angle_rad) >= math.pi / 2:
                raise ControlValidationError("Ackermann steering angle must be below pi/2")
            object.__setattr__(self, "wheelbase_m", float(self.wheelbase_m))
            object.__setattr__(self, "max_steering_angle_rad", float(self.max_steering_angle_rad))
        elif self.wheelbase_m is not None or self.max_steering_angle_rad is not None:
            raise ControlValidationError("wheelbase and steering angle are only valid for Ackermann projection")


@dataclass(frozen=True, slots=True)
class ProjectionResult:
    base_track: ControlTrack
    arm_track: ControlTrack
    unwrapped_yaw_rad: tuple[float, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.base_track, ControlTrack) or not isinstance(self.arm_track, ControlTrack):
            raise ControlValidationError("projection result requires physical base and arm tracks")
        yaw = _finite_vector(self.unwrapped_yaw_rad, "projected unwrapped yaw")
        if len(yaw) != len(self.base_track.frames) or len(yaw) != len(self.arm_track.frames):
            raise ControlValidationError("projection result timelines are inconsistent")
        object.__setattr__(self, "unwrapped_yaw_rad", yaw)


class VirtualJointProjection:
    """Project planning-only SE(2) axes without creating backend joint names."""

    def __init__(
        self,
        binding: ProjectionBinding,
        options: ProjectionOptions | None = None,
        *,
        capabilities: ProjectionCapabilityProvider | None = None,
    ):
        if not isinstance(binding, ProjectionBinding):
            raise TypeError("virtual joint projection requires ProjectionBinding")
        self._binding = binding
        self._options = options or ProjectionOptions()
        if not isinstance(self._options, ProjectionOptions):
            raise TypeError("virtual joint projection options must be ProjectionOptions")
        if capabilities is not None:
            validate_projection_binding(binding, self._options, capabilities)
        elif binding.embedded_base_joints is not None:
            raise UnsupportedControlError(
                "embedded virtual joints require manifest-backed projection capability validation"
            )

    def project(self, trajectory: PlanningJointTrajectory) -> ProjectionResult:
        if not isinstance(trajectory, PlanningJointTrajectory):
            raise TypeError("project requires PlanningJointTrajectory")
        expected = set(self._binding.virtual_base.names) | set(self._binding.arm_joint_names)
        actual = set(trajectory.joint_names)
        if actual != expected:
            missing = sorted(expected - actual)
            unknown = sorted(actual - expected)
            raise ControlValidationError(f"planning joint binding mismatch; missing={missing}, unknown={unknown}")
        indices = {name: index for index, name in enumerate(trajectory.joint_names)}
        axes = self._binding.virtual_base
        x = tuple(point.positions[indices[axes.x]] for point in trajectory.points)
        y = tuple(point.positions[indices[axes.y]] for point in trajectory.points)
        yaw = _unwrap(tuple(point.positions[indices[axes.yaw]] for point in trajectory.points))
        self._validate_base_path(x, y, yaw)

        embedded = self._binding.embedded_base_joints
        if embedded is None:
            base_frames = tuple(
                ControlFrame(
                    time_from_start_s=point.time_from_start_s,
                    axes=_POSE_AXES,
                    values=(
                        x[index],
                        y[index],
                        0.0,
                        0.0,
                        0.0,
                        math.sin(yaw[index] / 2.0),
                        math.cos(yaw[index] / 2.0),
                    ),
                    units=_POSE_UNITS,
                    frame=self._binding.world_frame,
                )
                for index, point in enumerate(trajectory.points)
            )
            base_controller = self._binding.base_controller
            base_space = CommandSpaceId("base.path_point@1")
            base_semantics = {
                "projection_model": self._options.model.value,
                "source_axes": self._binding.virtual_base.names,
            }
        else:
            base_frames = tuple(
                ControlFrame(
                    time_from_start_s=point.time_from_start_s,
                    axes=embedded.physical_joint_names,
                    values=(x[index], y[index], yaw[index]),
                    units=embedded.units,
                )
                for index, point in enumerate(trajectory.points)
            )
            base_controller = embedded.controller
            base_space = CommandSpaceId("joint.trajectory_point@1")
            base_semantics = {
                "projection_model": self._options.model.value,
                "manifest_declaration": embedded.declaration_id,
                "source_axes": self._binding.virtual_base.names,
            }
        arm_frames = tuple(
            ControlFrame(
                time_from_start_s=point.time_from_start_s,
                axes=self._binding.arm_joint_names,
                values=tuple(point.positions[indices[name]] for name in self._binding.arm_joint_names),
                units=self._binding.arm_joint_units,
            )
            for point in trajectory.points
        )
        base = ControlTrack(
            track_id=_projected_track_id(self._binding.base_resource),
            resource=self._binding.base_resource,
            controller=base_controller,
            command_space=base_space,
            frames=base_frames,
            interpolation=InterpolationMode.ZERO_ORDER_HOLD,
            semantics=base_semantics,
        )
        arm = ControlTrack(
            track_id=_projected_track_id(self._binding.arm_resource),
            resource=self._binding.arm_resource,
            controller=self._binding.arm_controller,
            command_space=CommandSpaceId("joint.trajectory_point@1"),
            frames=arm_frames,
            interpolation=InterpolationMode.LINEAR,
            semantics={"binding": "physical_joint_names"},
        )
        leaked_axes = (set(base.frames[0].axes) | set(arm.frames[0].axes)) & set(self._binding.virtual_base.names)
        explicitly_physical = set() if embedded is None else set(embedded.physical_joint_names)
        if leaked_axes - explicitly_physical:
            raise RuntimeError("planning-only virtual joints leaked into physical tracks")
        return ProjectionResult(base, arm, yaw)

    def _validate_base_path(
        self,
        x: tuple[float, ...],
        y: tuple[float, ...],
        yaw: tuple[float, ...],
    ) -> None:
        if self._options.model is BaseKinematicModel.HOLONOMIC:
            return
        tolerance = self._options.feasibility_tolerance_m
        for index in range(1, len(x)):
            dx = x[index] - x[index - 1]
            dy = y[index] - y[index - 1]
            heading = yaw[index - 1]
            delta_yaw = yaw[index] - yaw[index - 1]
            if not all(math.isfinite(value) for value in (dx, dy, delta_yaw)):
                raise ControlValidationError("planning segment displacement must be representable and finite")
            forward = math.cos(heading) * dx + math.sin(heading) * dy
            lateral = -math.sin(heading) * dx + math.cos(heading) * dy
            distance = math.hypot(dx, dy)
            label = "differential" if self._options.model is BaseKinematicModel.DIFFERENTIAL else "Ackermann"
            half_yaw = delta_yaw / 2.0
            residual = lateral * math.cos(half_yaw) - forward * math.sin(half_yaw)
            if not all(math.isfinite(value) for value in (forward, lateral, distance, residual)):
                raise ControlValidationError("planning segment kinematics must be representable and finite")
            if abs(residual) > tolerance:
                if delta_yaw == 0.0:
                    raise ControlValidationError(f"{label} base path contains infeasible lateral motion")
                raise ControlValidationError(f"{label} base path violates unicycle arc kinematics")
            if self._options.model is BaseKinematicModel.ACKERMANN:
                if distance == 0.0:
                    if delta_yaw != 0.0:
                        raise ControlValidationError("Ackermann base cannot rotate in place")
                else:
                    assert self._options.wheelbase_m is not None
                    assert self._options.max_steering_angle_rad is not None
                    wheelbase = self._options.wheelbase_m
                    turn = 2.0 * abs(math.sin(half_yaw)) if half_yaw != 0.0 else abs(delta_yaw)
                    steering = _steering_angle(wheelbase, turn, distance)
                    maximum = self._options.max_steering_angle_rad
                    roundoff = _STEERING_ROUNDOFF_ULPS * math.ulp(maximum)
                    if steering > maximum + roundoff:
                        raise ControlValidationError("Ackermann path exceeds configured steering curvature")


def _steering_angle(wheelbase: float, turn: float, distance: float) -> float:
    """atan2(wheelbase * turn, distance) without product over/underflow."""

    if turn == 0.0:
        return 0.0
    wheel_mantissa, wheel_exponent = math.frexp(wheelbase)
    turn_mantissa, turn_exponent = math.frexp(turn)
    distance_mantissa, distance_exponent = math.frexp(distance)
    product_exponent = wheel_exponent + turn_exponent
    common_exponent = max(product_exponent, distance_exponent)
    numerator = math.ldexp(wheel_mantissa * turn_mantissa, product_exponent - common_exponent)
    denominator = math.ldexp(distance_mantissa, distance_exponent - common_exponent)
    return math.atan2(numerator, denominator)


def _projected_track_id(resource: ActuatorResource) -> str:
    """Return an injective, deterministic ID for one projected resource."""

    entity = resource.entity_id.value
    group = resource.group.value
    return f"projected:{len(entity)}:{entity}:{len(group)}:{group}"


def _unwrap(values: tuple[float, ...]) -> tuple[float, ...]:
    result = [values[0]]
    for value in values[1:]:
        previous = result[-1]
        raw_delta = value - previous
        if not math.isfinite(raw_delta):
            raise ControlValidationError("planning heading difference must be representable and finite")
        # Adding pi before reduction destroys significant bits of tiny legal
        # turns. Preserve an already-shortest delta exactly; reduce only wraps.
        delta = raw_delta
        if abs(delta) > math.pi:
            delta = math.remainder(delta, 2.0 * math.pi)
            if abs(delta) == math.pi:
                delta = math.copysign(math.pi, raw_delta)
        result.append(previous + delta)
    return tuple(result)


def _read_context_vector(
    context: ControlContext,
    binding: PlanningStateFieldBinding,
) -> tuple[float, ...]:
    if binding.path not in context.allowed_channels:
        raise ControlValidationError(f"planning-state path {binding.path!r} is outside session scope")
    value = context.world_state.values.get(binding.path)
    if value is None:
        raise ControlValidationError(f"planning-state path {binding.path!r} is absent from the committed context")
    schema = value.schema
    if schema.path != binding.path:
        raise ControlValidationError("planning-state value does not match its bound path")
    if schema.shape != (len(binding.axes),):
        raise ControlValidationError(
            f"planning-state path {binding.path!r} has shape {schema.shape}, expected {(len(binding.axes),)}"
        )
    if schema.dtype not in {"float32", "float64"}:
        raise ControlValidationError(f"planning-state path {binding.path!r} must use float32 or float64")
    if schema.frame != binding.frame or schema.unit != binding.schema_unit:
        raise ControlValidationError(f"planning-state path {binding.path!r} has incompatible frame or schema unit")
    if value.freshness is not Freshness.FRESH or value.age_ticks > binding.max_age_ticks:
        raise ControlValidationError(f"planning-state path {binding.path!r} is stale")
    array = np.asarray(value.value)
    if tuple(array.shape) != schema.shape or str(array.dtype) != schema.dtype:
        raise ControlValidationError(f"planning-state path {binding.path!r} changed after snapshot validation")
    return _finite_vector(tuple(array.tolist()), f"planning-state path {binding.path!r}")


def _finite_vector(values: object, label: str) -> tuple[float, ...]:
    try:
        result = tuple(values)  # type: ignore[arg-type]
    except TypeError as error:
        raise ControlValidationError(f"{label} must be a vector") from error
    if not result or any(
        not isinstance(value, (int, float, np.integer, np.floating))
        or isinstance(value, (bool, np.bool_))
        or not math.isfinite(float(value))
        for value in result
    ):
        raise ControlValidationError(f"{label} must contain finite numeric values")
    return tuple(float(value) for value in result)


def _positive_finite(value: object) -> bool:
    return bool(
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and float(value) > 0.0
    )


__all__ = (
    "BaseKinematicModel",
    "EmbeddedBaseJointBinding",
    "PlanningJointTrajectory",
    "PlanningState",
    "PlanningStateBinding",
    "PlanningStateFieldBinding",
    "PlanningTrajectoryPoint",
    "ProjectionBinding",
    "ProjectionCapability",
    "ProjectionCapabilityProvider",
    "ProjectionOptions",
    "ProjectionResult",
    "VirtualBaseAxes",
    "VirtualJointProjection",
    "validate_projection_binding",
)
