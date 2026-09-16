"""Authority-side bounds for explicitly declared physical joint positions."""

from __future__ import annotations

from collections.abc import Callable

from fastsim.api.scene import SceneCatalogSnapshot, SceneStateSnapshot
from fastsim.api.services import ControlTargetDescriptor
from fastsim.control import ControlChunk, ControlValidationError
from fastsim.control._joint_limits import CAPTURED_START_LIMIT_TOLERANCE

_POSITION_SPACES = frozenset({"joint.position@1", "joint.trajectory_point@1"})


def physical_joint_submission_validator(
    catalog: SceneCatalogSnapshot,
    state: SceneStateSnapshot,
    targets: tuple[ControlTargetDescriptor, ...],
) -> Callable[[ControlChunk], None]:
    """Snapshot bounds and authorized axes, without inventing passive drives."""
    joints = {item.entity_id: item.joints for item in catalog.articulations}
    positions = {
        item.entity_id: dict(zip(item.joint_ids, item.positions, strict=True)) for item in state.articulation_states
    }
    specifications = {}
    for target in targets:
        entity_joints = joints.get(target.entity_id, ())
        by_name = {joint.authored_name: joint for joint in entity_joints}
        for space in target.command_spaces:
            if space.command_space_id not in _POSITION_SPACES:
                continue
            key = (target.entity_id, target.resource_group, space.command_space_id)
            axes = tuple(axis.name for axis in space.axes)
            if len(by_name) != len(entity_joints) or any(axis not in by_name for axis in axes):
                specifications[key] = None
                continue
            specifications[key] = (
                axes,
                tuple(
                    (
                        by_name[axis].position_unit,
                        by_name[axis].lower,
                        by_name[axis].upper,
                        positions.get(target.entity_id, {}).get(by_name[axis].joint_id),
                    )
                    for axis in axes
                ),
                tuple(space.controller_ids),
                tuple(tuple(axis.units) for axis in space.axes),
            )

    def validate(chunk: ControlChunk) -> None:
        for track in chunk.tracks:
            if str(track.command_space) not in _POSITION_SPACES:
                continue
            spec = specifications.get(
                (str(track.resource.entity_id), str(track.resource.group), str(track.command_space))
            )
            if spec is None:
                raise ControlValidationError(
                    "PHYSICAL_JOINT_TARGET_UNSUPPORTED: explicit physical joints must be advertised and unambiguous"
                )
            axes, bounds, controllers, advertised_units = spec
            if str(track.controller) not in controllers:
                raise ControlValidationError("PHYSICAL_JOINT_TARGET_UNSUPPORTED: controller is not advertised")
            for index, frame in enumerate(track.frames):
                if frame.axes != axes or any(
                    unit != bound[0] or unit not in allowed
                    for unit, bound, allowed in zip(frame.units, bounds, advertised_units, strict=True)
                ):
                    raise ControlValidationError("PHYSICAL_JOINT_TARGET_UNSUPPORTED: axes or units are not advertised")
                captured_start = index == 0 and frame.values == tuple(bound[3] for bound in bounds)
                for value, (unit, lower, upper, _) in zip(frame.values, bounds, strict=True):
                    if lower is None or lower <= value <= upper:
                        continue
                    tolerance = CAPTURED_START_LIMIT_TOLERANCE[unit]
                    if captured_start and lower - tolerance <= value <= upper + tolerance:
                        continue
                    raise ControlValidationError(
                        "PHYSICAL_JOINT_LIMIT_EXCEEDED: waypoint exceeds a physical joint limit"
                    )

    return validate
