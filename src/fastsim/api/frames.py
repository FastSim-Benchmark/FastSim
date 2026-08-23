"""Portable frame catalog, transform lookup, and delta contracts."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, cast, runtime_checkable

from fastsim.api._safe_constructor import guard_value_constructor, install_module_dataclass_guards
from fastsim.api.scene import Pose

FRAME_QUERY_SERVICE_KEY = "frame.query"
FRAME_QUERY_SERVICE_ID = "fastsim.frame.query@3"

_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_TEXT_LIMIT = 512
_MESSAGE_LIMIT = 4096
_QUERY_ITEM_LIMIT = 4096
_CATALOG_ITEM_LIMIT = 100_000
_MAX_COUNTER = 2**63 - 1
_ENUM_CONVERSION_FAILED = object()
_TYPE_INSPECTION_FAILED = object()
_TYPE_MRO_LIMIT = 256


def _actual_base(value: object, allowed_bases: tuple[type, ...]) -> object:
    """Classify by the real type MRO without consulting an instance's ``__class__``."""

    actual_type = type(value)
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


def _identifier(value: object, label: str) -> str:
    canonical = _detach_bounded_text(value, label)
    if "\x00" in canonical or _IDENTIFIER.fullmatch(canonical) is None:
        raise TypeError(f"{label} must be a bounded stable ASCII identifier")
    return canonical


def _run_id(value: object, label: str) -> str:
    canonical = _detach_bounded_text(value, label)
    if "\x00" in canonical:
        raise ValueError(f"{label} must contain valid portable Unicode")
    return canonical


def _sha256(value: object, label: str) -> str:
    canonical = _detach_bounded_text(value, label, byte_limit=64)
    if _SHA256.fullmatch(canonical) is None:
        raise TypeError(f"{label} must be a lowercase SHA-256 string")
    return canonical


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


def _finite_non_negative(value: object, label: str) -> float:
    if type(value) not in (int, float):
        raise TypeError(f"{label} must be a finite non-negative number")
    try:
        result = float(cast(int | float, value))
    except (OverflowError, ValueError):
        raise ValueError(f"{label} must be a finite non-negative number") from None
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{label} must be a finite non-negative number")
    return 0.0 if result == 0.0 else result


def _canonical_identifiers(value: object, label: str, *, limit: int) -> tuple[str, ...]:
    if type(value) is not tuple or len(value) > limit:
        raise TypeError(f"{label} must be a bounded immutable tuple")
    result = tuple(_identifier(item, f"{label} item") for item in value)
    if len(set(result)) != len(result):
        raise ValueError(f"{label} must not contain duplicates")
    if result != tuple(sorted(result)):
        raise ValueError(f"{label} must use deterministic identifier order")
    return result


def _reject_parent_cycles(frames: tuple[FrameDescriptor, ...], label: str) -> None:
    returned_ids = frozenset(frame.frame_id for frame in frames)
    parent_by_child = {
        frame.frame_id: frame.parent_frame_id
        for frame in frames
        if frame.parent_frame_id is not None and frame.parent_frame_id in returned_ids
    }
    complete = frozenset(parent_by_child)
    finished: set[str] = set()
    for start in sorted(complete):
        if start in finished:
            continue
        trail: list[str] = []
        positions: set[str] = set()
        current = start
        while current in complete and current not in finished:
            if current in positions:
                raise ValueError(f"{label} must not contain a parent cycle")
            positions.add(current)
            trail.append(current)
            current = parent_by_child[current]
        finished.update(trail)


def _require_at_most_one_world(frames: tuple[FrameDescriptor, ...], label: str) -> None:
    if sum(frame.kind is FrameKind.WORLD for frame in frames) > 1:
        raise ValueError(f"{label} must contain at most one world frame")


def _dynamic_envelope(
    *,
    run_id: object,
    generation: object,
    sim_tick: object,
    sim_time_s: object,
    sequence: object,
    captured_monotonic_ns: object,
) -> tuple[str, int, int, float, int, int]:
    return (
        _run_id(run_id, "frame snapshot run_id"),
        _positive_int(generation, "frame snapshot generation"),
        _positive_int(sim_tick, "frame snapshot sim_tick", allow_zero=True),
        _finite_non_negative(sim_time_s, "frame snapshot sim_time_s"),
        _positive_int(sequence, "frame snapshot sequence"),
        _positive_int(captured_monotonic_ns, "frame snapshot captured_monotonic_ns"),
    )


