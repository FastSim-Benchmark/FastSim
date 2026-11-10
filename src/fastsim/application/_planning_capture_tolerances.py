"""Immutable planning capture policy and catalog-scoped ownership resolution."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import cast

from fastsim.api.frames import FrameCatalogSnapshot, FrameKind
from fastsim.api.geometry import GeometryCatalogSnapshot
from fastsim.api.scene import SceneCatalogSnapshot
from fastsim.plan import ExecutionPlan

_DEFAULT = 0.001


@dataclass(frozen=True, slots=True)
class RobotCaptureTolerance:
    entity_id: str
    angular_rad: float
    linear_m: float
    # Physical authored name, SI position unit, tolerance.
    joints: tuple[tuple[str, str, float], ...] = ()


@dataclass(frozen=True, slots=True)
class ObjectCaptureTolerance:
    entity_id: str
    angular_rad: float


CaptureTolerance = RobotCaptureTolerance | ObjectCaptureTolerance


def _number(value: object) -> float:
    if type(value) is not float:
        raise ValueError("compiled planning_capture_tolerances must contain canonical floats")
    number = cast(float, value)
    if not math.isfinite(number) or number < 0:
        raise ValueError("planning_capture_tolerances must be finite nonnegative numbers")
    return float(number)


def planning_capture_tolerances_from_plan(plan: ExecutionPlan) -> tuple[CaptureTolerance, ...]:
    result: list[CaptureTolerance] = []
    for entity_id, entity in plan.entities.items():
        if not isinstance(entity, Mapping):
            continue
        if entity.get("enabled") is False:
            continue
        params = entity.get("params", {})
        if not isinstance(params, Mapping) or "planning_capture_tolerances" not in params:
            continue
        profile = params["planning_capture_tolerances"]
        if entity.get("kind") == "object":
            if not isinstance(profile, Mapping) or set(profile) != {"angular_rad"}:
                raise ValueError("invalid compiled object planning_capture_tolerances profile")
            result.append(ObjectCaptureTolerance(entity_id, _number(profile["angular_rad"])))
            continue
        if entity.get("kind") != "robot":
            raise ValueError("planning_capture_tolerances requires a robot or object entity")
        if not isinstance(profile, Mapping) or set(profile) != {"angular_rad", "linear_m", "joints"}:
            raise ValueError("invalid compiled planning_capture_tolerances profile")
        overrides = profile["joints"]
        if not isinstance(overrides, Mapping):
            raise ValueError("planning_capture_tolerances.joints must be a mapping")
        joints = []
        for name, values in overrides.items():
            if type(name) is not str or not name or not isinstance(values, Mapping):
                raise ValueError("invalid planning_capture_tolerances joint override")
            if set(values) not in ({"angular_rad"}, {"linear_m"}):
                raise ValueError("planning_capture_tolerances joint override requires exactly one SI unit")
            field = next(iter(values))
            joints.append((name, "rad" if field == "angular_rad" else "m", _number(values[field])))
        result.append(
            RobotCaptureTolerance(
                entity_id,
                _number(profile["angular_rad"]),
                _number(profile["linear_m"]),
                tuple(sorted(joints)),
            )
        )
    return tuple(result)


@dataclass(frozen=True, slots=True)
class ResolvedCaptureTolerances:
    joint_values: Mapping[tuple[str, str, str], float]
    link_angles: Mapping[str, float]
    frame_angles: Mapping[str, float]
    frame_owners: Mapping[str, str | None]
    world_frames: frozenset[str]
    geometry_angles: Mapping[str, float]
    entity_angles: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))

    def frame_angle(self, target: str, source: str) -> float:
        known = [frame for frame in (target, source) if frame in self.frame_angles]
        if not known:
            return _DEFAULT
        owner = self.frame_owners[known[0]]
        if any(frame not in self.world_frames and self.frame_owners.get(frame) != owner for frame in (target, source)):
            return _DEFAULT
        # Never add joint/endpoint deadbands. Unknown ownership retains default.
        return max(self.frame_angles[frame] for frame in known)


def resolve_capture_tolerances(
    profiles: tuple[CaptureTolerance, ...],
    scene: SceneCatalogSnapshot,
    frames: FrameCatalogSnapshot,
    geometry: GeometryCatalogSnapshot,
) -> ResolvedCaptureTolerances:
    entities = {entity.entity_id: entity for entity in scene.entities}
    articulations = {item.entity_id: item for item in scene.articulations}
    links = {link.link_id: link for link in scene.links}
    joint_values: dict[tuple[str, str, str], float] = {}
    link_angles: dict[str, float] = {}
    entity_angles: dict[str, float] = {}
    for profile in profiles:
        entity = entities.get(profile.entity_id)
        if isinstance(profile, ObjectCaptureTolerance):
            if entity is None or entity.kind != "object":
                raise ValueError(f"planning_capture_tolerances object ownership is invalid: {profile.entity_id}")
            entity_angles[profile.entity_id] = profile.angular_rad
            for link_id in entity.link_ids:
                link = links.get(link_id)
                if link is None or link.entity_id != profile.entity_id:
                    raise ValueError("planning_capture_tolerances object link ownership is invalid")
                link_angles[link_id] = profile.angular_rad
            continue
        articulation = articulations.get(profile.entity_id)
        if entity is None or entity.kind != "robot" or articulation is None:
            raise ValueError(f"planning_capture_tolerances robot has no validated articulation: {profile.entity_id}")
        authored = {joint.authored_name: joint for joint in articulation.joints}
        if len(authored) != len(articulation.joints):
            raise ValueError("planning_capture_tolerances requires unique authored joint names")
        overrides = {name: (unit, value) for name, unit, value in profile.joints}
        for name, (unit, _) in overrides.items():
            if name not in authored:
                raise ValueError(f"planning_capture_tolerances unknown joint: {profile.entity_id}/{name}")
            if authored[name].position_unit != unit:
                raise ValueError(f"planning_capture_tolerances wrong position unit: {profile.entity_id}/{name}")
        angular_children = {}
        for joint in articulation.joints:
            value = overrides.get(
                joint.authored_name,
                (joint.position_unit, profile.linear_m if joint.position_unit == "m" else profile.angular_rad),
            )[1]
            joint_values[(profile.entity_id, joint.joint_id, joint.position_unit)] = value
            if joint.position_unit == "rad":
                angular_children[joint.child_link_id] = value
        # Resolve each owned descendant through the validated link graph. Root
        # poses and links with no revolute ancestor keep their original limit.
        for link_id in entity.link_ids:
            current = links.get(link_id)
            values = []
            seen = set()
            while current is not None and current.entity_id == profile.entity_id:
                if current.link_id in seen:
                    raise ValueError("planning_capture_tolerances link topology contains a cycle")
                seen.add(current.link_id)
                if current.link_id in angular_children:
                    values.append(angular_children[current.link_id])
                current = links.get(current.parent_link_id) if current.parent_link_id else None
            if values:
                link_angles[link_id] = max(values)

    frame_by_id = {frame.frame_id: frame for frame in frames.frames}
    frame_angles = {}
    frame_owners = {frame.frame_id: frame.owner_entity_id for frame in frames.frames}
    for frame in frames.frames:
        owner = frame.owner_entity_id
        if owner is not None and owner in entity_angles:
            frame_angles[frame.frame_id] = entity_angles[owner]
            continue
        current = frame
        seen = set()
        while current.owner_entity_id == frame.owner_entity_id and current.owner_entity_id is not None:
            if current.frame_id in seen:
                raise ValueError("planning_capture_tolerances frame topology contains a cycle")
            seen.add(current.frame_id)
            if current.owner_link_id is not None:
                link = links.get(current.owner_link_id)
                if link is not None and link.entity_id == frame.owner_entity_id and link.link_id in link_angles:
                    frame_angles[frame.frame_id] = link_angles[link.link_id]
                break
            parent = frame_by_id.get(current.parent_frame_id) if current.parent_frame_id else None
            if parent is None:
                break
            current = parent
    geometry_angles = {}
    for item in geometry.entries:
        if item.entity_id in entity_angles:
            geometry_angles[item.geometry_id] = entity_angles[item.entity_id]
            continue
        if item.link_id is not None:
            link = links.get(item.link_id)
            if link is not None and link.entity_id == item.entity_id and link.link_id in link_angles:
                geometry_angles[item.geometry_id] = link_angles[link.link_id]
        elif frame_owners.get(item.local_pose.frame_id) == item.entity_id:
            if item.local_pose.frame_id in frame_angles:
                geometry_angles[item.geometry_id] = frame_angles[item.local_pose.frame_id]
    return ResolvedCaptureTolerances(
        MappingProxyType(joint_values),
        MappingProxyType(link_angles),
        MappingProxyType(frame_angles),
        MappingProxyType(frame_owners),
        frozenset(frame.frame_id for frame in frames.frames if frame.kind is FrameKind.WORLD),
        MappingProxyType(geometry_angles),
        MappingProxyType(entity_angles),
    )
