"""Strict optional scene connector declaration, with no simulator dependency."""

import math
import re
from collections.abc import Mapping

PROPERTY_FIELDS = frozenset(
    {
        "stiffness_n_m",
        "damping_ns_m",
        "angular_stiffness_nm_rad",
        "angular_damping_nms_rad",
        "max_force_n",
        "max_torque_nm",
        "break_distance_m",
        "break_angle_rad",
        "admission_position_m",
        "admission_angle_rad",
    }
)


def _finite_number(value: object) -> float:
    if type(value) not in (int, float):
        raise ValueError("connection numbers must be int or float")
    try:
        result = float(value)
    except (OverflowError, ValueError) as error:
        raise ValueError("connection numbers must be finite") from error
    if not math.isfinite(result):
        raise ValueError("connection numbers must be finite")
    return result


def normalize_connections(raw: object, rigid_ids: set[str]) -> dict[str, object]:
    """Return canonical SI declarations; reject unsupported names and endpoints."""
    if not isinstance(raw, Mapping):
        raise ValueError("compliant_connections must be a mapping")
    result: dict[str, object] = {}
    children: set[str] = set()
    for name, value in sorted(raw.items(), key=lambda item: str(item[0])):
        if type(name) is not str or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,127}", name) is None:
            raise ValueError("invalid connection name")
        if not isinstance(value, Mapping) or set(value) != {"parent", "child", "rest_pose", "properties"}:
            raise ValueError(f"{name}: expected parent, child, rest_pose and properties")
        parent, child = value["parent"], value["child"]
        if (
            type(parent) is not str
            or type(child) is not str
            or parent not in rigid_ids
            or child not in rigid_ids
            or parent == child
            or child in children
        ):
            raise ValueError(f"{name}: endpoints must be distinct existing objects; children must be unique")
        pose = value["rest_pose"]
        if not isinstance(pose, Mapping) or set(pose) != {"xyz_m", "quat_xyzw"}:
            raise ValueError(f"{name}: rest_pose requires xyz_m and quat_xyzw")
        canonical_pose = {}
        for field, size in (("xyz_m", 3), ("quat_xyzw", 4)):
            numbers = pose[field]
            if type(numbers) not in (list, tuple) or len(numbers) != size:
                raise ValueError(f"{name}: invalid rest_pose.{field}")
            canonical_pose[field] = [_finite_number(x) for x in numbers]
        if abs(sum(x * x for x in canonical_pose["quat_xyzw"]) - 1.0) > 1e-6:
            raise ValueError(f"{name}: quaternion must be unit length")
        props = value["properties"]
        if not isinstance(props, Mapping) or set(props) != PROPERTY_FIELDS:
            raise ValueError(f"{name}: unexpected or missing connection properties")
        props = {key: _finite_number(props[key]) for key in sorted(props)}
        if any(x <= 0 for x in props.values()):
            raise ValueError(f"{name}: properties must be finite and positive")
        if (
            props["admission_position_m"] >= props["break_distance_m"]
            or props["admission_angle_rad"] >= props["break_angle_rad"]
            or props["break_angle_rad"] > math.pi
        ):
            raise ValueError(f"{name}: admission must be inside break envelope")
        result[name] = {
            "parent": parent,
            "child": child,
            "rest_pose": canonical_pose,
            "properties": {key: float(props[key]) for key in sorted(props)},
        }
        children.add(child)
    return result
