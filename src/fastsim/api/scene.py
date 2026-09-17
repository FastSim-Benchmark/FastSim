"""Portable read-only scene catalog and committed-state contracts.

The values in this module deliberately model an articulation as a generic
kinematic entity.  A refrigerator door, drawer, laptop hinge, robot, or any
other articulated asset uses the same descriptors; morphology is never
inferred from an entity or resource-group name.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, TypeVar, cast, runtime_checkable

from fastsim.api._safe_constructor import guard_value_constructor, install_module_dataclass_guards
from fastsim.config.uri import ComponentReference

SCENE_QUERY_SERVICE_KEY = "scene.query"
SCENE_QUERY_SERVICE_ID = "fastsim.scene.query@3"

SIMULATOR_EFFECTIVE_ENTITY_ID = "environment.__simulator_effective__"
SIMULATOR_EFFECTIVE_ENTITY_KIND = "environment"
SIMULATOR_EFFECTIVE_COMPONENT_IDENTITY = "scene://fastsim/simulator-effective"
SIMULATOR_EFFECTIVE_COMPONENT_VERSION = "1.0.0"

COORDINATE_HANDEDNESS = "right_handed"
LENGTH_UNIT = "m"
ANGLE_UNIT = "rad"
TIME_UNIT = "s"
QUATERNION_ORDER = "xyzw"

_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.!+_-]*$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_TEXT_LIMIT = 512
_MESSAGE_LIMIT = 4096
_QUERY_ITEM_LIMIT = 4096
_CATALOG_ITEM_LIMIT = 100_000
_MAX_COUNTER = 2**63 - 1
_QUATERNION_TOLERANCE = 1.0e-4
_ENUM_CONVERSION_FAILED = object()
_TYPE_INSPECTION_FAILED = object()
_TYPE_MRO_LIMIT = 256
_ItemT = TypeVar("_ItemT")


def _detach_bounded_text(value: object, label: str, *, byte_limit: int = _TEXT_LIMIT) -> str:
    if _actual_base(value, (str,)) is not str:
        raise TypeError(f"{label} must be a bounded non-empty string")
    text_value = cast(str, value)
    try:
        character_count = str.__len__(text_value)
    except Exception:
        character_count = byte_limit + 1
    if not 0 < character_count <= byte_limit:
        raise TypeError(f"{label} must be a bounded non-empty string") from None
    failed = False
    try:
        encoded = str.encode(text_value, "utf-8", "strict")
    except Exception:
        failed = True
        encoded = b""
    if failed or not 0 < bytes.__len__(encoded) <= byte_limit:
        raise ValueError(f"{label} must contain bounded valid portable Unicode") from None
    try:
        canonical = str.__str__(text_value)
    except Exception:
        canonical = None
    if type(canonical) is not str:
        raise TypeError(f"{label} cannot be detached safely") from None
    return canonical


def _text(value: object, label: str, *, identifier: bool = False) -> str:
    canonical = _detach_bounded_text(value, label)
    if "\x00" in canonical:
        raise ValueError(f"{label} must contain valid portable Unicode")
    if identifier and _IDENTIFIER.fullmatch(canonical) is None:
        raise ValueError(f"{label} must be a stable ASCII identifier")
    return canonical


def _component_identity(value: object) -> str:
    result = _text(value, "component identity")
    parse_failed = False
    try:
        reference = ComponentReference.parse(result)
    except Exception:
        parse_failed = True
        reference = None
    if (
        parse_failed
        or reference is None
        or reference.constraint is not None
        or reference.identity != result
        or reference.scheme in {"file", "http", "https"}
    ):
        raise ValueError("component identity must be a canonical component URI without a version selector") from None
    return result


def _actual_base(value: object, allowed_bases: tuple[type, ...]) -> object:
    """Classify by the real type MRO without consulting an instance's ``__class__``."""

    actual_type = type(value)
    # Exact built-ins cannot invoke subclass hooks. Preserve allowed-base order
    # (including an earlier object) and leave all subclasses on the real-MRO path.
    if actual_type is str or actual_type is int or actual_type is float:
        for allowed_base in allowed_bases:
            if allowed_base is object:
                break
            if actual_type is allowed_base:
                return allowed_base
    inspection_failed = False
    mro: list[type] = []
    try:
        candidate = type.mro(actual_type)
        if type(candidate) is not list or list.__len__(candidate) > _TYPE_MRO_LIMIT:
            inspection_failed = True
        else:
            mro = candidate
    except Exception:
        inspection_failed = True
    if inspection_failed:
        return _TYPE_INSPECTION_FAILED
    for allowed_base in allowed_bases:
        for index in range(list.__len__(mro)):
            if list.__getitem__(mro, index) is allowed_base:
                return allowed_base
    return None


def _canonical_enum(
    value: object,
    enum_type: type[StrEnum],
    error_message: str,
    *,
    error_type: type[ValueError] | type[TypeError] = ValueError,
) -> StrEnum:
    """Detach a string-like input before any enum hash or equality lookup."""

    canonical: object = _ENUM_CONVERSION_FAILED
    if _actual_base(value, (str,)) is str:
        text_value = cast(str, value)
        try:
            character_count = str.__len__(text_value)
        except Exception:
            character_count = _TEXT_LIMIT + 1
        if 0 < character_count <= _TEXT_LIMIT:
            try:
                encoded = str.encode(text_value, "utf-8", "strict")
            except Exception:
                encoded = b""
            if 0 < bytes.__len__(encoded) <= _TEXT_LIMIT:
                try:
                    canonical = str.__str__(text_value)
                except Exception:
                    canonical = _ENUM_CONVERSION_FAILED

    result: object = _ENUM_CONVERSION_FAILED
    if type(canonical) is str:
        try:
            result = enum_type(canonical)
        except Exception:
            result = _ENUM_CONVERSION_FAILED

    if type(result) is enum_type:
        return result
    raise error_type(error_message) from None


def _version(value: object) -> str:
    result = _text(value, "component version")
    if _VERSION.fullmatch(result) is None:
        raise ValueError("component version must be a stable version string")
    return result


def _sha256(value: object, label: str) -> str:
    canonical = _detach_bounded_text(value, label, byte_limit=64)
    if _SHA256.fullmatch(canonical) is None:
        raise TypeError(f"{label} must be a lowercase SHA-256 string")
    return canonical


def _finite_float(value: object, label: str, *, non_negative: bool = False) -> float:
    if type(value) not in (int, float):
        raise TypeError(f"{label} must be a finite number")
    try:
        result = float(cast(int | float, value))
    except (OverflowError, ValueError):
        raise ValueError(f"{label} must be a finite number") from None
    if not math.isfinite(result) or (non_negative and result < 0.0):
        qualifier = "finite and non-negative" if non_negative else "finite"
        raise ValueError(f"{label} must be {qualifier}")
    return 0.0 if result == 0.0 else result


def _finite_vector(value: object, size: int, label: str) -> tuple[float, ...]:
    if type(value) is not tuple or len(value) != size:
        raise TypeError(f"{label} must be an immutable {size}-element tuple")
    return tuple(_finite_float(item, f"{label}[{index}]") for index, item in enumerate(value))


def _canonical_unit(value: object, label: str, allowed: frozenset[str]) -> str:
    if _actual_base(value, (str,)) is not str:
        raise TypeError(f"{label} must be a string")
    text_value = cast(str, value)
    inspection_failed = False
    try:
        character_count = str.__len__(text_value)
    except Exception:
        character_count = _TEXT_LIMIT + 1
    if not 0 < character_count <= _TEXT_LIMIT:
        inspection_failed = True
        canonical = ""
    else:
        try:
            encoded = str.encode(text_value, "utf-8", "strict")
        except Exception:
            encoded = b""
        if not 0 < bytes.__len__(encoded) <= _TEXT_LIMIT:
            inspection_failed = True
            canonical = ""
        else:
            try:
                canonical = str.__str__(text_value)
            except Exception:
                inspection_failed = True
                canonical = ""
    if inspection_failed or type(canonical) is not str:
        raise TypeError(f"{label} cannot be inspected safely") from None
    if canonical not in allowed:
        choices = ", ".join(sorted(allowed))
        raise ValueError(f"{label} must be one of: {choices}")
    return canonical


