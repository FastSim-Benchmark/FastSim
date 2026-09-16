"""Fail-closed tree-planner submission rules for captured point closures.

This does not control passive joints or change the simulator's normal gripper
commands. It prevents a sealed tree-planning result from independently moving
coordinates whose closed-loop kinematics the planner cannot solve.
"""
from __future__ import annotations

from collections.abc import Callable

from fastsim.api.planning import PlanningCaptureError
from fastsim.api.scene import SceneCatalogSnapshot, SceneStateSnapshot
from fastsim.api.services import ControlTargetDescriptor
from fastsim.control import ControlChunk, ControlValidationError

_POSITION_SPACES = frozenset({"joint.position@1", "joint.trajectory_point@1"})


def closure_submission_validator(
    catalog: SceneCatalogSnapshot,
    state: SceneStateSnapshot,
    targets: tuple[ControlTargetDescriptor, ...],
) -> Callable[[ControlChunk], None]:
    """Pin coupled coordinate commands to the original capture, not revalidation."""
    if not catalog.point_closures:
        return lambda chunk: None
    coupled: dict[str, set[str]] = {}
    for closure in catalog.point_closures:
        coupled.setdefault(closure.entity_id, set()).update(closure.coupled_joint_ids)
    positions = {
        item.entity_id: dict(zip(item.joint_ids, zip(item.positions, item.position_units, strict=True), strict=True))
        for item in state.articulation_states
    }
    by_entity = {
        item.entity_id: {joint.authored_name: joint for joint in item.joints}
        for item in catalog.articulations
    }
    locks: dict[str, dict[str, tuple[float, str]]] = {}
    for entity_id, ids in coupled.items():
        joints = by_entity.get(entity_id, {})
        if len(joints) != sum(len(item.joints) for item in catalog.articulations if item.entity_id == entity_id):
            raise PlanningCaptureError("PLANNING_CLOSURE_UNSUPPORTED", "closure joint names are ambiguous")
        locks[entity_id] = {
            name: positions[entity_id][joint.joint_id] for name, joint in joints.items() if joint.joint_id in ids
        }
    target_by_key = {(target.entity_id, target.resource_group): target for target in targets}

    def validate(chunk: ControlChunk) -> None:
        for track in chunk.tracks:
            entity_id = str(track.resource.entity_id)
            held = locks.get(entity_id)
            if not held:
                continue
            target = target_by_key.get((entity_id, str(track.resource.group)))
            # A target with explicit physical position axes tells us whether
            # its resource intersects a closure; semantic gripper/EE axes do not.
            physical_axes = {
                axis.name for space in target.command_spaces for axis in space.axes
                if space.command_space_id in _POSITION_SPACES
            } if target is not None else set()
            if not physical_axes or not physical_axes.issubset(by_entity[entity_id]):
                raise ControlValidationError(
                    "PLANNING_CLOSURE_UNSUPPORTED: sealed closure planning requires explicit physical joint targets"
                )
            if not physical_axes.intersection(held):
                continue
            if str(track.command_space) not in _POSITION_SPACES or str(track.controller) != "joint.passthrough@1":
                raise ControlValidationError(
                    "PLANNING_CLOSURE_UNSUPPORTED: closure-coupled resources require passthrough position commands"
                )
            for frame in track.frames:
                if set(frame.axes) != physical_axes:
                    raise ControlValidationError("PLANNING_CLOSURE_UNSUPPORTED: closure target axes must be complete")
                for axis, value, unit in zip(frame.axes, frame.values, frame.units, strict=True):
                    expected = held.get(axis)
                    # This is command equality, not a physics settling deadband.
                    if expected is not None and (unit != expected[1] or value != expected[0]):
                        raise ControlValidationError(
                            "PLANNING_CLOSURE_MOTION_UNSUPPORTED: "
                            "tree planning must retain captured closure-coupled joint positions",
                        )
    return validate
