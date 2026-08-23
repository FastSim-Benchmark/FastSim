from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest

from fastsim.control.contracts import ActuatorResource, ControlContext, ResourceGroupId, WorldDependencyStamp
from fastsim.control.errors import ControlValidationError, UnsupportedControlError
from fastsim.control.projection import (
    BaseKinematicModel,
    EmbeddedBaseJointBinding,
    PlanningJointTrajectory,
    PlanningState,
    PlanningStateBinding,
    PlanningStateFieldBinding,
    PlanningTrajectoryPoint,
    ProjectionBinding,
    ProjectionCapability,
    ProjectionOptions,
    VirtualBaseAxes,
    VirtualJointProjection,
)
from fastsim.runtime import (
    EntityId,
    ObservationSnapshot,
    WorldStateFieldSchema,
    WorldStateSnapshot,
    WorldStateValue,
)

VIRTUAL = VirtualBaseAxes("virtual_base_x", "virtual_base_y", "virtual_base_yaw")


def binding() -> ProjectionBinding:
    return ProjectionBinding(
        virtual_base=VIRTUAL,
        arm_joint_names=("revolute_joint", "prismatic_joint"),
        arm_joint_units=("rad", "m"),
        base_resource=ActuatorResource(EntityId("robots.mobile"), ResourceGroupId("base")),
        arm_resource=ActuatorResource(EntityId("robots.mobile"), ResourceGroupId("arm")),
    )


def trajectory(
    points: tuple[tuple[float, float, float, float, float, float], ...],
    *,
    names: tuple[str, ...] = (*VIRTUAL.names, "revolute_joint", "prismatic_joint"),
) -> PlanningJointTrajectory:
    return PlanningJointTrajectory(
        joint_names=names,
        points=tuple(PlanningTrajectoryPoint(time_from_start_s=point[0], positions=point[1:]) for point in points),
    )


def test_holonomic_projection_preserves_nonuniform_time_and_unwraps_yaw() -> None:
    source = trajectory(
        (
            (0.0, 0.0, 0.0, math.pi - 0.1, 0.1, 0.02),
            (0.07, 0.1, 0.2, -math.pi + 0.1, 0.2, 0.03),
            (0.19, 0.2, 0.4, -math.pi + 0.2, 0.3, 0.04),
        )
    )
    result = VirtualJointProjection(binding()).project(source)
    assert tuple(frame.time_from_start_s for frame in result.base_track.frames) == (0.0, 0.07, 0.19)
    assert tuple(frame.time_from_start_s for frame in result.arm_track.frames) == (0.0, 0.07, 0.19)
    assert result.unwrapped_yaw_rad == pytest.approx((math.pi - 0.1, math.pi + 0.1, math.pi + 0.2))
    assert result.base_track.command_space.value == "base.path_point@1"
    assert result.arm_track.command_space.value == "joint.trajectory_point@1"
    assert result.arm_track.frames[0].axes == ("revolute_joint", "prismatic_joint")
    assert result.arm_track.frames[0].units == ("rad", "m")
    assert not set(VIRTUAL.names) & set(result.arm_track.frames[0].axes)


def test_multiple_projections_use_deterministic_resource_unique_track_ids() -> None:
    first_binding = binding()
    second_binding = replace(
        first_binding,
        base_resource=ActuatorResource(EntityId("robots.mobile-b"), ResourceGroupId("base")),
        arm_resource=ActuatorResource(EntityId("robots.mobile-b"), ResourceGroupId("arm")),
    )
    source = trajectory(((0.0, 0.0, 0.0, 0.0, 0.1, 0.02),))
    first = VirtualJointProjection(first_binding).project(source)
    repeated = VirtualJointProjection(first_binding).project(source)
    second = VirtualJointProjection(second_binding).project(source)

    assert (first.base_track.track_id, first.arm_track.track_id) == (
        repeated.base_track.track_id,
        repeated.arm_track.track_id,
    )
    assert (
        len(
            {
                first.base_track.track_id,
                first.arm_track.track_id,
                second.base_track.track_id,
                second.arm_track.track_id,
            }
        )
        == 4
    )
    assert first.base_track.track_id == "projected:13:robots.mobile:4:base"
    assert first.arm_track.track_id == "projected:13:robots.mobile:3:arm"