def _reject_parent_cycles(parent_by_child: dict[str, str], label: str) -> None:
    """Reject cycles composed entirely of the supplied, bounded child IDs."""

    complete = frozenset(parent_by_child)
    finished: set[str] = set()
    for start in sorted(complete):
        if start in finished:
            continue
        trail: list[str] = []
        positions: dict[str, int] = {}
        current = start
        while current in complete and current not in finished:
            if current in positions:
                raise ValueError(f"{label} must not contain a parent cycle")
            positions[current] = len(trail)
            trail.append(current)
            current = parent_by_child[current]
        finished.update(trail)


def _canonical_identifiers(
    value: object,
    label: str,
    *,
    limit: int = _CATALOG_ITEM_LIMIT,
    allow_empty: bool = True,
) -> tuple[str, ...]:
    if type(value) is not tuple or len(value) > limit or (not allow_empty and not value):
        qualifier = "non-empty " if not allow_empty else ""
        raise TypeError(f"{label} must be a bounded {qualifier}immutable tuple")
    result = tuple(_text(item, f"{label} item", identifier=True) for item in value)
    if len(set(result)) != len(result):
        raise ValueError(f"{label} must not contain duplicates")
    if result != tuple(sorted(result)):
        raise ValueError(f"{label} must use deterministic identifier order")
    return result


def _ordered_identifiers(value: object, label: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if type(value) is not tuple or len(value) > _CATALOG_ITEM_LIMIT or (not allow_empty and not value):
        qualifier = "non-empty " if not allow_empty else ""
        raise TypeError(f"{label} must be a bounded {qualifier}immutable tuple")
    result = tuple(_text(item, f"{label} item", identifier=True) for item in value)
    if len(set(result)) != len(result):
        raise ValueError(f"{label} must not contain duplicates")
    return result


def _typed_tuple(
    value: object,
    item_type: type[_ItemT],
    label: str,
    *,
    limit: int = _CATALOG_ITEM_LIMIT,
) -> tuple[_ItemT, ...]:
    if type(value) is not tuple or len(value) > limit or any(type(item) is not item_type for item in value):
        raise TypeError(f"{label} must be a bounded immutable tuple of {item_type.__name__}")
    return cast(tuple[_ItemT, ...], value)


def _positive_int(value: object, label: str, *, allow_zero: bool = False) -> int:
    if type(value) is not int or value < (0 if allow_zero else 1) or value > _MAX_COUNTER:
        qualifier = "non-negative" if allow_zero else "positive"
        raise TypeError(f"{label} must be a bounded {qualifier} exact integer")
    return value


def _error_message(value: object, label: str) -> str:
    canonical = _detach_bounded_text(value, label, byte_limit=_MESSAGE_LIMIT)
    if "\x00" in canonical:
        raise ValueError(f"{label} must contain valid portable Unicode without NUL")
    return canonical


def _validate_dynamic_envelope(
    *,
    run_id: object,
    generation: object,
    sim_tick: object,
    sim_time_s: object,
    sequence: object,
    captured_monotonic_ns: object,
) -> tuple[str, int, int, float, int, int]:
    return (
        _text(run_id, "dynamic snapshot run_id"),
        _positive_int(generation, "dynamic snapshot generation"),
        _positive_int(sim_tick, "dynamic snapshot sim_tick", allow_zero=True),
        _finite_float(sim_time_s, "dynamic snapshot sim_time_s", non_negative=True),
        _positive_int(sequence, "dynamic snapshot sequence"),
        _positive_int(captured_monotonic_ns, "dynamic snapshot captured_monotonic_ns"),
    )


@dataclass(frozen=True, slots=True)
class Pose:
    """One right-handed SI pose expressed in the explicitly named frame."""

    frame_id: str
    xyz_m: tuple[float, float, float]
    quat_xyzw: tuple[float, float, float, float]

    def __post_init__(self) -> None:
        frame_id = _text(self.frame_id, "pose frame_id", identifier=True)
        xyz = _finite_vector(self.xyz_m, 3, "pose xyz_m")
        quat = _finite_vector(self.quat_xyzw, 4, "pose quat_xyzw")
        norm = math.sqrt(sum(component * component for component in quat))
        if norm <= 1.0e-12 or abs(norm - 1.0) > _QUATERNION_TOLERANCE:
            raise ValueError("pose quat_xyzw must be a unit quaternion within 1e-4")
        normalized = tuple(component / norm for component in quat)
        sign = 1.0
        if normalized[3] < 0.0:
            sign = -1.0
        elif normalized[3] == 0.0:
            first_nonzero = next((component for component in normalized[:3] if component != 0.0), 0.0)
            if first_nonzero < 0.0:
                sign = -1.0
        quat = tuple(0.0 if component * sign == 0.0 else component * sign for component in normalized)
        object.__setattr__(self, "frame_id", frame_id)
        object.__setattr__(self, "xyz_m", xyz)
        object.__setattr__(self, "quat_xyzw", quat)


@dataclass(frozen=True, slots=True)
class Twist:
    """Linear and angular velocity expressed in one explicitly named frame."""

    frame_id: str
    linear_m_s: tuple[float, float, float]
    angular_rad_s: tuple[float, float, float]

    def __post_init__(self) -> None:
        object.__setattr__(self, "frame_id", _text(self.frame_id, "twist frame_id", identifier=True))
        object.__setattr__(self, "linear_m_s", _finite_vector(self.linear_m_s, 3, "twist linear_m_s"))
        object.__setattr__(self, "angular_rad_s", _finite_vector(self.angular_rad_s, 3, "twist angular_rad_s"))


@dataclass(frozen=True, slots=True)
class EntityDescriptor:
    """Path-free static facts for one compiled scene entity."""

    entity_id: str
    authored_name: str
    kind: str
    enabled: bool
    component_identity: str
    component_version: str
    link_ids: tuple[str, ...] = ()
    frame_ids: tuple[str, ...] = ()
    geometry_ids: tuple[str, ...] = ()
    control_resource_groups: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "entity_id", _text(self.entity_id, "entity ID", identifier=True))
        object.__setattr__(self, "authored_name", _text(self.authored_name, "entity authored_name"))
        object.__setattr__(self, "kind", _text(self.kind, "entity kind", identifier=True))
        if type(self.enabled) is not bool:
            raise TypeError("entity enabled must be an exact boolean")
        object.__setattr__(self, "component_identity", _component_identity(self.component_identity))
        object.__setattr__(self, "component_version", _version(self.component_version))
        for field_name in (
            "link_ids",
            "frame_ids",
            "geometry_ids",
            "control_resource_groups",
        ):
            object.__setattr__(
                self,
                field_name,
                _canonical_identifiers(getattr(self, field_name), f"entity {field_name}"),
            )
        is_reserved_id = self.entity_id == SIMULATOR_EFFECTIVE_ENTITY_ID
        is_reserved_component = self.component_identity == SIMULATOR_EFFECTIVE_COMPONENT_IDENTITY
        if is_reserved_id != is_reserved_component:
            raise ValueError("the simulator-effective entity ID and component identity are reserved as one pair")
        if is_reserved_id and (
            self.kind != SIMULATOR_EFFECTIVE_ENTITY_KIND
            or self.component_version != SIMULATOR_EFFECTIVE_COMPONENT_VERSION
            or not self.enabled
            or self.link_ids
            or len(self.frame_ids) != 1
            or not self.geometry_ids
            or self.control_resource_groups
        ):
            raise ValueError("the simulator-effective entity must use its exact system-owned descriptor shape")


@dataclass(frozen=True, slots=True)
class LinkDescriptor:
    """Backend-neutral relationship facts for one articulation or rigid link."""

    link_id: str
    entity_id: str
    authored_name: str
    frame_id: str
    parent_link_id: str | None = None
    geometry_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for field_name in ("link_id", "entity_id", "frame_id"):
            object.__setattr__(self, field_name, _text(getattr(self, field_name), field_name, identifier=True))
        object.__setattr__(self, "authored_name", _text(self.authored_name, "link authored_name"))
        if self.parent_link_id is not None:
            object.__setattr__(
                self,
                "parent_link_id",
                _text(self.parent_link_id, "parent_link_id", identifier=True),
            )
            if self.parent_link_id == self.link_id:
                raise ValueError("a link cannot be its own parent")
        object.__setattr__(
            self,
            "geometry_ids",
            _canonical_identifiers(self.geometry_ids, "link geometry_ids"),
        )