class FrameKind(StrEnum):
    WORLD = "world"
    BASE = "base"
    LINK = "link"
    JOINT = "joint"
    EE = "ee"
    TOOL = "tool"
    SENSOR = "sensor"
    REFERENCE = "reference"


@dataclass(frozen=True, slots=True)
class FrameDescriptor:
    """One frame-node relationship without a backend-native transform handle."""

    frame_id: str
    kind: FrameKind
    parent_frame_id: str | None
    owner_entity_id: str | None = None
    owner_link_id: str | None = None
    name: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "frame_id", _identifier(self.frame_id, "frame ID"))
        kind = _canonical_enum(
            self.kind,
            FrameKind,
            "frame kind is not supported by fastsim.frame.query@3",
        )
        object.__setattr__(self, "kind", kind)
        for field_name in ("parent_frame_id", "owner_entity_id", "owner_link_id", "name"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _identifier(value, field_name))
        if self.parent_frame_id == self.frame_id:
            raise ValueError("a frame cannot be its own parent")
        if kind is FrameKind.WORLD:
            if any(
                value is not None
                for value in (self.parent_frame_id, self.owner_entity_id, self.owner_link_id, self.name)
            ):
                raise ValueError("the world frame cannot have a parent, owner, or physical name")
            return
        if self.parent_frame_id is None:
            raise ValueError("every non-world frame requires an explicit parent")
        if self.owner_link_id is not None and self.owner_entity_id is None:
            raise ValueError("a frame with a link owner also requires its entity owner")
        if kind is FrameKind.LINK and (self.owner_entity_id is None or self.owner_link_id is None):
            raise ValueError("a link frame requires both entity and link ownership")
        owned_kinds = {
            FrameKind.BASE,
            FrameKind.JOINT,
            FrameKind.EE,
            FrameKind.TOOL,
            FrameKind.SENSOR,
        }
        if kind in owned_kinds and self.owner_entity_id is None:
            raise ValueError(f"a {kind.value} frame requires entity ownership")
        named_kinds = {FrameKind.EE, FrameKind.TOOL, FrameKind.SENSOR, FrameKind.REFERENCE}
        if kind in named_kinds and self.name is None:
            raise ValueError(f"a {kind.value} frame requires one stable physical name")
        if kind not in named_kinds and self.name is not None:
            raise ValueError("physical world/base/link/joint frames cannot declare a name")


@dataclass(frozen=True, slots=True)
class FrameQuery:
    """A bounded deterministic intersection filter for frame reads."""

    frame_ids: tuple[str, ...] = ()
    entity_ids: tuple[str, ...] = ()
    kinds: tuple[FrameKind, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "frame_ids",
            _canonical_identifiers(self.frame_ids, "frame query frame_ids", limit=_QUERY_ITEM_LIMIT),
        )
        object.__setattr__(
            self,
            "entity_ids",
            _canonical_identifiers(self.entity_ids, "frame query entity_ids", limit=_QUERY_ITEM_LIMIT),
        )
        if type(self.kinds) is not tuple or len(self.kinds) > len(FrameKind):
            raise TypeError("frame query kinds must be a bounded immutable tuple")
        kinds = tuple(
            _canonical_enum(
                kind,
                FrameKind,
                "frame query contains an unsupported frame kind",
            )
            for kind in self.kinds
        )
        if len(set(kinds)) != len(kinds):
            raise ValueError("frame query kinds must not contain duplicates")
        if kinds != tuple(sorted(kinds, key=str)):
            raise ValueError("frame query kinds must use deterministic order")
        object.__setattr__(self, "kinds", kinds)