def test_strict_joint_name_binding_rejects_missing_unknown_and_shape_mismatch() -> None:
    projection = VirtualJointProjection(binding())
    bad_names = (*VIRTUAL.names, "revolute_joint", "unknown_joint")
    with pytest.raises(ControlValidationError, match=r"missing=.*prismatic_joint.*unknown=.*unknown_joint"):
        projection.project(trajectory(((0.0, 0.0, 0.0, 0.0, 0.1, 0.2),), names=bad_names))
    with pytest.raises(ControlValidationError, match="shape"):
        PlanningJointTrajectory(
            joint_names=(*VIRTUAL.names, "revolute_joint", "prismatic_joint"),
            points=(PlanningTrajectoryPoint(0.0, (0.0,)),),
        )


def test_differential_projection_accepts_forward_and_rejects_lateral_motion() -> None:
    projection = VirtualJointProjection(binding(), ProjectionOptions(BaseKinematicModel.DIFFERENTIAL))
    forward = trajectory(
        (
            (0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            (0.1, 0.2, 0.0, 0.0, 0.1, 0.01),
        )
    )
    assert projection.project(forward).base_track.frames[-1].values[0:2] == (0.2, 0.0)
    lateral = trajectory(
        (
            (0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            (0.1, 0.0, 0.2, 0.0, 0.1, 0.01),
        )
    )
    with pytest.raises(ControlValidationError, match="lateral"):
        projection.project(lateral)


def test_differential_projection_checks_constant_curvature_arc_geometry() -> None:
    projection = VirtualJointProjection(binding(), ProjectionOptions(BaseKinematicModel.DIFFERENTIAL))
    theta = 0.4
    radius = 1.2
    valid = trajectory(
        (
            (0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            (0.2, radius * math.sin(theta), radius * (1 - math.cos(theta)), theta, 0.1, 0.01),
        )
    )
    projection.project(valid)
    invalid = trajectory(
        (
            (0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            (0.2, 0.4, 0.4, theta, 0.1, 0.01),
        )
    )
    with pytest.raises(ControlValidationError, match="unicycle"):
        projection.project(invalid)


def test_ackermann_projection_rejects_rotate_in_place_and_excess_curvature() -> None:
    options = ProjectionOptions(
        BaseKinematicModel.ACKERMANN,
        wheelbase_m=1.0,
        max_steering_angle_rad=0.3,
    )
    projection = VirtualJointProjection(binding(), options)
    rotate = trajectory(
        (
            (0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            (0.1, 0.0, 0.0, 0.2, 0.1, 0.01),
        )
    )
    with pytest.raises(ControlValidationError, match="rotate in place"):
        projection.project(rotate)
    tight = trajectory(
        (
            (0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            (0.1, 0.2 * math.sin(0.5), 0.2 * (1 - math.cos(0.5)), 0.5, 0.1, 0.01),
        )
    )
    with pytest.raises(ControlValidationError, match="steering curvature"):
        projection.project(tight)


def test_ackermann_projection_rejects_lateral_and_inconsistent_arc_geometry() -> None:
    projection = VirtualJointProjection(
        binding(),
        ProjectionOptions(
            BaseKinematicModel.ACKERMANN,
            wheelbase_m=1.0,
            max_steering_angle_rad=0.7,
        ),
    )
    lateral = trajectory(
        (
            (0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            (0.1, 0.0, 0.2, 0.0, 0.1, 0.01),
        )
    )
    with pytest.raises(ControlValidationError, match="lateral"):
        projection.project(lateral)
    inconsistent = trajectory(
        (
            (0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            (0.1, 0.2, 0.2, 0.3, 0.1, 0.01),
        )
    )
    with pytest.raises(ControlValidationError, match="unicycle arc"):
        projection.project(inconsistent)


def test_projection_binding_rejects_virtual_physical_name_overlap() -> None:
    with pytest.raises(ControlValidationError, match="reuse"):
        ProjectionBinding(
            virtual_base=VIRTUAL,
            arm_joint_names=("virtual_base_x",),
            arm_joint_units=("rad",),
            base_resource=ActuatorResource(EntityId("robots.mobile"), ResourceGroupId("base")),
            arm_resource=ActuatorResource(EntityId("robots.mobile"), ResourceGroupId("arm")),
        )


def test_embedded_virtual_joints_require_exact_manifest_capability() -> None:
    embedded = EmbeddedBaseJointBinding("mobile-base-physical-v1", VIRTUAL.names)
    configured = replace(binding(), embedded_base_joints=embedded)

    class Capabilities:
        def __init__(self, capability: ProjectionCapability):
            self.capability = capability

        def resolve_projection(self, resource: ActuatorResource) -> ProjectionCapability:
            assert resource == configured.base_resource
            return self.capability

    with pytest.raises(UnsupportedControlError, match="manifest-backed"):
        VirtualJointProjection(configured)
    unsupported = Capabilities(
        ProjectionCapability(
            configured.base_resource,
            frozenset({BaseKinematicModel.HOLONOMIC}),
            embedded_base_joints=(),
        )
    )
    with pytest.raises(UnsupportedControlError, match="not declared"):
        VirtualJointProjection(configured, capabilities=unsupported)
    declared = Capabilities(
        ProjectionCapability(
            configured.base_resource,
            frozenset({BaseKinematicModel.HOLONOMIC}),
            embedded_base_joints=(embedded,),
        )
    )
    result = VirtualJointProjection(configured, capabilities=declared).project(
        trajectory(((0.0, 0.1, 0.2, 0.3, 0.4, 0.05),))
    )
    assert result.base_track.command_space.value == "joint.trajectory_point@1"
    assert result.base_track.frames[0].axes == VIRTUAL.names
    assert result.base_track.semantics["manifest_declaration"] == "mobile-base-physical-v1"


def test_planning_state_is_built_from_one_explicit_committed_context() -> None:
    base_path = "robot.base_pose"
    arm_path = "robot.arm_joint_position"
    base = np.asarray((1.0, 2.0, 0.0, 0.0, 0.0, 0.1, 0.995), dtype=np.float64)
    joints = np.asarray((0.2, 0.03), dtype=np.float64)

    def state_value(path: str, value: np.ndarray, *, frame: str) -> WorldStateValue:
        return WorldStateValue(
            WorldStateFieldSchema(
                path=path,
                dtype="float64",
                shape=tuple(value.shape),
                unit="dimensionless",
                frame=frame,
                provider="tests",
                provider_version="1",
            ),
            value,
        )

    world = WorldStateSnapshot(
        "run-1",
        1,
        4,
        0.04,
        5,
        100,
        "fastsim.world-state/1",
        {
            base_path: state_value(base_path, base, frame="world"),
            arm_path: state_value(arm_path, joints, frame="robot.arm"),
        },
    )
    observation = ObservationSnapshot(
        "run-1",
        1,
        4,
        0.04,
        6,
        100,
        "fastsim-observation/1",
        {},
    )
    dependency = WorldDependencyStamp(1, "scene-r1", "collision-r1")
    context = ControlContext(
        "run-1",
        1,
        world,
        observation,
        dependency,
        (base_path, arm_path),
    )
    state = PlanningState.from_context(
        context,
        PlanningStateBinding(
            PlanningStateFieldBinding(
                base_path,
                ("x", "y", "z", "qx", "qy", "qz", "qw"),
                ("m", "m", "m", "dimensionless", "dimensionless", "dimensionless", "dimensionless"),
                "world",
                "dimensionless",
            ),
            PlanningStateFieldBinding(
                arm_path,
                ("revolute_joint", "prismatic_joint"),
                ("rad", "m"),
                "robot.arm",
                "dimensionless",
            ),
        ),
    )
    assert state.observation == context.observation_ref
    assert state.dependency is dependency
    assert state.base_pose_world == pytest.approx(tuple(base))
    assert state.arm_joint_positions == pytest.approx(tuple(joints))
    assert state.source_paths == (base_path, arm_path)
    with pytest.raises(ControlValidationError, match="quaternion"):
        replace(state, base_pose_world=(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
    with pytest.raises(ControlValidationError, match="quaternion"):
        replace(state, base_pose_world=(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.5))