@dataclass(frozen=True, slots=True)
class JointDescriptor:
    """One physical scalar articulation axis in declared execution order."""

    joint_id: str
    authored_name: str
    parent_link_id: str
    child_link_id: str
    joint_type: str
    axis_frame_id: str
    axis_xyz: tuple[float, float, float]
    position_unit: str
    lower: float | None
    upper: float | None
    max_velocity: float | None = None
    max_effort: float | None = None

    def __post_init__(self) -> None:
        for field_name in (
            "joint_id",
            "parent_link_id",
            "child_link_id",
            "joint_type",
            "axis_frame_id",
        ):
            object.__setattr__(self, field_name, _text(getattr(self, field_name), field_name, identifier=True))
        if self.parent_link_id == self.child_link_id:
            raise ValueError("joint parent and child links must differ")
        object.__setattr__(self, "authored_name", _text(self.authored_name, "joint authored_name"))
        axis = _finite_vector(self.axis_xyz, 3, "joint axis_xyz")
        axis_norm = math.sqrt(sum(component * component for component in axis))
        if axis_norm <= 1.0e-12 or abs(axis_norm - 1.0) > _QUATERNION_TOLERANCE:
            raise ValueError("joint axis_xyz must be a unit vector within 1e-4")
        object.__setattr__(self, "axis_xyz", axis)
        object.__setattr__(
            self,
            "position_unit",
            _canonical_unit(self.position_unit, "joint position_unit", frozenset({"m", "rad"})),
        )
        if (self.lower is None) != (self.upper is None):
            raise ValueError("joint position limits must either both be present or both be absent")
        if self.lower is not None:
            lower = _finite_float(self.lower, "joint lower limit")
            upper = _finite_float(self.upper, "joint upper limit")
            if lower > upper:
                raise ValueError("joint lower limit must not exceed upper limit")
            object.__setattr__(self, "lower", lower)
            object.__setattr__(self, "upper", upper)
        for field_name in ("max_velocity", "max_effort"):
            value = getattr(self, field_name)
            if value is not None:
                canonical = _finite_float(value, f"joint {field_name}")
                if canonical <= 0.0:
                    raise ValueError(f"joint {field_name} must be positive when present")
                object.__setattr__(self, field_name, canonical)


@dataclass(frozen=True, slots=True)
class ArticulationDescriptor:
    """Ordered physical joint facts for any articulation, robot or otherwise."""

    entity_id: str
    joints: tuple[JointDescriptor, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "entity_id", _text(self.entity_id, "articulation entity_id", identifier=True))
        joints = _typed_tuple(self.joints, JointDescriptor, "articulation joints")
        if not joints:
            raise ValueError("articulation joints must not be empty")
        if len({joint.joint_id for joint in joints}) != len(joints):
            raise ValueError("articulation joint IDs must be unique")
        child_link_ids = tuple(joint.child_link_id for joint in joints)
        if len(set(child_link_ids)) != len(child_link_ids):
            raise ValueError("articulation joints must have unique child links")
        _reject_parent_cycles(
            {joint.child_link_id: joint.parent_link_id for joint in joints},
            "articulation joint graph",
        )

    @property
    def joint_ids(self) -> tuple[str, ...]:
        """Physical axis IDs in provider-declared order, never name-inferred."""

        return tuple(joint.joint_id for joint in self.joints)

    @property
    def joint_names(self) -> tuple[str, ...]:
        """Authored physical joint names in provider-declared order."""

        return tuple(joint.authored_name for joint in self.joints)


@dataclass(frozen=True, slots=True)
class PointClosureDescriptor:
    """Tree-external point constraint; anchors use scale-free link frames in metres.

    Coupled scalar joints must remain at captured positions in tree-only planning.
    This descriptor advertises constraint facts, not a closed-loop solver.
    """

    closure_id: str
    entity_id: str
    authored_name: str
    link_a_id: str
    link_b_id: str
    anchor_a_m: tuple[float, float, float]
    anchor_b_m: tuple[float, float, float]
    constraint_sha256: str
    coupled_joint_ids: tuple[str, ...]
    content_sha256: str = ""

    def __post_init__(self) -> None:
        for name in ("closure_id", "entity_id", "link_a_id", "link_b_id"):
            object.__setattr__(self, name, _text(getattr(self, name), name, identifier=True))
        object.__setattr__(self, "authored_name", _text(self.authored_name, "closure authored_name"))
        if self.link_a_id == self.link_b_id:
            raise ValueError("point closure endpoints must differ")
        for name in ("anchor_a_m", "anchor_b_m"):
            object.__setattr__(self, name, _finite_vector(getattr(self, name), 3, name))
        object.__setattr__(self, "constraint_sha256", _sha256(self.constraint_sha256, "constraint_sha256"))
        object.__setattr__(self, "coupled_joint_ids", _canonical_identifiers(self.coupled_joint_ids, "coupled joints"))
        payload = {name: getattr(self, name) for name in (
            "closure_id", "entity_id", "authored_name", "link_a_id", "link_b_id",
            "anchor_a_m", "anchor_b_m", "constraint_sha256", "coupled_joint_ids",
        )}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                           ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()
        if type(self.content_sha256) is not str:
            raise TypeError("closure content_sha256 must be text")
        if self.content_sha256 and _sha256(self.content_sha256, "closure content_sha256") != digest:
            raise ValueError("point closure content digest differs from its facts")
        object.__setattr__(self, "content_sha256", digest)


def _validate_point_closures(
    closures: tuple[PointClosureDescriptor, ...],
    entities: tuple[EntityDescriptor, ...],
    links: tuple[LinkDescriptor, ...],
    articulations: tuple[ArticulationDescriptor, ...],
) -> None:
    _require_sorted_unique(closures, "closure_id", "point closures")
    if not closures:
        return
    entity_ids = {item.entity_id for item in entities}
    link_by_id = {item.link_id: item for item in links}
    joint_by_child = {
        joint.child_link_id: joint for articulation in articulations for joint in articulation.joints
    }
    for closure in closures:
        if closure.entity_id not in entity_ids or any(
            link_id not in link_by_id or link_by_id[link_id].entity_id != closure.entity_id
            for link_id in (closure.link_a_id, closure.link_b_id)
        ):
            raise ValueError("point closure endpoints must belong to its known entity")
        def ancestors(link_id: str | None) -> dict[str, frozenset[str]]:
            result: dict[str, frozenset[str]] = {}
            path: set[str] = set()
            while link_id is not None:
                result[link_id] = frozenset(path)
                joint = joint_by_child.get(link_id)
                if joint is not None and joint.joint_type != "fixed":
                    path.add(joint.joint_id)
                link_id = link_by_id[link_id].parent_link_id
            return result
        left = ancestors(closure.link_a_id)
        right = ancestors(closure.link_b_id)
        common = next((link_id for link_id in right if link_id in left), None)
        if common is None:
            raise ValueError("point closure endpoints must share a joint tree")
        expected = tuple(sorted(left[common] | right[common]))
        if closure.coupled_joint_ids != expected:
            raise ValueError("point closure coupled joints must exactly match its non-fixed tree path")


@dataclass(frozen=True, slots=True)
class SceneQuery:
    """A bounded, deterministic intersection filter for scene reads."""

    entity_ids: tuple[str, ...] = ()
    link_ids: tuple[str, ...] = ()
    kinds: tuple[str, ...] = ()
    enabled: bool | None = None

    def __post_init__(self) -> None:
        for field_name in ("entity_ids", "link_ids", "kinds"):
            object.__setattr__(
                self,
                field_name,
                _canonical_identifiers(
                    getattr(self, field_name),
                    f"scene query {field_name}",
                    limit=_QUERY_ITEM_LIMIT,
                ),
            )
        if self.enabled is not None and type(self.enabled) is not bool:
            raise TypeError("scene query enabled must be an exact boolean or None")