@dataclass(frozen=True, slots=True)
class FrameCatalogSnapshot:
    """Immutable frame graph catalog for one locked plan and generation."""

    run_id: str
    plan_digest: str
    generation: int
    catalog_revision: int
    content_sha256: str
    frames: tuple[FrameDescriptor, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _run_id(self.run_id, "frame catalog run_id"))
        object.__setattr__(self, "plan_digest", _sha256(self.plan_digest, "frame catalog plan_digest"))
        object.__setattr__(self, "generation", _positive_int(self.generation, "frame catalog generation"))
        object.__setattr__(
            self,
            "catalog_revision",
            _positive_int(self.catalog_revision, "frame catalog revision"),
        )
        object.__setattr__(self, "content_sha256", _sha256(self.content_sha256, "frame catalog content_sha256"))
        if (
            type(self.frames) is not tuple
            or len(self.frames) > _CATALOG_ITEM_LIMIT
            or any(type(frame) is not FrameDescriptor for frame in self.frames)
        ):
            raise TypeError("frame catalog frames must be a bounded immutable tuple of FrameDescriptor")
        frame_ids = tuple(frame.frame_id for frame in self.frames)
        if len(set(frame_ids)) != len(frame_ids):
            raise ValueError("frame catalog frame IDs must be unique")
        if frame_ids != tuple(sorted(frame_ids)):
            raise ValueError("frame catalog frames must use deterministic frame ID order")
        _require_at_most_one_world(self.frames, "frame catalog")
        if sum(frame.kind is FrameKind.WORLD for frame in self.frames) != 1:
            raise ValueError("frame catalog must contain exactly one world frame")
        _reject_parent_cycles(self.frames, "frame catalog")
        returned_ids = frozenset(frame.frame_id for frame in self.frames)
        if any(
            frame.parent_frame_id is not None and frame.parent_frame_id not in returned_ids for frame in self.frames
        ):
            raise ValueError("frame catalog parent references must close within the catalog")
        named_physical_frames: set[tuple[str | None, str]] = set()
        for frame in self.frames:
            if frame.name is None:
                continue
            key = frame.owner_entity_id, frame.name
            if key in named_physical_frames:
                raise ValueError("named physical frame names must be unique within an owner scope")
            named_physical_frames.add(key)


@dataclass(frozen=True, slots=True)
class FrameTransform:
    """Compact ``target_T_source`` transform used inside a frame delta."""

    target_frame: str
    source_frame: str
    target_T_source: Pose

    def __post_init__(self) -> None:
        object.__setattr__(self, "target_frame", _identifier(self.target_frame, "target frame"))
        object.__setattr__(self, "source_frame", _identifier(self.source_frame, "source frame"))
        if type(self.target_T_source) is not Pose:
            raise TypeError("target_T_source must be an exact Pose")
        if self.target_T_source.frame_id != self.target_frame:
            raise ValueError("target_T_source must be expressed in target_frame")
        if self.target_frame == self.source_frame and (
            self.target_T_source.xyz_m != (0.0, 0.0, 0.0) or self.target_T_source.quat_xyzw != (0.0, 0.0, 0.0, 1.0)
        ):
            raise ValueError("target_T_source must be the canonical identity when target and source are equal")


@dataclass(frozen=True, slots=True)
class TransformStamped:
    """A committed ``target_T_source`` lookup result.

    ``target_T_source`` maps coordinates expressed in ``source_frame`` into
    ``target_frame``.  Translation is metres and rotation is a right-handed
    ``xyzw`` unit quaternion through :class:`~fastsim.api.scene.Pose`.
    """

    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    sequence: int
    captured_monotonic_ns: int
    world_revision: int
    catalog_revision: int
    catalog_content_sha256: str
    transform_revision: int
    target_frame: str
    source_frame: str
    target_T_source: Pose

    def __post_init__(self) -> None:
        values = _dynamic_envelope(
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
            _positive_int(self.world_revision, "frame world revision"),
        )
        object.__setattr__(
            self,
            "catalog_revision",
            _positive_int(self.catalog_revision, "frame catalog revision"),
        )
        object.__setattr__(
            self,
            "catalog_content_sha256",
            _sha256(self.catalog_content_sha256, "frame catalog_content_sha256"),
        )
        object.__setattr__(
            self,
            "transform_revision",
            _positive_int(self.transform_revision, "frame transform revision"),
        )
        transform = FrameTransform(self.target_frame, self.source_frame, self.target_T_source)
        object.__setattr__(self, "target_frame", transform.target_frame)
        object.__setattr__(self, "source_frame", transform.source_frame)