@dataclass(frozen=True, slots=True)
class SceneCatalogSnapshot:
    """Immutable deterministic static scene projection for one generation."""

    run_id: str
    plan_digest: str
    generation: int
    catalog_revision: int
    content_sha256: str
    entities: tuple[EntityDescriptor, ...]
    links: tuple[LinkDescriptor, ...]
    articulations: tuple[ArticulationDescriptor, ...]
    point_closures: tuple[PointClosureDescriptor, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _text(self.run_id, "scene catalog run_id"))
        object.__setattr__(self, "plan_digest", _sha256(self.plan_digest, "scene catalog plan_digest"))
        object.__setattr__(self, "generation", _positive_int(self.generation, "scene catalog generation"))
        object.__setattr__(
            self,
            "catalog_revision",
            _positive_int(self.catalog_revision, "scene catalog revision"),
        )
        object.__setattr__(
            self,
            "content_sha256",
            _sha256(self.content_sha256, "scene catalog content_sha256"),
        )
        entities = _typed_tuple(self.entities, EntityDescriptor, "scene catalog entities")
        links = _typed_tuple(self.links, LinkDescriptor, "scene catalog links")
        articulations = _typed_tuple(
            self.articulations,
            ArticulationDescriptor,
            "scene catalog articulations",
        )
        _require_sorted_unique(entities, "entity_id", "scene catalog entities")
        _require_sorted_unique(links, "link_id", "scene catalog links")
        _require_sorted_unique(articulations, "entity_id", "scene catalog articulations")
        _validate_unique_relationship_owners(entities, "scene catalog")
        _validate_link_parent_graph(links, "scene catalog link graph")
        _validate_link_parent_ownership(links, "scene catalog")
        _validate_unique_link_relationship_owners(links, "scene catalog")
        entity_by_id = {entity.entity_id: entity for entity in entities}
        link_by_id = {link.link_id: link for link in links}
        entity_link_ids = {entity.entity_id: frozenset(entity.link_ids) for entity in entities}
        entity_frame_ids = {entity.entity_id: frozenset(entity.frame_ids) for entity in entities}
        entity_geometry_ids = {entity.entity_id: frozenset(entity.geometry_ids) for entity in entities}
        for link in links:
            if link.entity_id not in entity_by_id:
                raise ValueError("scene catalog link references an unknown entity")
            owner = entity_by_id[link.entity_id]
            owner_link_ids = entity_link_ids[owner.entity_id]
            if link.parent_link_id is not None:
                if link.parent_link_id not in owner_link_ids:
                    raise ValueError("scene catalog link parent is not declared by its entity")
                parent = link_by_id.get(link.parent_link_id)
                if parent is not None and parent.entity_id != link.entity_id:
                    raise ValueError("scene catalog link parent must belong to the same entity")
            if link.link_id not in owner_link_ids:
                raise ValueError("scene catalog returned link is not declared by its entity")
            if link.frame_id not in entity_frame_ids[owner.entity_id]:
                raise ValueError("scene catalog link frame is not declared by its entity")
            if any(geometry_id not in entity_geometry_ids[owner.entity_id] for geometry_id in link.geometry_ids):
                raise ValueError("scene catalog link geometry IDs must be declared by its entity")
        for articulation in articulations:
            if articulation.entity_id not in entity_by_id:
                raise ValueError("scene catalog articulation references an unknown entity")
            owner = entity_by_id[articulation.entity_id]
            available_links = entity_link_ids[owner.entity_id]
            available_frames = entity_frame_ids[owner.entity_id]
            for joint in articulation.joints:
                if joint.parent_link_id not in available_links or joint.child_link_id not in available_links:
                    raise ValueError("scene catalog articulation joint references an unknown entity link")
                parent = link_by_id.get(joint.parent_link_id)
                child = link_by_id.get(joint.child_link_id)
                if parent is None or child is None:
                    raise ValueError("scene catalog articulation joint links must close to LinkDescriptor values")
                if parent.entity_id != articulation.entity_id or child.entity_id != articulation.entity_id:
                    raise ValueError("scene catalog articulation joint links must belong to its entity")
                if joint.axis_frame_id not in available_frames:
                    raise ValueError("scene catalog articulation joint axis frame is not declared by its entity")
        declared_link_count = sum(len(link_ids) for link_ids in entity_link_ids.values())
        if len(link_by_id) != declared_link_count or any(
            link_id not in link_by_id for link_ids in entity_link_ids.values() for link_id in link_ids
        ):
            raise ValueError("scene catalog links must exactly close all entity link declarations")
        # These exact membership indexes are validation-local and can be released before articulation checks.
        del entity_frame_ids, entity_geometry_ids, entity_link_ids
        _validate_articulation_set(articulations, links, "scene catalog")
        closures = _typed_tuple(self.point_closures, PointClosureDescriptor, "scene catalog point closures")
        _validate_point_closures(closures, entities, links, articulations)


def _require_sorted_unique(values: tuple[object, ...], attribute: str, label: str) -> None:
    keys = tuple(getattr(value, attribute) for value in values)
    if len(set(keys)) != len(keys):
        raise ValueError(f"{label} must use unique identifiers")
    if keys != tuple(sorted(keys)):
        raise ValueError(f"{label} must use deterministic identifier order")


def _validate_unique_relationship_owners(entities: tuple[EntityDescriptor, ...], label: str) -> None:
    for field_name in ("link_ids", "frame_ids", "geometry_ids"):
        owner_by_id: dict[str, str] = {}
        for entity in entities:
            for relationship_id in getattr(entity, field_name):
                previous_owner = owner_by_id.get(relationship_id)
                if previous_owner is not None:
                    raise ValueError(f"{label} {field_name} ID {relationship_id!r} has multiple entity owners")
                owner_by_id[relationship_id] = entity.entity_id


def _validate_link_parent_graph(links: tuple[LinkDescriptor, ...], label: str) -> None:
    returned_ids = frozenset(link.link_id for link in links)
    _reject_parent_cycles(
        {
            link.link_id: link.parent_link_id
            for link in links
            if link.parent_link_id is not None and link.parent_link_id in returned_ids
        },
        label,
    )


def _validate_link_parent_ownership(links: tuple[LinkDescriptor, ...], label: str) -> None:
    link_by_id = {link.link_id: link for link in links}
    for link in links:
        if link.parent_link_id is None:
            continue
        parent = link_by_id.get(link.parent_link_id)
        if parent is not None and parent.entity_id != link.entity_id:
            raise ValueError(f"{label} co-present parent and child links must belong to the same entity")


def _validate_unique_link_relationship_owners(links: tuple[LinkDescriptor, ...], label: str) -> None:
    frame_owner_by_id: dict[str, str] = {}
    geometry_owner_by_id: dict[str, str] = {}
    for link in links:
        previous_frame_owner = frame_owner_by_id.get(link.frame_id)
        if previous_frame_owner is not None:
            raise ValueError(f"{label} frame ID {link.frame_id!r} has multiple link owners")
        frame_owner_by_id[link.frame_id] = link.link_id
        for geometry_id in link.geometry_ids:
            previous_geometry_owner = geometry_owner_by_id.get(geometry_id)
            if previous_geometry_owner is not None:
                raise ValueError(f"{label} geometry ID {geometry_id!r} has multiple link owners")
            geometry_owner_by_id[geometry_id] = link.link_id


def _validate_articulation_set(
    articulations: tuple[ArticulationDescriptor, ...],
    links: tuple[LinkDescriptor, ...],
    label: str,
) -> None:
    joint_owner_by_id: dict[str, str] = {}
    link_by_id = {link.link_id: link for link in links}
    for articulation in articulations:
        for joint in articulation.joints:
            previous_owner = joint_owner_by_id.get(joint.joint_id)
            if previous_owner is not None:
                raise ValueError(f"{label} joint ID {joint.joint_id!r} has multiple articulation owners")
            joint_owner_by_id[joint.joint_id] = articulation.entity_id
            parent = link_by_id.get(joint.parent_link_id)
            child = link_by_id.get(joint.child_link_id)
            if parent is not None and parent.entity_id != articulation.entity_id:
                raise ValueError(f"{label} joint parent link belongs to a different entity")
            if child is not None and child.entity_id != articulation.entity_id:
                raise ValueError(f"{label} joint child link belongs to a different entity")
            if child is not None and child.parent_link_id != joint.parent_link_id:
                raise ValueError(f"{label} joint parent contradicts the child LinkDescriptor parent")


def _validate_articulation_state_set(states: tuple[ArticulationState, ...], label: str) -> None:
    owner_by_joint_id: dict[str, str] = {}
    for state in states:
        for joint_id in state.joint_ids:
            previous_owner = owner_by_joint_id.get(joint_id)
            if previous_owner is not None:
                raise ValueError(f"{label} joint ID {joint_id!r} has multiple articulation owners")
            owner_by_joint_id[joint_id] = state.entity_id


def _require_disjoint_ids(added_ids: tuple[str, ...], removed_ids: tuple[str, ...], label: str) -> None:
    if not set(added_ids).isdisjoint(removed_ids):
        raise ValueError(f"{label} add and remove IDs must be disjoint")


def _validate_co_present_entity_declarations(
    entities: tuple[EntityDescriptor, ...],
    links: tuple[LinkDescriptor, ...],
    articulations: tuple[ArticulationDescriptor, ...],
    label: str,
) -> None:
    entity_by_id = {entity.entity_id: entity for entity in entities}
    link_owner_by_id = {item: entity.entity_id for entity in entities for item in entity.link_ids}
    frame_owner_by_id = {item: entity.entity_id for entity in entities for item in entity.frame_ids}
    geometry_owner_by_id = {item: entity.entity_id for entity in entities for item in entity.geometry_ids}
    for link in links:
        declared_link_owner = link_owner_by_id.get(link.link_id)
        if declared_link_owner is not None and declared_link_owner != link.entity_id:
            raise ValueError(f"{label} link ID is declared by a different co-present entity")
        declared_frame_owner = frame_owner_by_id.get(link.frame_id)
        if declared_frame_owner is not None and declared_frame_owner != link.entity_id:
            raise ValueError(f"{label} link frame is declared by a different co-present entity")
        if link.parent_link_id is not None:
            declared_parent_owner = link_owner_by_id.get(link.parent_link_id)
            if declared_parent_owner is not None and declared_parent_owner != link.entity_id:
                raise ValueError(f"{label} link parent is declared by a different co-present entity")
        for geometry_id in link.geometry_ids:
            declared_geometry_owner = geometry_owner_by_id.get(geometry_id)
            if declared_geometry_owner is not None and declared_geometry_owner != link.entity_id:
                raise ValueError(f"{label} link geometry is declared by a different co-present entity")
        owner = entity_by_id.get(link.entity_id)
        if owner is None:
            continue
        if link.link_id not in owner.link_ids:
            raise ValueError(f"{label} returned link is not declared by its co-present entity")
        if link.parent_link_id is not None and link.parent_link_id not in owner.link_ids:
            raise ValueError(f"{label} link parent is not declared by its co-present entity")
        if link.frame_id not in owner.frame_ids:
            raise ValueError(f"{label} link frame is not declared by its co-present entity")
        if not set(link.geometry_ids).issubset(owner.geometry_ids):
            raise ValueError(f"{label} link geometry IDs are not declared by its co-present entity")
    for articulation in articulations:
        owner = entity_by_id.get(articulation.entity_id)
        if owner is None:
            continue
        available_links = set(owner.link_ids)
        for joint in articulation.joints:
            if joint.parent_link_id not in available_links or joint.child_link_id not in available_links:
                raise ValueError(f"{label} articulation joint references an undeclared co-present entity link")
            if joint.axis_frame_id not in owner.frame_ids:
                raise ValueError(f"{label} articulation joint axis frame is not declared by its co-present entity")
    for articulation in articulations:
        for joint in articulation.joints:
            for link_id in (joint.parent_link_id, joint.child_link_id):
                declared_owner = link_owner_by_id.get(link_id)
                if declared_owner is not None and declared_owner != articulation.entity_id:
                    raise ValueError(f"{label} articulation link is declared by a different co-present entity")
            declared_frame_owner = frame_owner_by_id.get(joint.axis_frame_id)
            if declared_frame_owner is not None and declared_frame_owner != articulation.entity_id:
                raise ValueError(f"{label} joint axis frame is declared by a different co-present entity")


def _validate_scene_delta_resulting_closure(
    *,
    added_entities: tuple[EntityDescriptor, ...],
    removed_entity_ids: tuple[str, ...],
    added_links: tuple[LinkDescriptor, ...],
    removed_link_ids: tuple[str, ...],
    added_articulations: tuple[ArticulationDescriptor, ...],
    removed_articulation_entity_ids: tuple[str, ...],
    entity_states: tuple[EntityState, ...],
    link_states: tuple[LinkState, ...],
    articulation_states: tuple[ArticulationState, ...],
    attachments: tuple[AttachmentState, ...],
) -> None:
    removed_entities = frozenset(removed_entity_ids)
    removed_links = frozenset(removed_link_ids)
    removed_articulations = frozenset(removed_articulation_entity_ids)

    for entity in added_entities:
        if not removed_links.isdisjoint(entity.link_ids):
            raise ValueError("scene delta added entity must not declare a removed link")
        if entity.entity_id in removed_articulations:
            raise ValueError("scene delta added entity cannot have its articulation removed")

    added_link_by_id = {link.link_id: link for link in added_links}
    for link in added_links:
        if link.entity_id in removed_entities:
            raise ValueError("scene delta added link cannot reference a removed entity owner")
        if link.parent_link_id is not None and link.parent_link_id in removed_links:
            raise ValueError("scene delta added link cannot reference a removed parent link")

    for articulation in added_articulations:
        if articulation.entity_id in removed_entities:
            raise ValueError("scene delta added articulation cannot reference a removed entity owner")
        for joint in articulation.joints:
            if joint.parent_link_id in removed_links:
                raise ValueError("scene delta added articulation cannot reference a removed parent link")
            if joint.child_link_id in removed_links:
                raise ValueError("scene delta added articulation cannot reference a removed child link")
            for link_id in (joint.parent_link_id, joint.child_link_id):
                referenced_link = added_link_by_id.get(link_id)
                if referenced_link is not None and referenced_link.entity_id != articulation.entity_id:
                    raise ValueError("scene delta articulation joint link belongs to a different co-present entity")

    for entity_state in entity_states:
        if entity_state.entity_id in removed_entities:
            raise ValueError("scene delta entity state cannot reference a removed entity")
    for link_state in link_states:
        if link_state.link_id in removed_links:
            raise ValueError("scene delta link state cannot reference a removed link")
    for articulation_state in articulation_states:
        if articulation_state.entity_id in removed_entities or articulation_state.entity_id in removed_articulations:
            raise ValueError("scene delta articulation state cannot reference a removed owner")
    for attachment in attachments:
        if attachment.parent_entity_id in removed_entities or attachment.child_entity_id in removed_entities:
            raise ValueError("scene delta attachment cannot reference a removed entity")
        if (attachment.parent_link_id is not None and attachment.parent_link_id in removed_links) or (
            attachment.child_link_id is not None and attachment.child_link_id in removed_links
        ):
            raise ValueError("scene delta attachment cannot reference a removed link")
        if attachment.parent_link_id is not None:
            parent = added_link_by_id.get(attachment.parent_link_id)
            if parent is not None and parent.entity_id != attachment.parent_entity_id:
                raise ValueError("scene delta attachment parent link belongs to a different co-present entity")
        if attachment.child_link_id is not None:
            child = added_link_by_id.get(attachment.child_link_id)
            if child is not None and child.entity_id != attachment.child_entity_id:
                raise ValueError("scene delta attachment child link belongs to a different co-present entity")


@dataclass(frozen=True, slots=True)
class EntityState:
    """Dynamic state of the entity asset-root frame.

    ``pose`` is the imported asset/model root pose. For USD backends this is
    the spawned entity Prim pose; articulation root-link poses are exposed only
    through :class:`LinkState`.
    """

    entity_id: str
    pose: Pose
    twist: Twist

    def __post_init__(self) -> None:
        object.__setattr__(self, "entity_id", _text(self.entity_id, "entity state ID", identifier=True))
        if type(self.pose) is not Pose or type(self.twist) is not Twist:
            raise TypeError("entity state requires exact Pose and Twist values")
        if self.pose.frame_id != self.twist.frame_id:
            raise ValueError("entity pose and twist must use the same explicit frame")


@dataclass(frozen=True, slots=True)
class LinkState:
    link_id: str
    pose: Pose
    twist: Twist

    def __post_init__(self) -> None:
        object.__setattr__(self, "link_id", _text(self.link_id, "link state ID", identifier=True))
        if type(self.pose) is not Pose or type(self.twist) is not Twist:
            raise TypeError("link state requires exact Pose and Twist values")
        if self.pose.frame_id != self.twist.frame_id:
            raise ValueError("link pose and twist must use the same explicit frame")