@dataclass(frozen=True, slots=True)
class FrameDelta:
    """Bounded graph/transform update or terminal resynchronization marker."""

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
    previous_transform_revision: int
    transform_revision: int
    added_frames: tuple[FrameDescriptor, ...] = ()
    removed_frame_ids: tuple[str, ...] = ()
    transforms: tuple[FrameTransform, ...] = ()
    resync_required: bool = False

    def __post_init__(self) -> None:
        values = _dynamic_envelope(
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
        if type(self.resync_required) is not bool:
            raise TypeError("frame delta resync_required must be an exact boolean")
        base_sequence = _positive_int(self.base_sequence, "frame delta base_sequence")
        if not self.resync_required and self.sequence <= base_sequence:
            raise ValueError("frame delta sequence must advance beyond base_sequence")
        object.__setattr__(self, "base_sequence", base_sequence)
        revisions: dict[str, tuple[int, int]] = {}
        for name in ("world", "catalog", "transform"):
            previous = _positive_int(
                getattr(self, f"previous_{name}_revision"),
                f"frame delta previous_{name}_revision",
            )
            current = _positive_int(getattr(self, f"{name}_revision"), f"frame delta {name}_revision")
            if current < previous:
                raise ValueError(f"frame delta {name}_revision must not move backwards")
            object.__setattr__(self, f"previous_{name}_revision", previous)
            object.__setattr__(self, f"{name}_revision", current)
            revisions[name] = previous, current
        if (
            type(self.added_frames) is not tuple
            or len(self.added_frames) > _CATALOG_ITEM_LIMIT
            or any(type(frame) is not FrameDescriptor for frame in self.added_frames)
        ):
            raise TypeError("frame delta added_frames must be a bounded immutable descriptor tuple")
        added_ids = tuple(frame.frame_id for frame in self.added_frames)
        if len(set(added_ids)) != len(added_ids) or added_ids != tuple(sorted(added_ids)):
            raise ValueError("frame delta added_frames must use unique deterministic frame ID order")
        _require_at_most_one_world(self.added_frames, "frame structural delta")
        _reject_parent_cycles(self.added_frames, "frame structural delta")
        object.__setattr__(
            self,
            "removed_frame_ids",
            _canonical_identifiers(
                self.removed_frame_ids,
                "frame delta removed_frame_ids",
                limit=_CATALOG_ITEM_LIMIT,
            ),
        )
        if not set(added_ids).isdisjoint(self.removed_frame_ids):
            raise ValueError("frame delta added and removed frame IDs must be disjoint")
        removed_frames = frozenset(self.removed_frame_ids)
        if any(frame.parent_frame_id in removed_frames for frame in self.added_frames):
            raise ValueError("frame delta added frame cannot reference a removed parent frame")
        if (
            type(self.transforms) is not tuple
            or len(self.transforms) > _CATALOG_ITEM_LIMIT
            or any(type(transform) is not FrameTransform for transform in self.transforms)
        ):
            raise TypeError("frame delta transforms must be a bounded immutable FrameTransform tuple")
        pairs = tuple((item.target_frame, item.source_frame) for item in self.transforms)
        if len(set(pairs)) != len(pairs) or pairs != tuple(sorted(pairs)):
            raise ValueError("frame delta transforms must use unique deterministic frame-pair order")
        if any(
            transform.target_frame in removed_frames or transform.source_frame in removed_frames
            for transform in self.transforms
        ):
            raise ValueError("frame delta transform cannot reference a removed frame")
        has_payload = bool(self.added_frames or self.removed_frame_ids or self.transforms)
        if self.resync_required:
            if has_payload:
                raise ValueError("a terminal frame resync delta cannot contain a partial payload")
            if self.previous_catalog_content_sha256 is not None or self.catalog_content_sha256 is not None:
                raise ValueError("a terminal frame resync delta cannot claim catalog content digests")
            if revisions["catalog"][1] != revisions["catalog"][0]:
                raise ValueError("a terminal frame resync delta cannot claim a new catalog revision")
            return
        if not has_payload:
            raise ValueError("a non-resync frame delta must contain a bounded change")
        object.__setattr__(
            self,
            "previous_catalog_content_sha256",
            _sha256(self.previous_catalog_content_sha256, "frame delta previous catalog content_sha256"),
        )
        object.__setattr__(
            self,
            "catalog_content_sha256",
            _sha256(self.catalog_content_sha256, "frame delta catalog content_sha256"),
        )
        if revisions["world"][1] <= revisions["world"][0]:
            raise ValueError("a non-resync frame delta must advance world_revision")
        structural = bool(self.added_frames or self.removed_frame_ids)
        if structural:
            if revisions["catalog"][1] <= revisions["catalog"][0]:
                raise ValueError("a structural frame delta must advance catalog_revision")
            if self.catalog_content_sha256 == self.previous_catalog_content_sha256:
                raise ValueError("a structural frame delta must change catalog_content_sha256")
        elif revisions["catalog"][1] != revisions["catalog"][0]:
            raise ValueError("a transform-only frame delta cannot change catalog_revision")
        elif self.catalog_content_sha256 != self.previous_catalog_content_sha256:
            raise ValueError("a transform-only frame delta cannot change catalog_content_sha256")
        if bool(self.transforms) != (revisions["transform"][1] > revisions["transform"][0]):
            raise ValueError("frame transform payload and transform_revision advance must agree")


class FrameQueryErrorCode(StrEnum):
    SERVICE_ACCESS_DENIED = "SERVICE_ACCESS_DENIED"
    SERVICE_REVOKED = "SERVICE_REVOKED"
    STALE_GENERATION = "STALE_GENERATION"
    ENTITY_NOT_FOUND = "ENTITY_NOT_FOUND"
    ENTITY_OUT_OF_SCOPE = "ENTITY_OUT_OF_SCOPE"
    FRAME_NOT_FOUND = "FRAME_NOT_FOUND"
    FRAME_DISCONNECTED = "FRAME_DISCONNECTED"
    DELTA_RESYNC_REQUIRED = "DELTA_RESYNC_REQUIRED"


class FrameQueryError(RuntimeError):
    """Typed bounded failure from ``fastsim.frame.query@3``."""

    def __init__(
        self,
        code: FrameQueryErrorCode | str,
        message: str,
        *,
        run_id: str | None = None,
        generation: int | None = None,
    ) -> None:
        canonical_code = _canonical_enum(
            code,
            FrameQueryErrorCode,
            "frame query error code is not part of the @3 contract",
            error_type=TypeError,
        )
        message = _error_message(message, "frame query error message")
        if run_id is not None:
            run_id = _run_id(run_id, "frame query error run_id")
        if generation is not None:
            generation = _positive_int(generation, "frame query error generation")
        self.code = canonical_code.value
        self.message = message
        self.service_id = FRAME_QUERY_SERVICE_ID
        self.run_id = run_id
        self.generation = generation
        super().__init__(f"{self.code}: {self.message}")
        self.__cause__ = None
        self.__context__ = None


@runtime_checkable
class FrameDeltaSubscription(Protocol):
    @property
    def dropped(self) -> int: ...

    @property
    def closed(self) -> bool: ...

    async def get_async(self, timeout: float | None = None) -> FrameDelta: ...

    def close(self) -> None: ...


@runtime_checkable
class FrameQueryService(Protocol):
    @property
    def service_id(self) -> str: ...

    def catalog(self, query: FrameQuery | None = None) -> FrameCatalogSnapshot: ...

    def lookup(
        self,
        target_frame: str,
        source_frame: str,
        *,
        generation: int | None = None,
    ) -> TransformStamped: ...

    def subscribe(self, query: FrameQuery | None = None, capacity: int = 16) -> FrameDeltaSubscription: ...


guard_value_constructor(FrameQueryError)
install_module_dataclass_guards(globals(), __name__)


__all__ = (
    "FRAME_QUERY_SERVICE_ID",
    "FRAME_QUERY_SERVICE_KEY",
    "FrameCatalogSnapshot",
    "FrameDelta",
    "FrameDeltaSubscription",
    "FrameDescriptor",
    "FrameKind",
    "FrameQuery",
    "FrameQueryError",
    "FrameQueryErrorCode",
    "FrameQueryService",
    "FrameTransform",
    "TransformStamped",
)