@dataclass(frozen=True, slots=True)
class ArticulationState:
    """Compact physical joint state in the descriptor's declared axis order."""

    entity_id: str
    joint_ids: tuple[str, ...]
    positions: tuple[float, ...]
    velocities: tuple[float, ...]
    position_units: tuple[str, ...]
    velocity_units: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "entity_id", _text(self.entity_id, "articulation state entity_id", identifier=True))
        joint_ids = _ordered_identifiers(self.joint_ids, "articulation state joint_ids")
        positions = _finite_vector(self.positions, len(joint_ids), "articulation state positions")
        velocities = _finite_vector(self.velocities, len(joint_ids), "articulation state velocities")
        if type(self.position_units) is not tuple or type(self.velocity_units) is not tuple:
            raise TypeError("articulation state units must be immutable tuples")
        position_units = tuple(
            _canonical_unit(unit, "articulation state position unit", frozenset({"m", "rad"}))
            for unit in self.position_units
        )
        velocity_units = tuple(
            _canonical_unit(unit, "articulation state velocity unit", frozenset({"m/s", "rad/s"}))
            for unit in self.velocity_units
        )
        if len(position_units) != len(joint_ids):
            raise ValueError("articulation state position_units must align and use SI 'm' or 'rad'")
        expected_velocity = tuple("m/s" if unit == "m" else "rad/s" for unit in position_units)
        if velocity_units != expected_velocity:
            raise ValueError("articulation state velocity_units must align with position_units")
        object.__setattr__(self, "joint_ids", joint_ids)
        object.__setattr__(self, "positions", positions)
        object.__setattr__(self, "velocities", velocities)
        object.__setattr__(self, "position_units", position_units)
        object.__setattr__(self, "velocity_units", velocity_units)


@dataclass(frozen=True, slots=True)
class AttachmentState:
    """One portable attachment relationship without a native constraint handle."""

    attachment_id: str
    parent_entity_id: str
    child_entity_id: str
    parent_frame_id: str
    child_frame_id: str
    parent_T_child: Pose
    geometry_ids: tuple[str, ...]
    parent_link_id: str | None = None
    child_link_id: str | None = None

    def __post_init__(self) -> None:
        for field_name in (
            "attachment_id",
            "parent_entity_id",
            "child_entity_id",
            "parent_frame_id",
            "child_frame_id",
        ):
            object.__setattr__(self, field_name, _text(getattr(self, field_name), field_name, identifier=True))
        for field_name in ("parent_link_id", "child_link_id"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _text(value, field_name, identifier=True))
        if type(self.parent_T_child) is not Pose:
            raise TypeError("attachment parent_T_child must be an exact Pose")
        if self.parent_entity_id == self.child_entity_id:
            raise ValueError("an attachment must connect two different entities")
        if self.parent_T_child.frame_id != self.parent_frame_id:
            raise ValueError("attachment parent_T_child must be expressed in parent_frame_id")
        if self.parent_frame_id == self.child_frame_id and (
            self.parent_T_child.xyz_m != (0.0, 0.0, 0.0) or self.parent_T_child.quat_xyzw != (0.0, 0.0, 0.0, 1.0)
        ):
            raise ValueError("attachment parent_T_child must be canonical identity for the same frame")
        object.__setattr__(
            self,
            "geometry_ids",
            _canonical_identifiers(
                self.geometry_ids,
                "attachment geometry_ids",
                allow_empty=False,
            ),
        )


@dataclass(frozen=True, slots=True)
class SceneStateSnapshot:
    """Compact scene state committed atomically at exactly one authority tick."""

    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    sequence: int
    captured_monotonic_ns: int
    world_revision: int
    catalog_revision: int
    catalog_content_sha256: str
    attachment_revision: int
    entity_states: tuple[EntityState, ...]
    link_states: tuple[LinkState, ...]
    articulation_states: tuple[ArticulationState, ...]
    attachments: tuple[AttachmentState, ...]

    def __post_init__(self) -> None:
        values = _validate_dynamic_envelope(
            run_id=self.run_id,
            generation=self.generation,
            sim_tick=self.sim_tick,
            sim_time_s=self.sim_time_s,
            sequence=self.sequence,
            captured_monotonic_ns=self.captured_monotonic_ns,
        )
        for field_name, value in zip(
            ("run_id", "generation", "sim_tick", "sim_time_s", "sequence", "captured_monotonic_ns"),
            values,
            strict=True,
        ):
            object.__setattr__(self, field_name, value)
        object.__setattr__(
            self,
            "world_revision",
            _positive_int(self.world_revision, "scene state world_revision"),
        )
        object.__setattr__(
            self,
            "catalog_revision",
            _positive_int(self.catalog_revision, "scene state catalog_revision"),
        )
        object.__setattr__(
            self,
            "catalog_content_sha256",
            _sha256(self.catalog_content_sha256, "scene state catalog_content_sha256"),
        )
        object.__setattr__(
            self,
            "attachment_revision",
            _positive_int(self.attachment_revision, "scene state attachment_revision"),
        )
        groups = (
            ("entity_states", EntityState, "entity_id"),
            ("link_states", LinkState, "link_id"),
            ("articulation_states", ArticulationState, "entity_id"),
            ("attachments", AttachmentState, "attachment_id"),
        )
        for field_name, item_type, identity_field in groups:
            items = _typed_tuple(getattr(self, field_name), item_type, f"scene state {field_name}")
            _require_sorted_unique(items, identity_field, f"scene state {field_name}")
        _validate_articulation_state_set(self.articulation_states, "scene state")


@dataclass(frozen=True, slots=True)
class ScenePoseSnapshot:
    """Complete scoped entity/link poses, independent of planning publication sequences."""

    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    captured_monotonic_ns: int
    catalog_revision: int
    catalog_content_sha256: str
    entity_states: tuple[EntityState, ...]
    link_states: tuple[LinkState, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _text(self.run_id, "pose state run_id"))
        for name in ("generation", "catalog_revision"):
            object.__setattr__(self, name, _positive_int(getattr(self, name), name))
        for name in ("sim_tick", "captured_monotonic_ns"):
            object.__setattr__(self, name, _positive_int(getattr(self, name), name, allow_zero=True))
        object.__setattr__(self, "sim_time_s", _finite_float(self.sim_time_s, "sim_time_s", non_negative=True))
        object.__setattr__(self, "catalog_content_sha256", _sha256(self.catalog_content_sha256, "catalog digest"))
        for name, kind, key in (("entity_states", EntityState, "entity_id"), ("link_states", LinkState, "link_id")):
            values = _typed_tuple(getattr(self, name), kind, name)
            _require_sorted_unique(values, key, name)


class SceneDeltaKind(StrEnum):
    STRUCTURAL = "structural"
    STATE = "state"
    ATTACHMENT = "attachment"
    RESYNC = "resync"


@dataclass(frozen=True, slots=True)
class SceneDelta:
    """One bounded scene change; no geometry payload is permitted by shape."""

    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    sequence: int
    captured_monotonic_ns: int
    base_sequence: int
    previous_world_revision: int
    world_revision: int
    previous_catalog_revision: int
    catalog_revision: int
    previous_catalog_content_sha256: str | None
    catalog_content_sha256: str | None
    previous_attachment_revision: int
    attachment_revision: int
    kind: SceneDeltaKind
    added_entities: tuple[EntityDescriptor, ...] = ()
    removed_entity_ids: tuple[str, ...] = ()
    added_links: tuple[LinkDescriptor, ...] = ()
    removed_link_ids: tuple[str, ...] = ()
    added_articulations: tuple[ArticulationDescriptor, ...] = ()
    removed_articulation_entity_ids: tuple[str, ...] = ()
    entity_states: tuple[EntityState, ...] = ()
    link_states: tuple[LinkState, ...] = ()
    articulation_states: tuple[ArticulationState, ...] = ()
    attachments: tuple[AttachmentState, ...] = ()
    removed_attachment_ids: tuple[str, ...] = ()
    resync_required: bool = False

    def __post_init__(self) -> None:
        values = _validate_dynamic_envelope(
            run_id=self.run_id,
            generation=self.generation,
            sim_tick=self.sim_tick,
            sim_time_s=self.sim_time_s,
            sequence=self.sequence,
            captured_monotonic_ns=self.captured_monotonic_ns,
        )
        for field_name, value in zip(
            ("run_id", "generation", "sim_tick", "sim_time_s", "sequence", "captured_monotonic_ns"),
            values,
            strict=True,
        ):
            object.__setattr__(self, field_name, value)
        kind = _canonical_enum(
            self.kind,
            SceneDeltaKind,
            "scene delta kind is not supported by fastsim.scene.query@3",
        )
        object.__setattr__(self, "kind", kind)
        base_sequence = _positive_int(self.base_sequence, "scene delta base_sequence")
        if kind is not SceneDeltaKind.RESYNC and self.sequence <= base_sequence:
            raise ValueError("scene delta sequence must advance beyond base_sequence")
        object.__setattr__(self, "base_sequence", base_sequence)
        revisions: dict[str, tuple[int, int]] = {}
        for name in ("world", "catalog", "attachment"):
            previous = _positive_int(
                getattr(self, f"previous_{name}_revision"),
                f"scene delta previous_{name}_revision",
            )
            current = _positive_int(getattr(self, f"{name}_revision"), f"scene delta {name}_revision")
            if current < previous:
                raise ValueError(f"scene delta {name}_revision must not move backwards")
            object.__setattr__(self, f"previous_{name}_revision", previous)
            object.__setattr__(self, f"{name}_revision", current)
            revisions[name] = previous, current
        if type(self.resync_required) is not bool:
            raise TypeError("scene delta resync_required must be an exact boolean")
        typed_groups = (
            ("added_entities", EntityDescriptor, "entity_id"),
            ("added_links", LinkDescriptor, "link_id"),
            ("added_articulations", ArticulationDescriptor, "entity_id"),
            ("entity_states", EntityState, "entity_id"),
            ("link_states", LinkState, "link_id"),
            ("articulation_states", ArticulationState, "entity_id"),
            ("attachments", AttachmentState, "attachment_id"),
        )
        for field_name, item_type, identity_field in typed_groups:
            items = _typed_tuple(getattr(self, field_name), item_type, f"scene delta {field_name}")
            _require_sorted_unique(items, identity_field, f"scene delta {field_name}")
        for field_name in (
            "removed_entity_ids",
            "removed_link_ids",
            "removed_articulation_entity_ids",
            "removed_attachment_ids",
        ):
            object.__setattr__(
                self,
                field_name,
                _canonical_identifiers(getattr(self, field_name), f"scene delta {field_name}"),
            )
        _validate_unique_relationship_owners(self.added_entities, "scene structural delta")
        _validate_link_parent_graph(self.added_links, "scene structural delta link graph")
        _validate_link_parent_ownership(self.added_links, "scene structural delta")
        _validate_unique_link_relationship_owners(self.added_links, "scene structural delta")
        _validate_articulation_set(
            self.added_articulations,
            self.added_links,
            "scene structural delta",
        )
        _validate_articulation_state_set(self.articulation_states, "scene state delta")
        _require_disjoint_ids(
            tuple(entity.entity_id for entity in self.added_entities),
            self.removed_entity_ids,
            "scene delta entity",
        )
        _require_disjoint_ids(
            tuple(link.link_id for link in self.added_links),
            self.removed_link_ids,
            "scene delta link",
        )
        _require_disjoint_ids(
            tuple(articulation.entity_id for articulation in self.added_articulations),
            self.removed_articulation_entity_ids,
            "scene delta articulation",
        )
        _require_disjoint_ids(
            tuple(attachment.attachment_id for attachment in self.attachments),
            self.removed_attachment_ids,
            "scene delta attachment",
        )
        _validate_scene_delta_resulting_closure(
            added_entities=self.added_entities,
            removed_entity_ids=self.removed_entity_ids,
            added_links=self.added_links,
            removed_link_ids=self.removed_link_ids,
            added_articulations=self.added_articulations,
            removed_articulation_entity_ids=self.removed_articulation_entity_ids,
            entity_states=self.entity_states,
            link_states=self.link_states,
            articulation_states=self.articulation_states,
            attachments=self.attachments,
        )
        _validate_co_present_entity_declarations(
            self.added_entities,
            self.added_links,
            self.added_articulations,
            "scene structural delta",
        )
        structural_payload = any(
            getattr(self, field_name)
            for field_name in (
                "added_entities",
                "removed_entity_ids",
                "added_links",
                "removed_link_ids",
                "added_articulations",
                "removed_articulation_entity_ids",
            )
        )
        state_payload = any(
            getattr(self, field_name) for field_name in ("entity_states", "link_states", "articulation_states")
        )
        attachment_payload = bool(self.attachments or self.removed_attachment_ids)
        payload_present = structural_payload or state_payload or attachment_payload
        if self.kind is SceneDeltaKind.RESYNC:
            if self.previous_catalog_content_sha256 is not None or self.catalog_content_sha256 is not None:
                raise ValueError("a resync scene delta cannot claim catalog content digests")
            if revisions["catalog"][1] != revisions["catalog"][0]:
                raise ValueError("a resync scene delta cannot claim a new catalog revision")
            if not self.resync_required or payload_present:
                raise ValueError("a resync scene delta must be terminal and contain no partial payload")
        else:
            object.__setattr__(
                self,
                "previous_catalog_content_sha256",
                _sha256(self.previous_catalog_content_sha256, "scene delta previous catalog content_sha256"),
            )
            object.__setattr__(
                self,
                "catalog_content_sha256",
                _sha256(self.catalog_content_sha256, "scene delta catalog content_sha256"),
            )
        if self.kind is not SceneDeltaKind.RESYNC and revisions["world"][1] <= revisions["world"][0]:
            raise ValueError("a non-resync scene delta must advance world_revision")
        if self.kind is not SceneDeltaKind.RESYNC and self.resync_required:
            raise ValueError("only a resync scene delta may set resync_required")
        elif self.kind is not SceneDeltaKind.RESYNC and not payload_present:
            raise ValueError("a non-resync scene delta must contain a bounded change")
        elif self.kind is SceneDeltaKind.STRUCTURAL and (state_payload or attachment_payload):
            raise ValueError("a structural scene delta may contain only structural payload")
        elif self.kind is SceneDeltaKind.STATE and (structural_payload or attachment_payload):
            raise ValueError("a state scene delta may contain only state payload")
        elif self.kind is SceneDeltaKind.ATTACHMENT and (structural_payload or state_payload):
            raise ValueError("an attachment scene delta may contain only attachment payload")
        elif self.kind is SceneDeltaKind.STRUCTURAL and not structural_payload:
            raise ValueError("a structural scene delta requires structural payload")
        elif self.kind is SceneDeltaKind.STATE and not state_payload:
            raise ValueError("a state scene delta requires state payload")
        elif self.kind is SceneDeltaKind.ATTACHMENT and not attachment_payload:
            raise ValueError("an attachment scene delta requires attachment payload")
        if self.kind is SceneDeltaKind.STRUCTURAL:
            if revisions["catalog"][1] <= revisions["catalog"][0]:
                raise ValueError("a structural scene delta must advance catalog_revision")
            if self.catalog_content_sha256 == self.previous_catalog_content_sha256:
                raise ValueError("a structural scene delta must change catalog_content_sha256")
            if revisions["attachment"][1] != revisions["attachment"][0]:
                raise ValueError("a structural scene delta cannot change attachment_revision")
        elif self.kind is SceneDeltaKind.STATE:
            if revisions["catalog"][1] != revisions["catalog"][0]:
                raise ValueError("a state scene delta cannot change catalog_revision")
            if self.catalog_content_sha256 != self.previous_catalog_content_sha256:
                raise ValueError("a state scene delta cannot change catalog_content_sha256")
            if revisions["attachment"][1] != revisions["attachment"][0]:
                raise ValueError("a state scene delta cannot change attachment_revision")
        elif self.kind is SceneDeltaKind.ATTACHMENT:
            if revisions["catalog"][1] != revisions["catalog"][0]:
                raise ValueError("an attachment scene delta cannot change catalog_revision")
            if self.catalog_content_sha256 != self.previous_catalog_content_sha256:
                raise ValueError("an attachment scene delta cannot change catalog_content_sha256")
            if revisions["attachment"][1] <= revisions["attachment"][0]:
                raise ValueError("an attachment scene delta must advance attachment_revision")


def validate_scene_state_against(
    catalog: SceneCatalogSnapshot,
    state: SceneStateSnapshot,
) -> None:
    """Validate one committed state against its exact scoped static catalog."""

    if type(catalog) is not SceneCatalogSnapshot or type(state) is not SceneStateSnapshot:
        raise TypeError("scene projection validation requires exact catalog and state values")
    if (
        state.run_id != catalog.run_id
        or state.generation != catalog.generation
        or state.catalog_revision != catalog.catalog_revision
        or state.catalog_content_sha256 != catalog.content_sha256
    ):
        raise SceneQueryError(
            SceneQueryErrorCode.STALE_GENERATION,
            "scene state does not match its exact catalog envelope",
            run_id=catalog.run_id,
            generation=catalog.generation,
        )
    entity_by_id = {item.entity_id: item for item in catalog.entities}
    link_by_id = {item.link_id: item for item in catalog.links}
    articulation_by_id = {item.entity_id: item for item in catalog.articulations}
    entity_states = {item.entity_id: item for item in state.entity_states}
    link_states = {item.link_id: item for item in state.link_states}
    articulation_states = {item.entity_id: item for item in state.articulation_states}
    if frozenset(entity_states) != frozenset(entity_by_id):
        raise ValueError("scene entity state set must exactly close the catalog")
    if frozenset(link_states) != frozenset(link_by_id):
        raise ValueError("scene link state set must exactly close the catalog")
    if frozenset(articulation_states) != frozenset(articulation_by_id):
        raise ValueError("scene articulation state set must exactly close the catalog")
    for entity_id, descriptor in articulation_by_id.items():
        articulation_state = articulation_states[entity_id]
        if articulation_state.joint_ids != descriptor.joint_ids:
            raise ValueError("articulation state joint order must exactly match the catalog")
        expected_units = tuple(joint.position_unit for joint in descriptor.joints)
        if articulation_state.position_units != expected_units:
            raise ValueError("articulation state joint units must exactly match the catalog")

    geometry_owner: dict[str, tuple[str, str | None]] = {
        geometry_id: (entity.entity_id, None) for entity in catalog.entities for geometry_id in entity.geometry_ids
    }
    for link in catalog.links:
        for geometry_id in link.geometry_ids:
            geometry_owner[geometry_id] = (link.entity_id, link.link_id)
    for attachment in state.attachments:
        if attachment.parent_entity_id not in entity_by_id or attachment.child_entity_id not in entity_by_id:
            raise ValueError("attachment entity references must close against the scene catalog")
        for link_id, entity_id in (
            (attachment.parent_link_id, attachment.parent_entity_id),
            (attachment.child_link_id, attachment.child_entity_id),
        ):
            if link_id is None:
                continue
            attachment_link = link_by_id.get(link_id)
            if attachment_link is None or attachment_link.entity_id != entity_id:
                raise ValueError("attachment link references must close against their entity owners")
        for geometry_id in attachment.geometry_ids:
            owner = geometry_owner.get(geometry_id)
            if owner is None or owner[0] != attachment.child_entity_id:
                raise ValueError("attachment geometry must belong to its child entity")
            if attachment.child_link_id is not None and owner[1] != attachment.child_link_id:
                raise ValueError("attachment geometry must belong to its exact child link")

    system = entity_by_id.get(SIMULATOR_EFFECTIVE_ENTITY_ID)
    if system is not None:
        system_state = entity_states[system.entity_id]
        if (
            system_state.pose.xyz_m != (0.0, 0.0, 0.0)
            or system_state.pose.quat_xyzw != (0.0, 0.0, 0.0, 1.0)
            or system_state.twist.linear_m_s != (0.0, 0.0, 0.0)
            or system_state.twist.angular_rad_s != (0.0, 0.0, 0.0)
        ):
            raise ValueError("simulator-effective entity state must be static canonical zero state")


def validate_scene_delta_against(
    catalog: SceneCatalogSnapshot,
    state: SceneStateSnapshot,
    delta: SceneDelta,
) -> None:
    """Validate a delta's base identity before a provider applies its payload."""

    validate_scene_state_against(catalog, state)
    if type(delta) is not SceneDelta:
        raise TypeError("scene delta validation requires an exact SceneDelta")
    if delta.kind is SceneDeltaKind.RESYNC:
        raise SceneQueryError(
            SceneQueryErrorCode.DELTA_RESYNC_REQUIRED,
            "terminal scene delta requires a fresh catalog and state",
            run_id=catalog.run_id,
            generation=catalog.generation,
        )
    if (
        delta.run_id != state.run_id
        or delta.generation != state.generation
        or delta.base_sequence != state.sequence
        or delta.previous_world_revision != state.world_revision
        or delta.previous_catalog_revision != state.catalog_revision
        or delta.previous_catalog_content_sha256 != state.catalog_content_sha256
        or delta.previous_attachment_revision != state.attachment_revision
    ):
        raise SceneQueryError(
            SceneQueryErrorCode.DELTA_RESYNC_REQUIRED,
            "scene delta base continuity does not match the committed state",
            run_id=catalog.run_id,
            generation=catalog.generation,
        )


class SceneQueryErrorCode(StrEnum):
    SERVICE_ACCESS_DENIED = "SERVICE_ACCESS_DENIED"
    SERVICE_REVOKED = "SERVICE_REVOKED"
    STALE_GENERATION = "STALE_GENERATION"
    ENTITY_NOT_FOUND = "ENTITY_NOT_FOUND"
    ENTITY_OUT_OF_SCOPE = "ENTITY_OUT_OF_SCOPE"
    DELTA_RESYNC_REQUIRED = "DELTA_RESYNC_REQUIRED"


class SceneQueryError(RuntimeError):
    """Typed bounded failure from ``fastsim.scene.query@3``."""

    def __init__(
        self,
        code: SceneQueryErrorCode | str,
        message: str,
        *,
        run_id: str | None = None,
        generation: int | None = None,
    ) -> None:
        canonical_code = _canonical_enum(
            code,
            SceneQueryErrorCode,
            "scene query error code is not part of the @3 contract",
            error_type=TypeError,
        )
        message = _error_message(message, "scene query error message")
        if run_id is not None:
            run_id = _text(run_id, "scene query error run_id")
        if generation is not None:
            generation = _positive_int(generation, "scene query error generation")
        self.code = canonical_code.value
        self.message = message
        self.service_id = SCENE_QUERY_SERVICE_ID
        self.run_id = run_id
        self.generation = generation
        super().__init__(f"{self.code}: {self.message}")
        self.__cause__ = None
        self.__context__ = None


@runtime_checkable
class SceneDeltaSubscription(Protocol):
    @property
    def dropped(self) -> int: ...

    @property
    def closed(self) -> bool: ...

    async def get_async(self, timeout: float | None = None) -> SceneDelta: ...

    def close(self) -> None: ...


@runtime_checkable
class SceneQueryService(Protocol):
    """Capability-scoped read-only entity catalog and committed state."""

    @property
    def service_id(self) -> str: ...

    def catalog(self, query: SceneQuery | None = None) -> SceneCatalogSnapshot: ...

    def state(self, query: SceneQuery | None = None) -> SceneStateSnapshot: ...

    def subscribe(self, query: SceneQuery | None = None, capacity: int = 16) -> SceneDeltaSubscription: ...


@runtime_checkable
class ScenePoseQueryService(Protocol):
    """Optional fresh pose-only extension to a capability-scoped scene grant."""

    @property
    def service_id(self) -> str: ...

    def pose_state(self, query: SceneQuery | None = None) -> ScenePoseSnapshot: ...


guard_value_constructor(SceneQueryError)
install_module_dataclass_guards(globals(), __name__)


__all__ = (
    "ANGLE_UNIT",
    "COORDINATE_HANDEDNESS",
    "LENGTH_UNIT",
    "QUATERNION_ORDER",
    "SCENE_QUERY_SERVICE_ID",
    "SCENE_QUERY_SERVICE_KEY",
    "SIMULATOR_EFFECTIVE_COMPONENT_IDENTITY",
    "SIMULATOR_EFFECTIVE_COMPONENT_VERSION",
    "SIMULATOR_EFFECTIVE_ENTITY_ID",
    "SIMULATOR_EFFECTIVE_ENTITY_KIND",
    "TIME_UNIT",
    "ArticulationDescriptor",
    "ArticulationState",
    "AttachmentState",
    "EntityDescriptor",
    "EntityState",
    "JointDescriptor",
    "LinkDescriptor",
    "LinkState",
    "PointClosureDescriptor",
    "Pose",
    "SceneCatalogSnapshot",
    "SceneDelta",
    "SceneDeltaKind",
    "SceneDeltaSubscription",
    "ScenePoseQueryService",
    "ScenePoseSnapshot",
    "SceneQuery",
    "SceneQueryError",
    "SceneQueryErrorCode",
    "SceneQueryService",
    "SceneStateSnapshot",
    "Twist",
    "validate_scene_delta_against",
    "validate_scene_state_against",
)
