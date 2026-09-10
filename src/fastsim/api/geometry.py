"""Portable, capability-scoped scene geometry contracts.

This module contains values and structural protocols only.  It deliberately
contains no provider, cache, filesystem, simulator, or native-shape logic.
Large geometry is represented by a digest-pinned, revocable resource lease;
catalogs and transform streams never carry mesh buffers.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, TypeAlias, TypeVar, cast, runtime_checkable

from fastsim.api._safe_constructor import guard_value_constructor, install_module_dataclass_guards
from fastsim.api.frames import TransformStamped
from fastsim.api.scene import (
    SIMULATOR_EFFECTIVE_COMPONENT_IDENTITY,
    SIMULATOR_EFFECTIVE_COMPONENT_VERSION,
    SIMULATOR_EFFECTIVE_ENTITY_ID,
    SIMULATOR_EFFECTIVE_ENTITY_KIND,
    Pose,
)

SCENE_GEOMETRY_SERVICE_KEY = "scene.geometry"
SCENE_GEOMETRY_SERVICE_ID = "fastsim.scene.geometry@2"
GEOMETRY_RESOURCE_READ_LIMIT_BYTES = 64 * 1024 * 1024
GEOMETRY_RESOURCE_BATCH_READ_LIMIT_BYTES = GEOMETRY_RESOURCE_READ_LIMIT_BYTES
GEOMETRY_RESOURCE_DECODED_LIMIT_BYTES = 1024 * 1024 * 1024

_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
_OPAQUE_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_TEXT_LIMIT = 512
_MESSAGE_LIMIT = 4096
_QUERY_ITEM_LIMIT = 4096
_CATALOG_ITEM_LIMIT = 100_000
_SUBSCRIPTION_CAPACITY_LIMIT = 4096
_COMPOUND_PART_LIMIT = 4096
_TYPE_MRO_LIMIT = 64
_SHAPE_EXTENT_LIMIT = 2**31 - 1
_BYTE_SIZE_LIMIT = 2**63 - 1
_QUATERNION_TOLERANCE = 1.0e-4
_TRANSFORM_TOLERANCE = 1.0e-6
_ItemT = TypeVar("_ItemT")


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


def _opaque_identifier(value: object, label: str) -> str:
    canonical = _detach_bounded_text(value, label)
    if _OPAQUE_IDENTIFIER.fullmatch(canonical) is None:
        raise TypeError(f"{label} must be a bounded path-free identifier")
    return canonical


def _sha256(value: object, label: str) -> str:
    canonical = _detach_bounded_text(value, label, byte_limit=64)
    if _SHA256.fullmatch(canonical) is None:
        raise TypeError(f"{label} must be a lowercase SHA-256 string")
    return canonical


def _error_message(value: object, label: str) -> str:
    canonical = _detach_bounded_text(value, label, byte_limit=_MESSAGE_LIMIT)
    if "\x00" in canonical:
        raise ValueError(f"{label} must contain valid portable Unicode without NUL")
    return canonical


def _positive_int(value: object, label: str, *, allow_zero: bool = False) -> int:
    if type(value) is not int or not (0 if allow_zero else 1) <= value <= _BYTE_SIZE_LIMIT:
        qualifier = "bounded non-negative" if allow_zero else "bounded positive"
        raise TypeError(f"{label} must be a {qualifier} exact integer")
    return value


def _bounded_non_negative_int(value: object, label: str, *, upper: int) -> int:
    if type(value) is not int or not 0 <= value <= upper:
        raise TypeError(f"{label} must be a bounded non-negative exact integer")
    return value


def _finite_float(value: object, label: str, *, positive: bool = False) -> float:
    if type(value) not in (int, float):
        raise TypeError(f"{label} must be a finite number")
    try:
        result = float(cast(int | float, value))
    except (OverflowError, ValueError):
        raise ValueError(f"{label} must be a finite number") from None
    if not math.isfinite(result) or (positive and result <= 0.0):
        qualifier = "finite and positive" if positive else "finite"
        raise ValueError(f"{label} must be {qualifier}")
    return 0.0 if result == 0.0 else result


def _finite_vector(
    value: object,
    size: int,
    label: str,
    *,
    positive: bool = False,
) -> tuple[float, ...]:
    if type(value) is not tuple or len(value) != size:
        raise TypeError(f"{label} must be an immutable {size}-element tuple")
    return tuple(_finite_float(item, f"{label}[{index}]", positive=positive) for index, item in enumerate(value))


def _canonical_identifiers(value: object, label: str, *, limit: int) -> tuple[str, ...]:
    if type(value) is not tuple or len(value) > limit:
        raise TypeError(f"{label} must be a bounded immutable tuple")
    result = tuple(_identifier(item, f"{label} item") for item in value)
    if len(set(result)) != len(result):
        raise ValueError(f"{label} must not contain duplicates")
    if result != tuple(sorted(result)):
        raise ValueError(f"{label} must use deterministic identifier order")
    return result


def _typed_tuple(value: object, item_type: type[_ItemT], label: str, *, limit: int) -> tuple[_ItemT, ...]:
    if type(value) is not tuple or len(value) > limit or any(type(item) is not item_type for item in value):
        raise TypeError(f"{label} must be a bounded immutable tuple of exact contract values")
    return cast(tuple[_ItemT, ...], value)


_ENUM_CONVERSION_FAILED = object()
_StrEnumT = TypeVar("_StrEnumT", bound=StrEnum)


def _actual_type_derives_from(value: object, base_type: type) -> bool:
    """Check a real type relationship without consulting ``value.__class__``.

    ``isinstance`` may fall back to an arbitrary instance's spoofable
    ``__class__`` attribute.  Public values cannot execute that hook merely to
    decide whether an input is a string.  Read the actual type with the
    built-in ``type`` function and invoke the unbound built-in ``type.mro``
    implementation.  Requiring its exact bounded ``list`` result prevents a
    metaclass data descriptor from forging ``__mro__``.  Compare MRO members by
    identity so neither instance nor metaclass equality hooks participate.
    """

    actual_type = type(value)
    actual_mro: object = _ENUM_CONVERSION_FAILED
    try:
        actual_mro = type.mro(actual_type)
    except Exception:
        actual_mro = _ENUM_CONVERSION_FAILED
    return (
        type(actual_mro) is list
        and 0 < len(actual_mro) <= _TYPE_MRO_LIMIT
        and any(candidate is base_type for candidate in actual_mro)
    )


def _detach_bounded_text(value: object, label: str, *, byte_limit: int = _TEXT_LIMIT) -> str:
    if not _actual_type_derives_from(value, str):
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
    enum_type: type[_StrEnumT],
    error_message: str,
    *,
    error_type: type[ValueError] | type[TypeError] = ValueError,
) -> _StrEnumT:
    """Return one exact closed enum without invoking subclass hooks.

    ``Enum(value)`` may hash or compare ``value``.  Calling it directly on an
    untrusted ``str`` subclass would therefore execute user-defined
    ``__hash__``/``__eq__`` methods and could retain a native sidecar through
    the resulting exception graph.  Materialize an exact built-in string via
    the built-in descriptor first, then convert only that detached scalar.
    Fail outside either ``except`` block so no caught exception is retained as
    ``__context__`` on the public error.
    """

    canonical: object = _ENUM_CONVERSION_FAILED
    if _actual_type_derives_from(value, str):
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


def _canonical_enum_tuple(
    value: object,
    enum_type: type[_StrEnumT],
    label: str,
) -> tuple[_StrEnumT, ...]:
    if type(value) is not tuple or len(value) > len(enum_type):
        raise TypeError(f"{label} must be a bounded immutable tuple")
    result = tuple(
        _canonical_enum(
            item,
            enum_type,
            f"{label} contains an unsupported value",
        )
        for item in value
    )
    if len(set(result)) != len(result):
        raise ValueError(f"{label} must not contain duplicates")
    if result != tuple(sorted(result, key=str)):
        raise ValueError(f"{label} must use deterministic order")
    return result


def _dynamic_envelope(
    *,
    run_id: object,
    generation: object,
    sim_tick: object,
    sim_time_s: object,
    sequence: object,
    captured_monotonic_ns: object,
) -> tuple[str, int, int, float, int, int]:
    sim_time = _finite_float(sim_time_s, "geometry snapshot sim_time_s")
    if sim_time < 0.0:
        raise ValueError("geometry snapshot sim_time_s must be finite and non-negative")
    return (
        _run_id(run_id, "geometry snapshot run_id"),
        _positive_int(generation, "geometry snapshot generation"),
        _positive_int(sim_tick, "geometry snapshot sim_tick", allow_zero=True),
        sim_time,
        _positive_int(sequence, "geometry snapshot sequence"),
        _positive_int(captured_monotonic_ns, "geometry snapshot captured_monotonic_ns"),
    )


def _set_dynamic_envelope(value: object) -> None:
    fields = (
        "run_id",
        "generation",
        "sim_tick",
        "sim_time_s",
        "sequence",
        "captured_monotonic_ns",
    )
    canonical = _dynamic_envelope(**{field: getattr(value, field) for field in fields})
    for field, item in zip(fields, canonical, strict=True):
        object.__setattr__(value, field, item)


class GeometryPurpose(StrEnum):
    COLLISION = "collision"
    PLANNING_PROXY = "planning_proxy"
    VISUAL = "visual"


class GeometryRepresentation(StrEnum):
    BOX = "box"
    CAPSULE = "capsule"
    COMPOUND = "compound"
    CONVEX_MESH = "convex_mesh"
    CYLINDER = "cylinder"
    HEIGHTFIELD = "heightfield"
    HALFSPACE = "halfspace"
    SDF = "sdf"
    SPHERE = "sphere"
    TRIANGLE_MESH = "triangle_mesh"
    VOXEL = "voxel"


class GeometryMotionClass(StrEnum):
    DYNAMIC = "dynamic"
    KINEMATIC = "kinematic"
    STATIC = "static"


class GeometryStorageKind(StrEnum):
    INLINE = "inline"
    MMAP = "mmap"
    PROVIDER_STREAM = "provider_stream"
    READONLY_FILE = "readonly_file"
    SHARED_MEMORY = "shared_memory"


class GeometryLocatorScheme(StrEnum):
    INLINE = "fastsim-inline"
    MMAP = "fastsim-mmap"
    PROVIDER_STREAM = "fastsim-provider-stream"
    READONLY_FILE = "fastsim-readonly"
    SHARED_MEMORY = "fastsim-shared-memory"


class GeometryAxis(StrEnum):
    X = "x"
    Y = "y"
    Z = "z"


class SignedGeometryAxis(StrEnum):
    NEGATIVE_X = "-x"
    NEGATIVE_Y = "-y"
    NEGATIVE_Z = "-z"
    POSITIVE_X = "+x"
    POSITIVE_Y = "+y"
    POSITIVE_Z = "+z"


class GeometryDType(StrEnum):
    FLOAT32 = "float32"
    FLOAT64 = "float64"
    INT32 = "int32"
    INT64 = "int64"
    UINT16 = "uint16"
    UINT32 = "uint32"
    UINT64 = "uint64"
    UINT8 = "uint8"


_DTYPE_BYTE_WIDTH = {
    GeometryDType.FLOAT32: 4,
    GeometryDType.FLOAT64: 8,
    GeometryDType.INT32: 4,
    GeometryDType.INT64: 8,
    GeometryDType.UINT16: 2,
    GeometryDType.UINT32: 4,
    GeometryDType.UINT64: 8,
    GeometryDType.UINT8: 1,
}


class GeometryContentProfile(StrEnum):
    """Closed, versioned byte layouts supported by ``scene.geometry@2``.

    Every profile is headerless, C-contiguous, and little-endian.  Consequently
    ``byte_size`` is both the encoded payload size and the decoded array size in
    version 1; compressed/container formats require a future profile or service
    version instead of being guessed from an arbitrary format string.
    """

    HEIGHTFIELD_DENSE_RAW_LE_V1 = "fastsim.heightfield.dense-raw-le/1"
    MESH_RAW_LE_V1 = "fastsim.mesh.raw-le/1"
    SDF_DENSE_RAW_LE_V1 = "fastsim.sdf.dense-raw-le/1"
    VOXEL_DENSE_RAW_LE_V1 = "fastsim.voxel.dense-raw-le/1"


class GeometrySdfSignConvention(StrEnum):
    NEGATIVE_INSIDE = "negative_inside"


class GeometryVoxelValueSemantics(StrEnum):
    ZERO_FREE_NONZERO_OCCUPIED = "zero_free_nonzero_occupied"


_RESOURCE_REPRESENTATIONS = frozenset(
    {
        GeometryRepresentation.CONVEX_MESH,
        GeometryRepresentation.HEIGHTFIELD,
        GeometryRepresentation.SDF,
        GeometryRepresentation.TRIANGLE_MESH,
        GeometryRepresentation.VOXEL,
    }
)
_INLINE_REPRESENTATIONS = frozenset(set(GeometryRepresentation) - _RESOURCE_REPRESENTATIONS)
_PROFILE_REPRESENTATIONS = {
    GeometryContentProfile.HEIGHTFIELD_DENSE_RAW_LE_V1: frozenset({GeometryRepresentation.HEIGHTFIELD}),
    GeometryContentProfile.MESH_RAW_LE_V1: frozenset(
        {
            GeometryRepresentation.CONVEX_MESH,
            GeometryRepresentation.TRIANGLE_MESH,
        }
    ),
    GeometryContentProfile.SDF_DENSE_RAW_LE_V1: frozenset({GeometryRepresentation.SDF}),
    GeometryContentProfile.VOXEL_DENSE_RAW_LE_V1: frozenset({GeometryRepresentation.VOXEL}),
}


def _canonical_dtype(value: object, label: str) -> GeometryDType:
    return _canonical_enum(
        value,
        GeometryDType,
        f"{label} is unsupported",
    )


def _shape(value: object, rank: int, label: str) -> tuple[int, ...]:
    if (
        type(value) is not tuple
        or len(value) != rank
        or any(type(extent) is not int or not 0 < extent <= _SHAPE_EXTENT_LIMIT for extent in value)
    ):
        raise TypeError(f"{label} must be an exact rank-{rank} bounded positive integer shape")
    return value


def _checked_decoded_bytes(
    shape: tuple[int, ...],
    dtype: GeometryDType,
    label: str,
) -> int:
    """Compute a decoded byte count without overflowing the public bound."""

    byte_width = _DTYPE_BYTE_WIDTH[dtype]
    maximum_elements = GEOMETRY_RESOURCE_DECODED_LIMIT_BYTES // byte_width
    elements = 1
    for extent in shape:
        if elements > maximum_elements // extent:
            raise ValueError(f"{label} shape product exceeds the bounded decoded resource bytes")
        elements *= extent
    return elements * byte_width


@dataclass(frozen=True, slots=True)
class GeometryAxisConvention:
    """Fully specified portable basis convention for one resolved resource."""

    up_axis: SignedGeometryAxis
    forward_axis: SignedGeometryAxis
    handedness: str = "right_handed"

    def __post_init__(self) -> None:
        up = _canonical_enum(
            self.up_axis,
            SignedGeometryAxis,
            "geometry axis convention contains an unsupported signed axis",
        )
        forward = _canonical_enum(
            self.forward_axis,
            SignedGeometryAxis,
            "geometry axis convention contains an unsupported signed axis",
        )
        if up.value[-1] == forward.value[-1]:
            raise ValueError("geometry up and forward axes must use different dimensions")
        if type(self.handedness) is not str or self.handedness != "right_handed":
            raise ValueError("geometry resources must use a right-handed axis convention")
        object.__setattr__(self, "up_axis", up)
        object.__setattr__(self, "forward_axis", forward)


@dataclass(frozen=True, slots=True)
class MeshResourceSchema:
    """Raw mesh arrays: vertices first, then triangle indices.

    Both arrays are headerless C-order arrays.  Vertices have shape ``(N, 3)``
    in metres and use a floating dtype.  Triangle indices have shape ``(M, 3)``
    and use an unsigned integer dtype.  The profile fixes little-endian byte
    order; ``index_byte_offset`` is therefore the exact vertex byte count.
    """

    vertex_dtype: GeometryDType
    vertex_shape: tuple[int, int]
    index_dtype: GeometryDType
    index_shape: tuple[int, int]

    def __post_init__(self) -> None:
        vertex_dtype = _canonical_dtype(self.vertex_dtype, "mesh vertex_dtype")
        index_dtype = _canonical_dtype(self.index_dtype, "mesh index_dtype")
        if vertex_dtype not in {GeometryDType.FLOAT32, GeometryDType.FLOAT64}:
            raise ValueError("mesh vertex dtype must be float32 or float64")
        if index_dtype not in {
            GeometryDType.UINT16,
            GeometryDType.UINT32,
            GeometryDType.UINT64,
        }:
            raise ValueError("mesh index dtype must be an unsigned integer dtype")
        vertex_shape = _shape(self.vertex_shape, 2, "mesh vertex shape")
        index_shape = _shape(self.index_shape, 2, "mesh index shape")
        if vertex_shape[1] != 3 or index_shape[1] != 3:
            raise ValueError("mesh arrays must have exact N x 3 and M x 3 shapes")
        object.__setattr__(self, "vertex_dtype", vertex_dtype)
        object.__setattr__(self, "vertex_shape", vertex_shape)
        object.__setattr__(self, "index_dtype", index_dtype)
        object.__setattr__(self, "index_shape", index_shape)
        _ = self.decoded_byte_size

    @property
    def vertex_byte_size(self) -> int:
        return _checked_decoded_bytes(
            self.vertex_shape,
            self.vertex_dtype,
            "mesh vertex",
        )

    @property
    def index_byte_offset(self) -> int:
        return self.vertex_byte_size

    @property
    def index_byte_size(self) -> int:
        return _checked_decoded_bytes(
            self.index_shape,
            self.index_dtype,
            "mesh index",
        )

    @property
    def decoded_byte_size(self) -> int:
        vertex_bytes = self.vertex_byte_size
        index_bytes = self.index_byte_size
        if vertex_bytes > GEOMETRY_RESOURCE_DECODED_LIMIT_BYTES - index_bytes:
            raise ValueError("mesh decoded resource bytes exceed the bounded decoded resource bytes")
        return vertex_bytes + index_bytes


@dataclass(frozen=True, slots=True)
class SdfResourceSchema:
    """Dense SDF array with shape ``(X, Y, Z)`` and Z as the fastest axis."""

    dtype: GeometryDType
    shape_xyz: tuple[int, int, int]
    origin_xyz_m: tuple[float, float, float]
    cell_size_xyz_m: tuple[float, float, float]
    sign_convention: GeometrySdfSignConvention = GeometrySdfSignConvention.NEGATIVE_INSIDE

    def __post_init__(self) -> None:
        dtype = _canonical_dtype(self.dtype, "SDF grid dtype")
        if dtype not in {GeometryDType.FLOAT32, GeometryDType.FLOAT64}:
            raise ValueError("SDF grid dtype must be float32 or float64")
        sign = _canonical_enum(
            self.sign_convention,
            GeometrySdfSignConvention,
            "SDF sign convention is unsupported",
        )
        object.__setattr__(self, "dtype", dtype)
        object.__setattr__(self, "shape_xyz", _shape(self.shape_xyz, 3, "SDF grid shape"))
        object.__setattr__(
            self,
            "origin_xyz_m",
            _finite_vector(self.origin_xyz_m, 3, "SDF grid origin_xyz_m"),
        )
        object.__setattr__(
            self,
            "cell_size_xyz_m",
            _finite_vector(
                self.cell_size_xyz_m,
                3,
                "SDF grid cell_size_xyz_m",
                positive=True,
            ),
        )
        object.__setattr__(self, "sign_convention", sign)
        _ = self.decoded_byte_size

    @property
    def decoded_byte_size(self) -> int:
        return _checked_decoded_bytes(self.shape_xyz, self.dtype, "SDF grid")


@dataclass(frozen=True, slots=True)
class VoxelResourceSchema:
    """Dense uint8 occupancy grid shaped ``(X, Y, Z)``, Z fastest."""

    dtype: GeometryDType
    shape_xyz: tuple[int, int, int]
    origin_xyz_m: tuple[float, float, float]
    cell_size_xyz_m: tuple[float, float, float]
    value_semantics: GeometryVoxelValueSemantics = GeometryVoxelValueSemantics.ZERO_FREE_NONZERO_OCCUPIED

    def __post_init__(self) -> None:
        dtype = _canonical_dtype(self.dtype, "voxel grid dtype")
        if dtype is not GeometryDType.UINT8:
            raise ValueError("voxel grid dtype must be uint8")
        semantics = _canonical_enum(
            self.value_semantics,
            GeometryVoxelValueSemantics,
            "voxel value semantics is unsupported",
        )
        object.__setattr__(self, "dtype", dtype)
        object.__setattr__(self, "shape_xyz", _shape(self.shape_xyz, 3, "voxel grid shape"))
        object.__setattr__(
            self,
            "origin_xyz_m",
            _finite_vector(self.origin_xyz_m, 3, "voxel grid origin_xyz_m"),
        )
        object.__setattr__(
            self,
            "cell_size_xyz_m",
            _finite_vector(
                self.cell_size_xyz_m,
                3,
                "voxel grid cell_size_xyz_m",
                positive=True,
            ),
        )
        object.__setattr__(self, "value_semantics", semantics)
        _ = self.decoded_byte_size

    @property
    def decoded_byte_size(self) -> int:
        return _checked_decoded_bytes(self.shape_xyz, self.dtype, "voxel grid")


@dataclass(frozen=True, slots=True)
class HeightfieldResourceSchema:
    """Dense height samples shaped ``(Y, X)`` with X as the fastest axis."""

    dtype: GeometryDType
    shape_yx: tuple[int, int]
    origin_xy_m: tuple[float, float]
    spacing_xy_m: tuple[float, float]
    height_scale_m: float
    height_offset_m: float = 0.0

    def __post_init__(self) -> None:
        dtype = _canonical_dtype(self.dtype, "heightfield grid dtype")
        if dtype not in {GeometryDType.FLOAT32, GeometryDType.FLOAT64}:
            raise ValueError("heightfield grid dtype must be float32 or float64")
        object.__setattr__(self, "dtype", dtype)
        object.__setattr__(
            self,
            "shape_yx",
            _shape(self.shape_yx, 2, "heightfield grid shape"),
        )
        object.__setattr__(
            self,
            "origin_xy_m",
            _finite_vector(self.origin_xy_m, 2, "heightfield origin_xy_m"),
        )
        object.__setattr__(
            self,
            "spacing_xy_m",
            _finite_vector(
                self.spacing_xy_m,
                2,
                "heightfield spacing_xy_m",
                positive=True,
            ),
        )
        object.__setattr__(
            self,
            "height_scale_m",
            _finite_float(self.height_scale_m, "heightfield height_scale_m", positive=True),
        )
        object.__setattr__(
            self,
            "height_offset_m",
            _finite_float(self.height_offset_m, "heightfield height_offset_m"),
        )
        _ = self.decoded_byte_size

    @property
    def decoded_byte_size(self) -> int:
        return _checked_decoded_bytes(self.shape_yx, self.dtype, "heightfield grid")


GeometryResourceSchema: TypeAlias = (
    MeshResourceSchema | SdfResourceSchema | VoxelResourceSchema | HeightfieldResourceSchema
)


@dataclass(frozen=True, slots=True)
class AxisAlignedBoundingBox:
    """A finite AABB expressed in one explicitly named frame."""

    frame_id: str
    minimum_xyz_m: tuple[float, float, float]
    maximum_xyz_m: tuple[float, float, float]

    def __post_init__(self) -> None:
        object.__setattr__(self, "frame_id", _identifier(self.frame_id, "geometry AABB frame_id"))
        minimum = _finite_vector(self.minimum_xyz_m, 3, "geometry AABB minimum_xyz_m")
        maximum = _finite_vector(self.maximum_xyz_m, 3, "geometry AABB maximum_xyz_m")
        if any(low > high for low, high in zip(minimum, maximum, strict=True)):
            raise ValueError("geometry AABB minimum must not exceed maximum")
        object.__setattr__(self, "minimum_xyz_m", minimum)
        object.__setattr__(self, "maximum_xyz_m", maximum)


@dataclass(frozen=True, slots=True)
class CollisionFilterMetadata:
    """Portable collision-layer membership and allow-list metadata."""

    layer: str
    collides_with: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "layer", _identifier(self.layer, "collision layer"))
        object.__setattr__(
            self,
            "collides_with",
            _canonical_identifiers(
                self.collides_with,
                "collision filter collides_with",
                limit=_QUERY_ITEM_LIMIT,
            ),
        )


@dataclass(frozen=True, slots=True)
class InlineBox:
    size_xyz_m: tuple[float, float, float]
    representation: GeometryRepresentation = GeometryRepresentation.BOX

    def __post_init__(self) -> None:
        representation = _canonical_enum(
            self.representation,
            GeometryRepresentation,
            "InlineBox representation must be box",
        )
        if representation is not GeometryRepresentation.BOX:
            raise ValueError("InlineBox representation must be box")
        object.__setattr__(self, "representation", representation)
        object.__setattr__(
            self,
            "size_xyz_m",
            _finite_vector(self.size_xyz_m, 3, "inline box size_xyz_m", positive=True),
        )


@dataclass(frozen=True, slots=True)
class InlineSphere:
    radius_m: float
    representation: GeometryRepresentation = GeometryRepresentation.SPHERE

    def __post_init__(self) -> None:
        representation = _canonical_enum(
            self.representation,
            GeometryRepresentation,
            "InlineSphere representation must be sphere",
        )
        if representation is not GeometryRepresentation.SPHERE:
            raise ValueError("InlineSphere representation must be sphere")
        object.__setattr__(self, "representation", representation)
        object.__setattr__(self, "radius_m", _finite_float(self.radius_m, "inline sphere radius_m", positive=True))


@dataclass(frozen=True, slots=True)
class InlineCapsule:
    radius_m: float
    axial_length_m: float
    axis: GeometryAxis
    representation: GeometryRepresentation = GeometryRepresentation.CAPSULE

    def __post_init__(self) -> None:
        representation = _canonical_enum(
            self.representation,
            GeometryRepresentation,
            "InlineCapsule representation must be capsule",
        )
        if representation is not GeometryRepresentation.CAPSULE:
            raise ValueError("InlineCapsule representation must be capsule")
        object.__setattr__(self, "representation", representation)
        object.__setattr__(self, "radius_m", _finite_float(self.radius_m, "inline capsule radius_m", positive=True))
        object.__setattr__(
            self,
            "axial_length_m",
            _finite_float(self.axial_length_m, "inline capsule axial_length_m", positive=True),
        )
        object.__setattr__(
            self,
            "axis",
            _canonical_enum(
                self.axis,
                GeometryAxis,
                "inline capsule axis is unsupported",
            ),
        )


@dataclass(frozen=True, slots=True)
class InlineCylinder:
    radius_m: float
    axial_length_m: float
    axis: GeometryAxis
    representation: GeometryRepresentation = GeometryRepresentation.CYLINDER

    def __post_init__(self) -> None:
        representation = _canonical_enum(
            self.representation,
            GeometryRepresentation,
            "InlineCylinder representation must be cylinder",
        )
        if representation is not GeometryRepresentation.CYLINDER:
            raise ValueError("InlineCylinder representation must be cylinder")
        object.__setattr__(self, "representation", representation)
        object.__setattr__(self, "radius_m", _finite_float(self.radius_m, "inline cylinder radius_m", positive=True))
        object.__setattr__(
            self,
            "axial_length_m",
            _finite_float(self.axial_length_m, "inline cylinder axial_length_m", positive=True),
        )
        object.__setattr__(
            self,
            "axis",
            _canonical_enum(
                self.axis,
                GeometryAxis,
                "inline cylinder axis is unsupported",
            ),
        )


@dataclass(frozen=True, slots=True)
class InlineHalfspace:
    """Exact infinite half-space with local boundary ``z=0`` and solid ``z<=0``."""


InlinePrimitive: TypeAlias = InlineBox | InlineSphere | InlineCapsule | InlineCylinder


@dataclass(frozen=True, slots=True)
class GeometryLocalPose:
    """A frame-free geometry-local rigid transform.

    In ``InlineCompoundPart`` this value is exactly ``geometry_T_part``.  It is
    intentionally not a :class:`Pose`: a geometry-local coordinate system is
    not a public FrameCatalog node and therefore must not masquerade as one.
    """

    xyz_m: tuple[float, float, float]
    quat_xyzw: tuple[float, float, float, float]

    def __post_init__(self) -> None:
        xyz = _finite_vector(self.xyz_m, 3, "geometry-local xyz_m")
        quaternion = _finite_vector(self.quat_xyzw, 4, "geometry-local quat_xyzw")
        norm = math.sqrt(sum(component * component for component in quaternion))
        if norm <= 1.0e-12 or abs(norm - 1.0) > _QUATERNION_TOLERANCE:
            raise ValueError("geometry-local quat_xyzw must be a unit quaternion within 1e-4")
        normalized = tuple(component / norm for component in quaternion)
        sign = 1.0
        if normalized[3] < 0.0:
            sign = -1.0
        elif normalized[3] == 0.0:
            first_nonzero = next(
                (component for component in normalized[:3] if component != 0.0),
                0.0,
            )
            if first_nonzero < 0.0:
                sign = -1.0
        canonical_quaternion = tuple(0.0 if component * sign == 0.0 else component * sign for component in normalized)
        object.__setattr__(self, "xyz_m", xyz)
        object.__setattr__(self, "quat_xyzw", canonical_quaternion)


@dataclass(frozen=True, slots=True)
class InlineCompoundPart:
    """One primitive child in a bounded inline compound collider.

    ``local_pose`` is exactly ``geometry_T_part``.  It has no ``frame_id``
    because the geometry-local coordinate system is not a FrameCatalog node.
    """

    part_id: str
    local_pose: GeometryLocalPose
    scale_xyz: tuple[float, float, float]
    primitive: InlinePrimitive

    def __post_init__(self) -> None:
        object.__setattr__(self, "part_id", _identifier(self.part_id, "compound part ID"))
        if type(self.local_pose) is not GeometryLocalPose:
            raise TypeError("compound part local_pose must be an exact GeometryLocalPose")
        object.__setattr__(
            self,
            "scale_xyz",
            _finite_vector(self.scale_xyz, 3, "compound part scale_xyz", positive=True),
        )
        if type(self.primitive) not in (InlineBox, InlineSphere, InlineCapsule, InlineCylinder):
            raise TypeError("compound part primitive must be an exact inline primitive")


@dataclass(frozen=True, slots=True)
class InlineCompound:
    parts: tuple[InlineCompoundPart, ...]
    representation: GeometryRepresentation = GeometryRepresentation.COMPOUND

    def __post_init__(self) -> None:
        representation = _canonical_enum(
            self.representation,
            GeometryRepresentation,
            "InlineCompound representation must be compound",
        )
        if representation is not GeometryRepresentation.COMPOUND:
            raise ValueError("InlineCompound representation must be compound")
        object.__setattr__(self, "representation", representation)
        parts = _typed_tuple(
            self.parts,
            InlineCompoundPart,
            "inline compound parts",
            limit=_COMPOUND_PART_LIMIT,
        )
        if not parts:
            raise ValueError("inline compound must contain at least one primitive part")
        part_ids = tuple(part.part_id for part in parts)
        if len(set(part_ids)) != len(part_ids):
            raise ValueError("inline compound part IDs must be unique")
        if part_ids != tuple(sorted(part_ids)):
            raise ValueError("inline compound parts must use deterministic part ID order")


InlineGeometry: TypeAlias = InlinePrimitive | InlineCompound | InlineHalfspace


def aabb_intersects_halfspace(aabb: AxisAlignedBoundingBox, parent_frame_T_halfspace: Pose) -> bool:
    """Return exact analytic intersection with an oriented infinite half-space.

    The AABB and pose must use the same frame.  Local ``+Z`` is the outward
    normal, so a point is occupied exactly when ``normal · (point-origin) <= 0``.
    """

    if type(aabb) is not AxisAlignedBoundingBox or type(parent_frame_T_halfspace) is not Pose:
        raise TypeError("half-space intersection requires exact AABB and Pose values")
    if aabb.frame_id != parent_frame_T_halfspace.frame_id:
        raise ValueError("half-space pose and AABB must use the same explicit frame")
    x, y, z, w = parent_frame_T_halfspace.quat_xyzw
    normal = (
        2.0 * (x * z + w * y),
        2.0 * (y * z - w * x),
        1.0 - 2.0 * (x * x + y * y),
    )
    support_min = tuple(
        low if component >= 0.0 else high
        for component, low, high in zip(
            normal,
            aabb.minimum_xyz_m,
            aabb.maximum_xyz_m,
            strict=True,
        )
    )
    minimum_signed_distance = sum(
        component * (coordinate - origin)
        for component, coordinate, origin in zip(
            normal,
            support_min,
            parent_frame_T_halfspace.xyz_m,
            strict=True,
        )
    )
    return minimum_signed_distance <= 0.0


@dataclass(frozen=True, slots=True)
class GeometryCatalogEntry:
    """One path-free collision, visual, or planning geometry fact.

    ``local_pose`` is ``parent_frame_T_geometry``; its ``frame_id`` is the
    owning entity/link frame selected by the provider.  Compound child poses
    are frame-free ``geometry_T_part`` values.
    """

    geometry_id: str
    entity_id: str
    link_id: str | None
    purpose: GeometryPurpose
    representation: GeometryRepresentation
    local_pose: Pose
    scale_xyz: tuple[float, float, float]
    motion_class: GeometryMotionClass
    collision_filter: CollisionFilterMetadata
    provenance_sha256: str
    resource_id: str | None = None
    sha256: str | None = None
    content_profile: GeometryContentProfile | None = None
    inline: InlineGeometry | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "geometry_id", _identifier(self.geometry_id, "geometry ID"))
        object.__setattr__(self, "entity_id", _identifier(self.entity_id, "geometry entity_id"))
        if self.link_id is not None:
            object.__setattr__(self, "link_id", _identifier(self.link_id, "geometry link_id"))
        purpose = _canonical_enum(
            self.purpose,
            GeometryPurpose,
            "geometry entry contains an unsupported enum value",
        )
        representation = _canonical_enum(
            self.representation,
            GeometryRepresentation,
            "geometry entry contains an unsupported enum value",
        )
        motion_class = _canonical_enum(
            self.motion_class,
            GeometryMotionClass,
            "geometry entry contains an unsupported enum value",
        )
        object.__setattr__(self, "purpose", purpose)
        object.__setattr__(self, "representation", representation)
        object.__setattr__(self, "motion_class", motion_class)
        if type(self.local_pose) is not Pose:
            raise TypeError("geometry local_pose must be an exact Pose")
        object.__setattr__(
            self,
            "scale_xyz",
            _finite_vector(self.scale_xyz, 3, "geometry scale_xyz", positive=True),
        )
        if type(self.collision_filter) is not CollisionFilterMetadata:
            raise TypeError("geometry collision_filter must be exact portable metadata")
        object.__setattr__(
            self,
            "provenance_sha256",
            _sha256(self.provenance_sha256, "geometry provenance_sha256"),
        )

        inline_types = (InlineBox, InlineSphere, InlineCapsule, InlineCylinder, InlineCompound, InlineHalfspace)
        if self.inline is not None and type(self.inline) not in inline_types:
            raise TypeError("geometry inline must be an exact inline primitive or compound")
        resource_present = self.resource_id is not None or self.sha256 is not None
        if resource_present and (self.resource_id is None or self.sha256 is None):
            raise ValueError("geometry resource_id and sha256 must either both be present or both be absent")
        if resource_present:
            object.__setattr__(self, "resource_id", _identifier(self.resource_id, "geometry resource_id"))
            object.__setattr__(self, "sha256", _sha256(self.sha256, "geometry sha256"))
            profile = _canonical_enum(
                self.content_profile,
                GeometryContentProfile,
                "resource-backed geometry requires a supported v1 content profile",
            )
            if representation not in _PROFILE_REPRESENTATIONS[profile]:
                raise ValueError("geometry representation does not match its catalog content profile")
            object.__setattr__(self, "content_profile", profile)
        elif self.content_profile is not None:
            raise ValueError("inline geometry cannot declare a resource content profile")
        if resource_present == (self.inline is not None):
            raise ValueError("geometry must declare exactly one resource identity or inline shape")

        inline_representations = {
            GeometryRepresentation.BOX,
            GeometryRepresentation.CAPSULE,
            GeometryRepresentation.COMPOUND,
            GeometryRepresentation.CYLINDER,
            GeometryRepresentation.HALFSPACE,
            GeometryRepresentation.SPHERE,
        }
        if representation in inline_representations:
            if representation is GeometryRepresentation.HALFSPACE:
                if type(self.inline) is not InlineHalfspace:
                    raise ValueError("halfspace geometry requires exact InlineHalfspace parameters")
                if self.scale_xyz != (1.0, 1.0, 1.0):
                    raise ValueError("halfspace geometry scale_xyz must be exact unit scale")
            else:
                inline = self.inline
                if inline is None or type(inline) is InlineHalfspace:
                    raise ValueError("inline geometry must exactly match the declared representation")
                inline_shape = cast(InlinePrimitive | InlineCompound, inline)
                if inline_shape.representation is not representation:
                    raise ValueError("inline geometry must exactly match the declared representation")
        elif not resource_present:
            raise ValueError("mesh, field, voxel, and heightfield geometry require a digest-pinned resource")

    @property
    def resolution_key(self) -> tuple[str, GeometryRepresentation, str] | None:
        """Return the exact immutable resource-cache key, or ``None`` for inline shapes."""

        if self.sha256 is None:
            return None
        return self.geometry_id, self.representation, self.sha256


@dataclass(frozen=True, slots=True)
class GeometryQuery:
    """Bounded deterministic intersection filter shared by geometry reads."""

    entity_ids: tuple[str, ...] = ()
    aabb: AxisAlignedBoundingBox | None = None
    motion_classes: tuple[GeometryMotionClass, ...] = ()
    collision_layers: tuple[str, ...] = ()
    purposes: tuple[GeometryPurpose, ...] = ()
    representations: tuple[GeometryRepresentation, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "entity_ids",
            _canonical_identifiers(self.entity_ids, "geometry query entity_ids", limit=_QUERY_ITEM_LIMIT),
        )
        if self.aabb is not None and type(self.aabb) is not AxisAlignedBoundingBox:
            raise TypeError("geometry query aabb must be an exact AxisAlignedBoundingBox or None")
        object.__setattr__(
            self,
            "motion_classes",
            _canonical_enum_tuple(self.motion_classes, GeometryMotionClass, "geometry query motion_classes"),
        )
        object.__setattr__(
            self,
            "collision_layers",
            _canonical_identifiers(
                self.collision_layers,
                "geometry query collision_layers",
                limit=_QUERY_ITEM_LIMIT,
            ),
        )
        object.__setattr__(
            self,
            "purposes",
            _canonical_enum_tuple(self.purposes, GeometryPurpose, "geometry query purposes"),
        )
        object.__setattr__(
            self,
            "representations",
            _canonical_enum_tuple(
                self.representations,
                GeometryRepresentation,
                "geometry query representations",
            ),
        )


@dataclass(frozen=True, slots=True)
class GeometryCapabilities:
    """Exact service capabilities; callers must fail closed outside this set."""

    representations: tuple[GeometryRepresentation, ...]
    storage_kinds: tuple[GeometryStorageKind, ...]
    content_profiles: tuple[GeometryContentProfile, ...]
    max_catalog_entries: int
    max_subscription_capacity: int
    max_resource_bytes: int
    max_decoded_resource_bytes: int
    supports_structural_deltas: bool
    supports_transform_deltas: bool

    def __post_init__(self) -> None:
        representations = _canonical_enum_tuple(
            self.representations,
            GeometryRepresentation,
            "geometry capabilities representations",
        )
        storage_kinds = _canonical_enum_tuple(
            self.storage_kinds,
            GeometryStorageKind,
            "geometry capabilities storage_kinds",
        )
        content_profiles = _canonical_enum_tuple(
            self.content_profiles,
            GeometryContentProfile,
            "geometry capabilities content_profiles",
        )
        if not representations or not storage_kinds:
            raise ValueError("geometry capabilities must expose at least one representation and storage kind")
        resource_representations = set(representations).intersection(_RESOURCE_REPRESENTATIONS)
        advertised_profile_representations = {
            representation for profile in content_profiles for representation in _PROFILE_REPRESENTATIONS[profile]
        }
        if resource_representations - advertised_profile_representations:
            raise ValueError(
                "geometry capabilities must advertise a compatible content profile for every resource representation"
            )
        if any(
            not _PROFILE_REPRESENTATIONS[profile].intersection(resource_representations) for profile in content_profiles
        ):
            raise ValueError(
                "geometry capabilities content profiles must apply to an advertised resource representation"
            )
        object.__setattr__(self, "representations", representations)
        object.__setattr__(self, "storage_kinds", storage_kinds)
        object.__setattr__(self, "content_profiles", content_profiles)
        object.__setattr__(
            self,
            "max_catalog_entries",
            _positive_int(self.max_catalog_entries, "geometry capabilities max_catalog_entries"),
        )
        if self.max_catalog_entries > _CATALOG_ITEM_LIMIT:
            raise ValueError(f"geometry capabilities max_catalog_entries cannot exceed {_CATALOG_ITEM_LIMIT}")
        object.__setattr__(
            self,
            "max_subscription_capacity",
            _positive_int(self.max_subscription_capacity, "geometry capabilities max_subscription_capacity"),
        )
        if self.max_subscription_capacity > _SUBSCRIPTION_CAPACITY_LIMIT:
            raise ValueError(
                f"geometry capabilities max_subscription_capacity cannot exceed {_SUBSCRIPTION_CAPACITY_LIMIT}"
            )
        object.__setattr__(
            self,
            "max_resource_bytes",
            _positive_int(self.max_resource_bytes, "geometry capabilities max_resource_bytes"),
        )
        object.__setattr__(
            self,
            "max_decoded_resource_bytes",
            _positive_int(
                self.max_decoded_resource_bytes,
                "geometry capabilities max_decoded_resource_bytes",
            ),
        )
        if self.max_decoded_resource_bytes > GEOMETRY_RESOURCE_DECODED_LIMIT_BYTES:
            raise ValueError("geometry capabilities max_decoded_resource_bytes exceeds the v1 profile decoded bound")
        if self.max_resource_bytes < self.max_decoded_resource_bytes:
            raise ValueError("raw v1 content profiles require max_resource_bytes to cover max_decoded_resource_bytes")
        for field_name in ("supports_structural_deltas", "supports_transform_deltas"):
            if type(getattr(self, field_name)) is not bool:
                raise TypeError(f"geometry capabilities {field_name} must be an exact boolean")

    def supports(self, representation: GeometryRepresentation | str) -> bool:
        """Return exact availability; this method never chooses a fallback representation."""

        try:
            requested = _canonical_enum(
                representation,
                GeometryRepresentation,
                "geometry representation is unsupported",
            )
        except ValueError:
            return False
        return requested in self.representations

    def supports_content(
        self,
        representation: GeometryRepresentation | str,
        profile: GeometryContentProfile | str,
    ) -> bool:
        """Preflight one exact representation/profile pair without fallback."""

        try:
            requested_representation = _canonical_enum(
                representation,
                GeometryRepresentation,
                "geometry representation is unsupported",
            )
            requested_profile = _canonical_enum(
                profile,
                GeometryContentProfile,
                "geometry content profile is unsupported",
            )
        except ValueError:
            return False
        return (
            requested_representation in self.representations
            and requested_profile in self.content_profiles
            and requested_representation in _PROFILE_REPRESENTATIONS[requested_profile]
        )


@dataclass(frozen=True, slots=True)
class GeometryCatalogSnapshot:
    """Path-free deterministic structural geometry for one generation."""

    run_id: str
    plan_digest: str
    generation: int
    world_revision: int
    catalog_revision: int
    geometry_revision: int
    content_sha256: str
    entries: tuple[GeometryCatalogEntry, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _run_id(self.run_id, "geometry catalog run_id"))
        object.__setattr__(
            self,
            "plan_digest",
            _sha256(self.plan_digest, "geometry catalog plan_digest"),
        )
        object.__setattr__(self, "generation", _positive_int(self.generation, "geometry catalog generation"))
        object.__setattr__(
            self,
            "world_revision",
            _positive_int(self.world_revision, "geometry catalog world_revision"),
        )
        object.__setattr__(
            self,
            "catalog_revision",
            _positive_int(self.catalog_revision, "geometry catalog catalog_revision"),
        )
        object.__setattr__(
            self,
            "geometry_revision",
            _positive_int(self.geometry_revision, "geometry catalog geometry_revision"),
        )
        object.__setattr__(
            self,
            "content_sha256",
            _sha256(self.content_sha256, "geometry catalog content_sha256"),
        )
        entries = _typed_tuple(
            self.entries,
            GeometryCatalogEntry,
            "geometry catalog entries",
            limit=_CATALOG_ITEM_LIMIT,
        )
        geometry_ids = tuple(entry.geometry_id for entry in entries)
        if len(set(geometry_ids)) != len(geometry_ids):
            raise ValueError("geometry catalog geometry IDs must be unique")
        if geometry_ids != tuple(sorted(geometry_ids)):
            raise ValueError("geometry catalog entries must use deterministic geometry ID order")


@dataclass(frozen=True, slots=True)
class ScopedResourceLocator:
    """Opaque provider-scoped locator; never a filesystem path or native handle."""

    scheme: GeometryLocatorScheme
    opaque_id: str

    def __post_init__(self) -> None:
        scheme = _canonical_enum(
            self.scheme,
            GeometryLocatorScheme,
            "geometry resource locator scheme is unsupported",
        )
        object.__setattr__(self, "scheme", scheme)
        object.__setattr__(
            self,
            "opaque_id",
            _opaque_identifier(self.opaque_id, "geometry resource locator opaque_id"),
        )


@dataclass(frozen=True, slots=True)
class GeometryResourceLeaseDescriptor:
    """Portable metadata for one digest-verified read-only resource lease.

    The v1 resource profiles deliberately support only closed raw little-endian encodings.
    ``byte_size`` is the encoded byte length and must exactly equal
    ``schema.decoded_byte_size``.  A future compressed encoding must introduce
    another explicit profile with its own encoded/decoded relationship.
    """

    run_id: str
    plan_digest: str
    generation: int
    catalog_revision: int
    geometry_revision: int
    catalog_content_sha256: str
    lease_token: str
    resource_id: str
    geometry_id: str
    representation: GeometryRepresentation
    storage_kind: GeometryStorageKind
    locator: ScopedResourceLocator
    format: GeometryContentProfile
    units: str
    axis_convention: GeometryAxisConvention
    schema: GeometryResourceSchema
    byte_size: int
    sha256: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _run_id(self.run_id, "geometry resource run_id"))
        object.__setattr__(
            self,
            "plan_digest",
            _sha256(self.plan_digest, "geometry resource plan_digest"),
        )
        object.__setattr__(self, "generation", _positive_int(self.generation, "geometry resource generation"))
        object.__setattr__(
            self,
            "catalog_revision",
            _positive_int(self.catalog_revision, "geometry resource catalog_revision"),
        )
        object.__setattr__(
            self,
            "geometry_revision",
            _positive_int(self.geometry_revision, "geometry resource geometry_revision"),
        )
        object.__setattr__(
            self,
            "catalog_content_sha256",
            _sha256(self.catalog_content_sha256, "geometry resource catalog_content_sha256"),
        )
        object.__setattr__(
            self,
            "lease_token",
            _opaque_identifier(self.lease_token, "geometry resource lease_token"),
        )
        object.__setattr__(self, "resource_id", _identifier(self.resource_id, "geometry resource_id"))
        object.__setattr__(self, "geometry_id", _identifier(self.geometry_id, "geometry resource geometry_id"))
        representation = _canonical_enum(
            self.representation,
            GeometryRepresentation,
            "geometry resource contains an unsupported representation or storage kind",
        )
        storage_kind = _canonical_enum(
            self.storage_kind,
            GeometryStorageKind,
            "geometry resource contains an unsupported representation or storage kind",
        )
        object.__setattr__(self, "representation", representation)
        object.__setattr__(self, "storage_kind", storage_kind)
        if representation in _INLINE_REPRESENTATIONS:
            raise ValueError("inline catalog representations cannot produce a resource lease descriptor")
        if storage_kind is GeometryStorageKind.INLINE:
            raise ValueError("inline catalog storage cannot produce a resource lease descriptor")
        if type(self.locator) is not ScopedResourceLocator:
            raise TypeError("geometry resource locator must be an exact scoped locator")
        expected_scheme = {
            GeometryStorageKind.INLINE: GeometryLocatorScheme.INLINE,
            GeometryStorageKind.MMAP: GeometryLocatorScheme.MMAP,
            GeometryStorageKind.PROVIDER_STREAM: GeometryLocatorScheme.PROVIDER_STREAM,
            GeometryStorageKind.READONLY_FILE: GeometryLocatorScheme.READONLY_FILE,
            GeometryStorageKind.SHARED_MEMORY: GeometryLocatorScheme.SHARED_MEMORY,
        }[storage_kind]
        if self.locator.scheme is not expected_scheme:
            raise ValueError("geometry resource locator scheme must match storage_kind")
        profile = _canonical_enum(
            self.format,
            GeometryContentProfile,
            "geometry resource format is not a supported v1 content profile",
        )
        if representation not in _PROFILE_REPRESENTATIONS[profile]:
            raise ValueError("geometry resource representation does not match its content profile")
        object.__setattr__(self, "format", profile)
        if type(self.units) is not str or self.units != "m":
            raise ValueError("geometry resource units must be SI metres")
        if type(self.axis_convention) is not GeometryAxisConvention:
            raise TypeError("geometry resource axis_convention must be exact portable metadata")
        schema_types = {
            GeometryContentProfile.HEIGHTFIELD_DENSE_RAW_LE_V1: HeightfieldResourceSchema,
            GeometryContentProfile.MESH_RAW_LE_V1: MeshResourceSchema,
            GeometryContentProfile.SDF_DENSE_RAW_LE_V1: SdfResourceSchema,
            GeometryContentProfile.VOXEL_DENSE_RAW_LE_V1: VoxelResourceSchema,
        }
        expected_schema = schema_types[profile]
        if type(self.schema) is not expected_schema:
            raise TypeError("geometry resource content profile requires exact schema metadata")
        size = _bounded_non_negative_int(self.byte_size, "geometry resource byte_size", upper=_BYTE_SIZE_LIMIT)
        decoded_size = self.schema.decoded_byte_size
        if size != decoded_size:
            raise ValueError("raw v1 geometry resource byte_size must equal its declared decoded array bytes")
        object.__setattr__(self, "byte_size", size)
        object.__setattr__(self, "sha256", _sha256(self.sha256, "geometry resource sha256"))

    @property
    def decoded_byte_size(self) -> int:
        return self.schema.decoded_byte_size

    @property
    def vertex_dtype(self) -> GeometryDType | None:
        return self.schema.vertex_dtype if type(self.schema) is MeshResourceSchema else None

    @property
    def vertex_shape(self) -> tuple[int, int] | None:
        return self.schema.vertex_shape if type(self.schema) is MeshResourceSchema else None

    @property
    def index_dtype(self) -> GeometryDType | None:
        return self.schema.index_dtype if type(self.schema) is MeshResourceSchema else None

    @property
    def index_shape(self) -> tuple[int, int] | None:
        return self.schema.index_shape if type(self.schema) is MeshResourceSchema else None

    @property
    def resolution_key(self) -> tuple[str, GeometryRepresentation, str]:
        """The only valid immutable cache identity for this resource."""

        return self.geometry_id, self.representation, self.sha256

    def read_span(self, offset: int = 0, length: int | None = None) -> tuple[int, int]:
        """Validate and canonicalize one bounded portable read span.

        ``offset`` and ``length`` must be exact built-in integers.  A ``None``
        length means "up to the per-call limit", not "allocate the rest of an
        arbitrarily large resource".  Callers advance the returned span to
        consume larger resources in bounded chunks.
        """

        if type(offset) is not int or not 0 <= offset <= self.byte_size:
            raise ValueError("geometry resource read offset must be an exact integer within byte_size")
        remaining = self.byte_size - offset
        if length is None:
            return offset, min(remaining, GEOMETRY_RESOURCE_READ_LIMIT_BYTES)
        if type(length) is not int or not 0 <= length <= GEOMETRY_RESOURCE_READ_LIMIT_BYTES:
            raise ValueError("geometry resource read length must be a bounded non-negative exact integer")
        if length > remaining:
            raise ValueError("geometry resource read span exceeds byte_size")
        return offset, length


@dataclass(frozen=True, slots=True)
class GeometryResourceReadRequest:
    """One ordered, bounded byte-span request within a resolved batch."""

    geometry_id: str
    offset: int = 0
    length: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "geometry_id", _identifier(self.geometry_id, "geometry read geometry_id"))
        object.__setattr__(
            self,
            "offset",
            _bounded_non_negative_int(
                self.offset,
                "geometry read offset",
                upper=_BYTE_SIZE_LIMIT,
            ),
        )
        if self.length is not None:
            object.__setattr__(
                self,
                "length",
                _bounded_non_negative_int(
                    self.length,
                    "geometry read length",
                    upper=GEOMETRY_RESOURCE_READ_LIMIT_BYTES,
                ),
            )


@dataclass(frozen=True, slots=True)
class GeometryResourceReadResult:
    """One immutable payload result in the exact order requested by a caller."""

    request: GeometryResourceReadRequest
    data: bytes

    def __post_init__(self) -> None:
        if type(self.request) is not GeometryResourceReadRequest:
            raise TypeError("geometry read result request must be an exact contract value")
        if type(self.data) is not bytes:
            raise TypeError("geometry read result data must be exact immutable bytes")
        if len(self.data) > GEOMETRY_RESOURCE_READ_LIMIT_BYTES:
            raise ValueError("geometry read result exceeds the per-span byte limit")
        if self.request.length is not None and len(self.data) != self.request.length:
            raise ValueError("geometry read result length differs from its request")

    @property
    def geometry_id(self) -> str:
        return self.request.geometry_id

    @property
    def offset(self) -> int:
        return self.request.offset


@runtime_checkable
class ResolvedGeometryResource(Protocol):
    """Live provider-owned lease around an immutable resource descriptor.

    ``read`` returns an exact immutable ``bytes`` chunk and must enforce
    :meth:`GeometryResourceLeaseDescriptor.read_span`.  It never exposes a
    filesystem path, shared-memory object, mmap, file object, native handle, or
    mutable buffer.  A provider invalidates every retained lease on service
    revocation or generation reset.  ``descriptor`` and ``read`` after
    revocation or close must raise ``RESOURCE_LEASE_REVOKED``.  ``closed`` and
    idempotent ``close`` remain available for lifecycle cleanup.
    """

    @property
    def descriptor(self) -> GeometryResourceLeaseDescriptor: ...

    @property
    def closed(self) -> bool: ...

    def read(self, offset: int = 0, length: int | None = None) -> bytes: ...

    def close(self) -> None: ...


@runtime_checkable
class ResolvedGeometryResourceBatch(Protocol):
    """Generation-scoped lease over ordered immutable geometry resources.

    ``descriptors`` is shared by lightweight aliases of the same compiled
    batch.  ``read`` addresses one member by geometry ID without exposing a
    native handle or requiring one Python lease object per resource.
    ``read_many`` validates the complete request before one provider batch
    operation.  Results preserve request order; exact duplicate spans retain
    duplicate logical results while providers may read their native bytes once.
    Logical result bytes, including duplicates, must fit ``max_total_bytes``;
    callers split larger worlds into bounded batches.  High-rate callers should
    compile and retain one immutable request tuple per static catalog revision;
    providers may reuse its validated spans and immutable results by identity.
    Rebuilding an equivalent tuple may reuse immutable results after O(N)
    type/content validation. Every hit still enforces the caller's byte budget
    and current resource validity; dynamic poses are obtained separately.
    """

    @property
    def descriptors(self) -> tuple[GeometryResourceLeaseDescriptor, ...]: ...

    @property
    def closed(self) -> bool: ...

    def read(
        self,
        geometry_id: str,
        offset: int = 0,
        length: int | None = None,
    ) -> bytes: ...

    def read_many(
        self,
        requests: tuple[GeometryResourceReadRequest, ...],
        *,
        max_total_bytes: int = GEOMETRY_RESOURCE_BATCH_READ_LIMIT_BYTES,
    ) -> tuple[GeometryResourceReadResult, ...]: ...

    def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class GeometryTransform:
    """One geometry pose expressed in its enclosing snapshot's world frame."""

    geometry_id: str
    world_pose: Pose

    def __post_init__(self) -> None:
        object.__setattr__(self, "geometry_id", _identifier(self.geometry_id, "geometry transform geometry_id"))
        if type(self.world_pose) is not Pose:
            raise TypeError("geometry transform world_pose must be an exact Pose")


@dataclass(frozen=True, slots=True)
class GeometryAttachmentRecord:
    """Compact attachment relation for planner collision-world mirrors."""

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
            object.__setattr__(self, field_name, _identifier(getattr(self, field_name), field_name))
        for field_name in ("parent_link_id", "child_link_id"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _identifier(value, field_name))
        if type(self.parent_T_child) is not Pose:
            raise TypeError("geometry attachment parent_T_child must be an exact Pose")
        if self.parent_entity_id == self.child_entity_id:
            raise ValueError("a geometry attachment must connect two different entities")
        if self.parent_T_child.frame_id != self.parent_frame_id:
            raise ValueError("geometry attachment parent_T_child must be expressed in parent_frame_id")
        if self.parent_frame_id == self.child_frame_id and (
            self.parent_T_child.xyz_m != (0.0, 0.0, 0.0) or self.parent_T_child.quat_xyzw != (0.0, 0.0, 0.0, 1.0)
        ):
            raise ValueError("geometry attachment self-frame transform must be canonical identity")
        object.__setattr__(
            self,
            "geometry_ids",
            _canonical_identifiers(
                self.geometry_ids,
                "geometry attachment geometry_ids",
                limit=_CATALOG_ITEM_LIMIT,
            ),
        )
        if not self.geometry_ids:
            raise ValueError("geometry attachment must reference at least one geometry ID")


def _validate_attachment_relations(
    attachments: tuple[GeometryAttachmentRecord, ...],
    *,
    known_geometry_ids: frozenset[str] | None = None,
    geometry_owners: dict[str, tuple[str, str | None]] | None = None,
) -> None:
    """Reject dangling geometry and contradictory catalog ownership.

    Attachments are constraint facts, not an ownership tree.  Multiple records
    may therefore name one child or geometry, including closed chains.
    """

    for attachment in attachments:
        for geometry_id in attachment.geometry_ids:
            if known_geometry_ids is not None and geometry_id not in known_geometry_ids:
                raise ValueError("attachment geometry must satisfy transform/catalog closure")
            if geometry_owners is not None:
                owner = geometry_owners.get(geometry_id)
                if owner is None:
                    raise ValueError("attachment geometry must satisfy catalog ownership closure")
                entity_id, link_id = owner
                if entity_id != attachment.child_entity_id:
                    raise ValueError("attachment geometry owner must equal child_entity_id")
                if attachment.child_link_id is not None and link_id != attachment.child_link_id:
                    raise ValueError("attachment geometry link owner must equal child_link_id")


@dataclass(frozen=True, slots=True)
class GeometryTransformSnapshot:
    """One committed transform/attachment view without geometry buffers."""

    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    sequence: int
    captured_monotonic_ns: int
    world_revision: int
    catalog_revision: int
    geometry_revision: int
    catalog_content_sha256: str
    transform_revision: int
    attachment_revision: int
    world_frame_id: str
    transforms: tuple[GeometryTransform, ...]
    attachments: tuple[GeometryAttachmentRecord, ...]

    def __post_init__(self) -> None:
        _set_dynamic_envelope(self)
        for field_name in (
            "world_revision",
            "catalog_revision",
            "geometry_revision",
            "transform_revision",
            "attachment_revision",
        ):
            object.__setattr__(
                self,
                field_name,
                _positive_int(getattr(self, field_name), f"geometry snapshot {field_name}"),
            )
        object.__setattr__(
            self,
            "catalog_content_sha256",
            _sha256(self.catalog_content_sha256, "geometry snapshot catalog_content_sha256"),
        )
        object.__setattr__(
            self,
            "world_frame_id",
            _identifier(self.world_frame_id, "geometry transform snapshot world_frame_id"),
        )
        transforms = _typed_tuple(
            self.transforms,
            GeometryTransform,
            "geometry transform snapshot transforms",
            limit=_CATALOG_ITEM_LIMIT,
        )
        attachments = _typed_tuple(
            self.attachments,
            GeometryAttachmentRecord,
            "geometry transform snapshot attachments",
            limit=_CATALOG_ITEM_LIMIT,
        )
        _require_unique_sorted(transforms, "geometry_id", "geometry transform snapshot transforms")
        _require_unique_sorted(attachments, "attachment_id", "geometry transform snapshot attachments")
        if any(transform.world_pose.frame_id != self.world_frame_id for transform in transforms):
            raise ValueError("geometry transform world_pose must use the snapshot's opaque world_frame_id")
        _validate_attachment_relations(
            attachments,
            known_geometry_ids=frozenset(transform.geometry_id for transform in transforms),
        )


def _require_unique_sorted(values: tuple[object, ...], attribute: str, label: str) -> None:
    identities = tuple(getattr(item, attribute) for item in values)
    if len(set(identities)) != len(identities):
        raise ValueError(f"{label} must use unique identifiers")
    if identities != tuple(sorted(identities)):
        raise ValueError(f"{label} must use deterministic identifier order")


class GeometryDeltaKind(StrEnum):
    RESYNC = "resync"
    STRUCTURAL = "structural"
    TRANSFORM = "transform"


@dataclass(frozen=True, slots=True)
class GeometryDelta:
    """Exactly one structural update, transform update, or terminal resync."""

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
    previous_geometry_revision: int
    geometry_revision: int
    previous_transform_revision: int
    transform_revision: int
    previous_attachment_revision: int
    attachment_revision: int
    world_frame_id: str
    kind: GeometryDeltaKind
    upserted_entries: tuple[GeometryCatalogEntry, ...] = ()
    removed_geometry_ids: tuple[str, ...] = ()
    transforms: tuple[GeometryTransform, ...] = ()
    attachments: tuple[GeometryAttachmentRecord, ...] = ()
    removed_attachment_ids: tuple[str, ...] = ()
    resync_required: bool = False

    def __post_init__(self) -> None:
        _set_dynamic_envelope(self)
        kind = _canonical_enum(
            self.kind,
            GeometryDeltaKind,
            "geometry delta kind is unsupported",
        )
        object.__setattr__(self, "kind", kind)
        base_sequence = _positive_int(self.base_sequence, "geometry delta base_sequence")
        if kind is not GeometryDeltaKind.RESYNC and self.sequence <= base_sequence:
            raise ValueError("geometry delta sequence must advance beyond base_sequence")
        object.__setattr__(self, "base_sequence", base_sequence)
        object.__setattr__(
            self,
            "world_frame_id",
            _identifier(self.world_frame_id, "geometry delta world_frame_id"),
        )
        if type(self.resync_required) is not bool:
            raise TypeError("geometry delta resync_required must be an exact boolean")

        revision_names = ("world", "catalog", "geometry", "transform", "attachment")
        revisions: dict[str, tuple[int, int]] = {}
        for name in revision_names:
            previous = _positive_int(
                getattr(self, f"previous_{name}_revision"),
                f"geometry delta previous_{name}_revision",
                allow_zero=True,
            )
            current = _positive_int(getattr(self, f"{name}_revision"), f"geometry delta {name}_revision")
            if current < previous:
                raise ValueError(f"geometry delta {name}_revision must not move backwards")
            object.__setattr__(self, f"previous_{name}_revision", previous)
            object.__setattr__(self, f"{name}_revision", current)
            revisions[name] = (previous, current)

        upserts = _typed_tuple(
            self.upserted_entries,
            GeometryCatalogEntry,
            "geometry delta upserted_entries",
            limit=_CATALOG_ITEM_LIMIT,
        )
        transforms = _typed_tuple(
            self.transforms,
            GeometryTransform,
            "geometry delta transforms",
            limit=_CATALOG_ITEM_LIMIT,
        )
        attachments = _typed_tuple(
            self.attachments,
            GeometryAttachmentRecord,
            "geometry delta attachments",
            limit=_CATALOG_ITEM_LIMIT,
        )
        _require_unique_sorted(upserts, "geometry_id", "geometry delta upserted_entries")
        _require_unique_sorted(transforms, "geometry_id", "geometry delta transforms")
        _require_unique_sorted(attachments, "attachment_id", "geometry delta attachments")
        object.__setattr__(
            self,
            "removed_geometry_ids",
            _canonical_identifiers(
                self.removed_geometry_ids,
                "geometry delta removed_geometry_ids",
                limit=_CATALOG_ITEM_LIMIT,
            ),
        )
        object.__setattr__(
            self,
            "removed_attachment_ids",
            _canonical_identifiers(
                self.removed_attachment_ids,
                "geometry delta removed_attachment_ids",
                limit=_CATALOG_ITEM_LIMIT,
            ),
        )
        if {entry.geometry_id for entry in upserts}.intersection(self.removed_geometry_ids):
            raise ValueError("geometry delta cannot upsert and remove the same geometry ID")
        if {item.attachment_id for item in attachments}.intersection(self.removed_attachment_ids):
            raise ValueError("geometry delta cannot upsert and remove the same attachment ID")
        if any(
            geometry_id in self.removed_geometry_ids
            for attachment in attachments
            for geometry_id in attachment.geometry_ids
        ):
            raise ValueError("geometry delta attachment cannot reference removed geometry")
        _validate_attachment_relations(attachments)
        upsert_owners = {entry.geometry_id: (entry.entity_id, entry.link_id) for entry in upserts}
        for attachment in attachments:
            for geometry_id in attachment.geometry_ids:
                if geometry_id not in upsert_owners:
                    continue
                entity_id, link_id = upsert_owners[geometry_id]
                if entity_id != attachment.child_entity_id:
                    raise ValueError("attachment geometry owner must equal child_entity_id")
                if attachment.child_link_id is not None and link_id != attachment.child_link_id:
                    raise ValueError("attachment geometry link owner must equal child_link_id")

        structural_payload = bool(
            self.upserted_entries or self.removed_geometry_ids or self.attachments or self.removed_attachment_ids
        )
        transform_payload = bool(self.transforms)
        if kind is GeometryDeltaKind.RESYNC:
            if self.previous_catalog_content_sha256 is not None or self.catalog_content_sha256 is not None:
                raise ValueError("a resync geometry delta cannot claim catalog content digests")
            if revisions["catalog"][1] != revisions["catalog"][0]:
                raise ValueError("a resync geometry delta cannot claim a new catalog revision")
            if revisions["geometry"][1] != revisions["geometry"][0]:
                raise ValueError("a resync geometry delta cannot claim a new geometry revision")
            if not self.resync_required or structural_payload or transform_payload:
                raise ValueError("a resync geometry delta must be terminal and contain no partial payload")
            return
        object.__setattr__(
            self,
            "previous_catalog_content_sha256",
            _sha256(self.previous_catalog_content_sha256, "geometry delta previous catalog content_sha256"),
        )
        object.__setattr__(
            self,
            "catalog_content_sha256",
            _sha256(self.catalog_content_sha256, "geometry delta catalog content_sha256"),
        )
        if self.resync_required:
            raise ValueError("only a resync geometry delta may set resync_required")
        if revisions["world"][1] <= revisions["world"][0]:
            raise ValueError("a non-resync geometry delta must advance world_revision")
        if kind is GeometryDeltaKind.TRANSFORM:
            if not transform_payload or structural_payload:
                raise ValueError("a transform geometry delta must contain only transforms")
            if any(transform.world_pose.frame_id != self.world_frame_id for transform in transforms):
                raise ValueError("geometry delta transform world_pose must use the delta's opaque world_frame_id")
            if revisions["transform"][1] <= revisions["transform"][0]:
                raise ValueError("a transform geometry delta must advance transform_revision")
            if revisions["geometry"][1] != revisions["geometry"][0]:
                raise ValueError("a transform geometry delta cannot change geometry_revision")
            if revisions["catalog"][1] != revisions["catalog"][0]:
                raise ValueError("a transform geometry delta cannot change catalog_revision")
            if self.catalog_content_sha256 != self.previous_catalog_content_sha256:
                raise ValueError("a transform geometry delta cannot change catalog_content_sha256")
            if revisions["attachment"][1] != revisions["attachment"][0]:
                raise ValueError("a transform geometry delta cannot change attachment_revision")
            return
        if not structural_payload or transform_payload:
            raise ValueError("a structural geometry delta must contain only structural changes")
        geometry_changed = bool(self.upserted_entries or self.removed_geometry_ids)
        attachment_changed = bool(self.attachments or self.removed_attachment_ids)
        if geometry_changed != (revisions["geometry"][1] > revisions["geometry"][0]):
            raise ValueError("structural geometry payload and geometry_revision advance must agree")
        if attachment_changed != (revisions["attachment"][1] > revisions["attachment"][0]):
            raise ValueError("structural attachment payload and attachment_revision advance must agree")
        if geometry_changed:
            if revisions["catalog"][1] <= revisions["catalog"][0]:
                raise ValueError("structural geometry changes must advance catalog_revision")
            if self.catalog_content_sha256 == self.previous_catalog_content_sha256:
                raise ValueError("structural geometry changes must change catalog_content_sha256")
        else:
            if revisions["catalog"][1] != revisions["catalog"][0]:
                raise ValueError("attachment-only changes cannot change catalog_revision")
            if self.catalog_content_sha256 != self.previous_catalog_content_sha256:
                raise ValueError("attachment-only changes cannot change catalog_content_sha256")
        if revisions["transform"][1] != revisions["transform"][0]:
            raise ValueError("a structural geometry delta cannot change transform_revision")


class SceneGeometryErrorCode(StrEnum):
    SERVICE_ACCESS_DENIED = "SERVICE_ACCESS_DENIED"
    SERVICE_REVOKED = "SERVICE_REVOKED"
    STALE_GENERATION = "STALE_GENERATION"
    ENTITY_NOT_FOUND = "ENTITY_NOT_FOUND"
    ENTITY_OUT_OF_SCOPE = "ENTITY_OUT_OF_SCOPE"
    GEOMETRY_NOT_FOUND = "GEOMETRY_NOT_FOUND"
    REPRESENTATION_UNAVAILABLE = "REPRESENTATION_UNAVAILABLE"
    GEOMETRY_HASH_MISMATCH = "GEOMETRY_HASH_MISMATCH"
    DELTA_RESYNC_REQUIRED = "DELTA_RESYNC_REQUIRED"
    RESOURCE_LEASE_REVOKED = "RESOURCE_LEASE_REVOKED"
    PLANNING_INPUT_STALE = "PLANNING_INPUT_STALE"


class SceneGeometryError(RuntimeError):
    """Typed bounded failure from ``fastsim.scene.geometry@2``."""

    def __init__(
        self,
        code: SceneGeometryErrorCode | str,
        message: str,
        *,
        run_id: str | None = None,
        generation: int | None = None,
    ) -> None:
        canonical_code = _canonical_enum(
            code,
            SceneGeometryErrorCode,
            "scene geometry error code is not part of the @2 contract",
            error_type=TypeError,
        )
        message = _error_message(message, "scene geometry error message")
        if run_id is not None:
            run_id = _run_id(run_id, "scene geometry error run_id")
        if generation is not None:
            generation = _positive_int(generation, "scene geometry error generation")
        self.code = canonical_code.value
        self.message = message
        self.service_id = SCENE_GEOMETRY_SERVICE_ID
        self.run_id = run_id
        self.generation = generation
        super().__init__(f"{self.code}: {self.message}")
        self.__cause__ = None
        self.__context__ = None


def validate_geometry_resource_binding(
    catalog: GeometryCatalogSnapshot,
    descriptor: GeometryResourceLeaseDescriptor,
    capabilities: GeometryCapabilities,
) -> GeometryCatalogEntry:
    """Validate the exact catalog-to-resolved-resource join before publication.

    Providers call this after digest verification and before returning a live
    lease.  No field is inferred and no representation fallback is permitted.
    """

    if type(catalog) is not GeometryCatalogSnapshot:
        raise TypeError("geometry resource binding requires an exact geometry catalog")
    if type(descriptor) is not GeometryResourceLeaseDescriptor:
        raise TypeError("geometry resource binding requires an exact lease descriptor")
    if type(capabilities) is not GeometryCapabilities:
        raise TypeError("geometry resource binding requires exact geometry capabilities")
    if (
        descriptor.run_id != catalog.run_id
        or descriptor.plan_digest != catalog.plan_digest
        or descriptor.generation != catalog.generation
        or descriptor.catalog_revision != catalog.catalog_revision
        or descriptor.geometry_revision != catalog.geometry_revision
        or descriptor.catalog_content_sha256 != catalog.content_sha256
    ):
        raise SceneGeometryError(
            SceneGeometryErrorCode.PLANNING_INPUT_STALE,
            "resolved geometry resource does not match the locked catalog identity",
            run_id=catalog.run_id,
            generation=catalog.generation,
        )
    entry = next(
        (item for item in catalog.entries if item.geometry_id == descriptor.geometry_id),
        None,
    )
    if entry is None:
        raise SceneGeometryError(
            SceneGeometryErrorCode.GEOMETRY_NOT_FOUND,
            "resolved geometry resource is absent from the scoped catalog",
            run_id=catalog.run_id,
            generation=catalog.generation,
        )
    if entry.representation is not descriptor.representation:
        raise SceneGeometryError(
            SceneGeometryErrorCode.REPRESENTATION_UNAVAILABLE,
            "resolved geometry representation does not match the catalog",
            run_id=catalog.run_id,
            generation=catalog.generation,
        )
    if entry.content_profile is not descriptor.format:
        raise SceneGeometryError(
            SceneGeometryErrorCode.REPRESENTATION_UNAVAILABLE,
            "resolved geometry content profile does not match the catalog",
            run_id=catalog.run_id,
            generation=catalog.generation,
        )
    if (
        descriptor.storage_kind not in capabilities.storage_kinds
        or not capabilities.supports_content(descriptor.representation, descriptor.format)
        or descriptor.byte_size > capabilities.max_resource_bytes
        or descriptor.decoded_byte_size > capabilities.max_decoded_resource_bytes
    ):
        raise SceneGeometryError(
            SceneGeometryErrorCode.REPRESENTATION_UNAVAILABLE,
            "resolved geometry resource exceeds the advertised storage, content, or size capabilities",
            run_id=catalog.run_id,
            generation=catalog.generation,
        )
    if entry.resource_id is None or entry.sha256 is None:
        raise SceneGeometryError(
            SceneGeometryErrorCode.REPRESENTATION_UNAVAILABLE,
            "inline catalog geometry cannot be resolved as a resource",
            run_id=catalog.run_id,
            generation=catalog.generation,
        )
    if entry.resource_id != descriptor.resource_id or entry.sha256 != descriptor.sha256:
        raise SceneGeometryError(
            SceneGeometryErrorCode.GEOMETRY_HASH_MISMATCH,
            "resolved geometry resource identity or digest does not match the catalog",
            run_id=catalog.run_id,
            generation=catalog.generation,
        )
    return entry


def _quaternion_conjugate(value: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    return -value[0], -value[1], -value[2], value[3]


def _quaternion_multiply(
    left: tuple[float, float, float, float],
    right: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    lx, ly, lz, lw = left
    rx, ry, rz, rw = right
    return (
        lw * rx + lx * rw + ly * rz - lz * ry,
        lw * ry - lx * rz + ly * rw + lz * rx,
        lw * rz + lx * ry - ly * rx + lz * rw,
        lw * rw - lx * rx - ly * ry - lz * rz,
    )


def _rotate_vector(
    value: tuple[float, float, float],
    quaternion: tuple[float, float, float, float],
) -> tuple[float, float, float]:
    vector = value[0], value[1], value[2], 0.0
    rotated = _quaternion_multiply(
        _quaternion_multiply(quaternion, vector),
        _quaternion_conjugate(quaternion),
    )
    return rotated[0], rotated[1], rotated[2]


def _compose_pose(parent_world_pose: Pose, parent_T_child: Pose, world_frame_id: str) -> Pose:
    offset = _rotate_vector(parent_T_child.xyz_m, parent_world_pose.quat_xyzw)
    return Pose(
        world_frame_id,
        (
            parent_world_pose.xyz_m[0] + offset[0],
            parent_world_pose.xyz_m[1] + offset[1],
            parent_world_pose.xyz_m[2] + offset[2],
        ),
        _quaternion_multiply(parent_world_pose.quat_xyzw, parent_T_child.quat_xyzw),
    )


def _relative_pose(parent_world_pose: Pose, child_world_pose: Pose, parent_frame_id: str) -> Pose:
    inverse_parent = _quaternion_conjugate(parent_world_pose.quat_xyzw)
    displacement = (
        child_world_pose.xyz_m[0] - parent_world_pose.xyz_m[0],
        child_world_pose.xyz_m[1] - parent_world_pose.xyz_m[1],
        child_world_pose.xyz_m[2] - parent_world_pose.xyz_m[2],
    )
    return Pose(
        parent_frame_id,
        _rotate_vector(displacement, inverse_parent),
        _quaternion_multiply(inverse_parent, child_world_pose.quat_xyzw),
    )


def _poses_close(left: Pose, right: Pose) -> bool:
    return (
        left.frame_id == right.frame_id
        and all(abs(left.xyz_m[index] - right.xyz_m[index]) <= _TRANSFORM_TOLERANCE for index in range(3))
        and all(abs(left.quat_xyzw[index] - right.quat_xyzw[index]) <= _TRANSFORM_TOLERANCE for index in range(4))
    )


def validate_geometry_projection(
    scene_catalog: object,
    scene_state: object,
    frame_catalog: object,
    geometry_catalog: GeometryCatalogSnapshot,
    transform_snapshot: GeometryTransformSnapshot,
    *,
    frame_transforms: tuple[TransformStamped, ...] | None = None,
) -> None:
    """Validate one numerically coherent scene/frame/geometry projection.

    ``frame_transforms`` is the complete set of committed world-to-frame lookup
    results when arbitrary joint or named frames participate. For the compact
    base/link-only projection, the same values can be derived exactly from the
    scene state, which preserves the five-argument validation entry point.
    """

    from fastsim.api.frames import FrameCatalogSnapshot, FrameDescriptor, FrameKind
    from fastsim.api.scene import (
        JointDescriptor,
        SceneCatalogSnapshot,
        SceneStateSnapshot,
        validate_scene_state_against,
    )

    if type(scene_catalog) is not SceneCatalogSnapshot:
        raise TypeError("geometry projection requires an exact scene catalog")
    if type(scene_state) is not SceneStateSnapshot:
        raise TypeError("geometry projection requires an exact scene state")
    if type(frame_catalog) is not FrameCatalogSnapshot:
        raise TypeError("geometry projection requires an exact frame catalog")
    if type(geometry_catalog) is not GeometryCatalogSnapshot:
        raise TypeError("geometry projection requires an exact geometry catalog")
    if type(transform_snapshot) is not GeometryTransformSnapshot:
        raise TypeError("geometry projection requires an exact transform snapshot")
    validate_scene_state_against(scene_catalog, scene_state)
    identities = (
        (scene_catalog.run_id, scene_catalog.plan_digest, scene_catalog.generation),
        (frame_catalog.run_id, frame_catalog.plan_digest, frame_catalog.generation),
        (geometry_catalog.run_id, geometry_catalog.plan_digest, geometry_catalog.generation),
    )
    if len(set(identities)) != 1 or (
        transform_snapshot.run_id,
        transform_snapshot.generation,
    ) != (geometry_catalog.run_id, geometry_catalog.generation):
        raise SceneGeometryError(
            SceneGeometryErrorCode.PLANNING_INPUT_STALE,
            "scene, frame, geometry, and transform projections do not share one locked identity",
            run_id=geometry_catalog.run_id,
            generation=geometry_catalog.generation,
        )
    if not (
        scene_catalog.catalog_revision
        == frame_catalog.catalog_revision
        == geometry_catalog.catalog_revision
        == transform_snapshot.catalog_revision
    ):
        raise SceneGeometryError(
            SceneGeometryErrorCode.PLANNING_INPUT_STALE,
            "scene, frame, geometry, and transform catalogs do not share one revision",
            run_id=geometry_catalog.run_id,
            generation=geometry_catalog.generation,
        )
    if (
        transform_snapshot.catalog_content_sha256 != geometry_catalog.content_sha256
        or transform_snapshot.geometry_revision != geometry_catalog.geometry_revision
        or transform_snapshot.world_revision < geometry_catalog.world_revision
    ):
        raise SceneGeometryError(
            SceneGeometryErrorCode.PLANNING_INPUT_STALE,
            "geometry transform revisions do not match the scoped geometry catalog",
            run_id=geometry_catalog.run_id,
            generation=geometry_catalog.generation,
        )
    dynamic_identity = (
        transform_snapshot.run_id,
        transform_snapshot.generation,
        transform_snapshot.sim_tick,
        transform_snapshot.sim_time_s,
        transform_snapshot.sequence,
        transform_snapshot.captured_monotonic_ns,
        transform_snapshot.world_revision,
        transform_snapshot.attachment_revision,
    )
    if dynamic_identity != (
        scene_state.run_id,
        scene_state.generation,
        scene_state.sim_tick,
        scene_state.sim_time_s,
        scene_state.sequence,
        scene_state.captured_monotonic_ns,
        scene_state.world_revision,
        scene_state.attachment_revision,
    ):
        raise SceneGeometryError(
            SceneGeometryErrorCode.PLANNING_INPUT_STALE,
            "scene and geometry dynamic snapshots do not describe one committed tick",
            run_id=geometry_catalog.run_id,
            generation=geometry_catalog.generation,
        )

    entities = {item.entity_id: item for item in scene_catalog.entities}
    links = {item.link_id: item for item in scene_catalog.links}
    frames = {item.frame_id: item for item in frame_catalog.frames}
    entity_frame_ids = {item.entity_id: frozenset(item.frame_ids) for item in scene_catalog.entities}
    entity_geometry_ids = {item.entity_id: frozenset(item.geometry_ids) for item in scene_catalog.entities}
    link_geometry_ids = {item.link_id: frozenset(item.geometry_ids) for item in scene_catalog.links}
    world_frames = tuple(item.frame_id for item in frame_catalog.frames if item.kind is FrameKind.WORLD)
    if world_frames != (transform_snapshot.world_frame_id,):
        raise ValueError("geometry transform snapshot must name the unique catalogued world frame")
    world_frame_id = world_frames[0]

    frames_by_entity: dict[str, list[FrameDescriptor]] = {entity_id: [] for entity_id in entities}
    for frame in frame_catalog.frames:
        owner_entity_id = frame.owner_entity_id
        if owner_entity_id is not None and owner_entity_id in frames_by_entity:
            frames_by_entity[owner_entity_id].append(frame)
    for frame in frame_catalog.frames:
        if frame.owner_entity_id is None:
            if frame.kind not in {FrameKind.WORLD, FrameKind.REFERENCE}:
                raise ValueError("every unowned frame must be the world or a world-owned physical reference")
            continue
        entity = entities.get(frame.owner_entity_id)
        if entity is None or frame.frame_id not in entity_frame_ids[entity.entity_id]:
            raise ValueError("frame ownership must close against its declaring scene entity")
        if frame.owner_link_id is not None:
            link = links.get(frame.owner_link_id)
            if link is None or link.entity_id != frame.owner_entity_id:
                raise ValueError("frame link ownership must close against a link of the same entity")

    base_frame_by_entity: dict[str, FrameDescriptor] = {}
    for entity_id in entities:
        owned_frames = frames_by_entity[entity_id]
        if frozenset(frame.frame_id for frame in owned_frames) != entity_frame_ids[entity_id]:
            raise ValueError("entity frame_ids must exactly close its FrameCatalog ownership projection")
        base_frames = tuple(frame for frame in owned_frames if frame.kind is FrameKind.BASE)
        if len(base_frames) != 1:
            raise ValueError("every scene entity must close to exactly one root/base frame")
        base_frame = base_frames[0]
        if base_frame.owner_link_id is not None or base_frame.parent_frame_id != world_frame_id:
            raise ValueError("an entity root/base frame must be unlinked and parented by the world frame")
        base_frame_by_entity[entity_id] = base_frame
    # Do not overlap transient ownership indexes with the later transform maps at the 100k-item ceiling.
    del entity_frame_ids, frames_by_entity

    primary_link_frame_ids = frozenset(link.frame_id for link in scene_catalog.links)
    physical_link_frame_ids = frozenset(
        frame.frame_id for frame in frame_catalog.frames if frame.kind is FrameKind.LINK
    )
    if physical_link_frame_ids != primary_link_frame_ids:
        raise ValueError("physical link frames must exactly close all SceneCatalog link frames")
    for link_id, link in links.items():
        physical_frame = frames.get(link.frame_id)
        if (
            physical_frame is None
            or physical_frame.kind is not FrameKind.LINK
            or physical_frame.owner_entity_id != link.entity_id
            or physical_frame.owner_link_id != link_id
        ):
            raise ValueError("each SceneCatalog link must close to its exact physical link frame owner")

    joint_by_child_link: dict[str, JointDescriptor] = {}
    dedicated_joint_frame_ids: set[str] = set()
    for articulation in scene_catalog.articulations:
        for joint in articulation.joints:
            if joint.child_link_id in joint_by_child_link:
                raise ValueError("each non-root link must have exactly one physical parent joint")
            joint_by_child_link[joint.child_link_id] = joint
            axis_frame = frames.get(joint.axis_frame_id)
            if axis_frame is None or axis_frame.owner_entity_id != articulation.entity_id:
                raise ValueError("joint axis frame must close against its articulation entity owner")
            if axis_frame.kind is FrameKind.JOINT:
                if joint.axis_frame_id in dedicated_joint_frame_ids:
                    raise ValueError("a dedicated physical joint frame cannot represent multiple joints")
                dedicated_joint_frame_ids.add(joint.axis_frame_id)
                if axis_frame.owner_link_id != joint.child_link_id:
                    raise ValueError("a dedicated joint frame must be owned by its child link")
            elif axis_frame.kind is FrameKind.LINK:
                if axis_frame.owner_link_id not in (joint.parent_link_id, joint.child_link_id):
                    raise ValueError("a link-carried joint axis frame must name one of its endpoint links")
            else:
                raise ValueError("a joint axis frame must be an exact physical link or joint frame")
    all_joint_frame_ids = frozenset(frame.frame_id for frame in frame_catalog.frames if frame.kind is FrameKind.JOINT)
    if all_joint_frame_ids != frozenset(dedicated_joint_frame_ids):
        raise ValueError("physical joint frames must exactly close the articulation axis-frame projection")

    for link in scene_catalog.links:
        link_frame = frames[link.frame_id]
        base_frame = base_frame_by_entity[link.entity_id]
        if link.parent_link_id is None:
            if link_frame.parent_frame_id != base_frame.frame_id:
                raise ValueError("a root link frame must be parented by its entity base frame")
            continue
        current_joint = joint_by_child_link.get(link.link_id)
        if current_joint is None or current_joint.parent_link_id != link.parent_link_id:
            raise ValueError("each non-root link edge must close to exactly one matching physical joint")
        parent_link_frame = frames[links[link.parent_link_id].frame_id]
        axis_frame = frames[current_joint.axis_frame_id]
        if axis_frame.kind is FrameKind.JOINT:
            if axis_frame.parent_frame_id != parent_link_frame.frame_id:
                raise ValueError("a dedicated joint frame must be parented by the parent link frame")
            if link_frame.parent_frame_id != axis_frame.frame_id:
                raise ValueError("a child link frame must be parented by its dedicated joint frame")
        elif link_frame.parent_frame_id != parent_link_frame.frame_id:
            raise ValueError("a child link frame without a dedicated joint frame must follow its parent link frame")

    named_kinds = {FrameKind.EE, FrameKind.TOOL, FrameKind.SENSOR, FrameKind.REFERENCE}
    for frame in frame_catalog.frames:
        if frame.kind not in named_kinds:
            continue
        assert frame.parent_frame_id is not None
        parent = frames[frame.parent_frame_id]
        if parent.owner_entity_id != frame.owner_entity_id:
            raise ValueError("a named frame parent must belong to the same scene entity")
        if parent.owner_link_id != frame.owner_link_id:
            raise ValueError("a named frame parent must preserve its declared link ownership")

    for entity_state in scene_state.entity_states:
        if entity_state.pose.frame_id not in frames or entity_state.twist.frame_id not in frames:
            raise ValueError("scene state pose and twist frame references must close against FrameCatalog")
        if entity_state.pose.frame_id != world_frame_id or entity_state.twist.frame_id != world_frame_id:
            raise ValueError("scene entity and link world pose and twist must use the unique world frame")
    for link_state in scene_state.link_states:
        if link_state.pose.frame_id not in frames or link_state.twist.frame_id not in frames:
            raise ValueError("scene state pose and twist frame references must close against FrameCatalog")
        if link_state.pose.frame_id != world_frame_id or link_state.twist.frame_id != world_frame_id:
            raise ValueError("scene entity and link world pose and twist must use the unique world frame")

    entity_states = {item.entity_id: item for item in scene_state.entity_states}
    link_states = {item.link_id: item for item in scene_state.link_states}
    if frame_transforms is None:
        frame_world_poses: dict[str, Pose] = {
            world_frame_id: Pose(world_frame_id, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))
        }
        frame_world_poses.update(
            (base_frame_by_entity[entity_id].frame_id, entity_state.pose)
            for entity_id, entity_state in entity_states.items()
        )
        frame_world_poses.update(
            (links[link_id].frame_id, link_state.pose) for link_id, link_state in link_states.items()
        )
        missing_frame_states = frozenset(frames) - frozenset(frame_world_poses)
        if missing_frame_states:
            raise ValueError(
                "complete committed frame transforms are required to close joint and named frame world poses"
            )
    else:
        if (
            type(frame_transforms) is not tuple
            or len(frame_transforms) > _CATALOG_ITEM_LIMIT
            or any(type(item) is not TransformStamped for item in frame_transforms)
        ):
            raise TypeError("committed frame transforms must be a bounded immutable TransformStamped tuple")
        source_frame_ids = tuple(item.source_frame for item in frame_transforms)
        expected_frame_ids = tuple(item.frame_id for item in frame_catalog.frames)
        if source_frame_ids != expected_frame_ids:
            raise ValueError("committed frame transforms must exactly close the deterministic FrameCatalog")
        expected_frame_envelope = (
            scene_state.run_id,
            scene_state.generation,
            scene_state.sim_tick,
            scene_state.sim_time_s,
            scene_state.sequence,
            scene_state.captured_monotonic_ns,
            scene_state.world_revision,
            frame_catalog.catalog_revision,
            frame_catalog.content_sha256,
        )
        for item in frame_transforms:
            if item.target_frame != world_frame_id or item.target_T_source.frame_id != world_frame_id:
                raise ValueError("committed frame transforms must be world poses in the unique world frame")
            item_envelope = (
                item.run_id,
                item.generation,
                item.sim_tick,
                item.sim_time_s,
                item.sequence,
                item.captured_monotonic_ns,
                item.world_revision,
                item.catalog_revision,
                item.catalog_content_sha256,
            )
            if item_envelope != expected_frame_envelope:
                raise SceneGeometryError(
                    SceneGeometryErrorCode.PLANNING_INPUT_STALE,
                    "committed frame transforms do not match the scene tick and frame catalog",
                    run_id=geometry_catalog.run_id,
                    generation=geometry_catalog.generation,
                )
        frame_transform_revisions = {item.transform_revision for item in frame_transforms}
        if frame_transform_revisions != {transform_snapshot.transform_revision}:
            raise SceneGeometryError(
                SceneGeometryErrorCode.PLANNING_INPUT_STALE,
                "committed frame and geometry transforms do not share one transform revision",
                run_id=geometry_catalog.run_id,
                generation=geometry_catalog.generation,
            )
        frame_world_poses = {item.source_frame: item.target_T_source for item in frame_transforms}

    for entity_id, entity_state in entity_states.items():
        root_pose = frame_world_poses.get(base_frame_by_entity[entity_id].frame_id)
        if root_pose is None or not _poses_close(entity_state.pose, root_pose):
            raise ValueError("committed entity world pose contradicts its root/base frame world pose")
    for link_id, link_state in link_states.items():
        physical_pose = frame_world_poses.get(links[link_id].frame_id)
        if physical_pose is None or not _poses_close(link_state.pose, physical_pose):
            raise ValueError("committed link world pose contradicts its primary physical frame world pose")

    declared_link_geometry_owner: dict[str, str] = {}
    for link in scene_catalog.links:
        for geometry_id in link.geometry_ids:
            if geometry_id in declared_link_geometry_owner:
                raise ValueError("a scene geometry ID cannot be declared by multiple links")
            declared_link_geometry_owner[geometry_id] = link.link_id

    owners: dict[str, tuple[str, str | None]] = {}
    for entry in geometry_catalog.entries:
        entity = entities.get(entry.entity_id)
        if entity is None or entry.geometry_id not in entity_geometry_ids[entity.entity_id]:
            raise ValueError("geometry entry must close against its scoped entity owner")
        expected_link_id = declared_link_geometry_owner.get(entry.geometry_id)
        if entry.link_id != expected_link_id:
            raise ValueError("geometry entry link ownership must exactly match SceneCatalog declarations")
        if entry.link_id is not None:
            link = links.get(entry.link_id)
            if (
                link is None
                or link.entity_id != entry.entity_id
                or entry.geometry_id not in link_geometry_ids[link.link_id]
            ):
                raise ValueError("geometry entry must close against its scoped link owner")
        expected_local_frame_id = (
            base_frame_by_entity[entry.entity_id].frame_id if entry.link_id is None else links[entry.link_id].frame_id
        )
        if entry.local_pose.frame_id != expected_local_frame_id:
            raise ValueError("geometry local pose must use its exact root or physical link frame")
        owners[entry.geometry_id] = (entry.entity_id, entry.link_id)

    declared_geometry_count = sum(len(geometry_ids) for geometry_ids in entity_geometry_ids.values())
    if len(owners) != declared_geometry_count or any(
        geometry_id not in owners for geometry_ids in entity_geometry_ids.values() for geometry_id in geometry_ids
    ):
        raise ValueError("geometry catalog entries must exactly close all scoped entity geometry declarations")
    del entity_geometry_ids, link_geometry_ids
    system_entity = entities.get(SIMULATOR_EFFECTIVE_ENTITY_ID)
    if system_entity is not None:
        if (
            system_entity.kind != SIMULATOR_EFFECTIVE_ENTITY_KIND
            or system_entity.component_identity != SIMULATOR_EFFECTIVE_COMPONENT_IDENTITY
            or system_entity.component_version != SIMULATOR_EFFECTIVE_COMPONENT_VERSION
        ):
            raise ValueError("simulator-effective entity must use the exact reserved FastSim identity")
        geometry_by_id = {entry.geometry_id: entry for entry in geometry_catalog.entries}
        system_frames = tuple(
            frame for frame in frame_catalog.frames if frame.owner_entity_id == SIMULATOR_EFFECTIVE_ENTITY_ID
        )
        if (
            len(system_frames) != 1
            or system_frames[0].kind is not FrameKind.BASE
            or system_frames[0].owner_link_id is not None
            or system_frames[0].parent_frame_id != world_frame_id
            or system_entity.frame_ids != (system_frames[0].frame_id,)
        ):
            raise ValueError("simulator-effective entity must close to one stable base frame")
        for geometry_id in system_entity.geometry_ids:
            entry = geometry_by_id[geometry_id]
            if (
                entry.purpose is not GeometryPurpose.COLLISION
                or entry.motion_class is not GeometryMotionClass.STATIC
                or entry.link_id is not None
            ):
                raise ValueError("simulator-effective geometry must be unlinked static collision geometry")
        del geometry_by_id
        system_state = next(item for item in scene_state.entity_states if item.entity_id == system_entity.entity_id)
        if system_state.pose.frame_id != world_frame_id or system_state.twist.frame_id != world_frame_id:
            raise ValueError("simulator-effective state pose and twist must use the unique world frame")

    transform_ids = tuple(item.geometry_id for item in transform_snapshot.transforms)
    if transform_ids != tuple(entry.geometry_id for entry in geometry_catalog.entries):
        raise ValueError("geometry transforms must exactly close the scoped geometry catalog")
    transforms_by_id = {item.geometry_id: item.world_pose for item in transform_snapshot.transforms}
    for entry in geometry_catalog.entries:
        parent_world_pose = frame_world_poses[entry.local_pose.frame_id]
        expected_world_pose = _compose_pose(parent_world_pose, entry.local_pose, world_frame_id)
        if not _poses_close(expected_world_pose, transforms_by_id[entry.geometry_id]):
            raise ValueError("geometry world pose contradicts parent-frame transform composition")
    _validate_attachment_relations(
        transform_snapshot.attachments,
        known_geometry_ids=frozenset(owners),
        geometry_owners=owners,
    )
    scene_attachments = tuple(
        (
            item.attachment_id,
            item.parent_entity_id,
            item.child_entity_id,
            item.parent_frame_id,
            item.child_frame_id,
            item.parent_T_child,
            item.geometry_ids,
            item.parent_link_id,
            item.child_link_id,
        )
        for item in scene_state.attachments
    )
    geometry_attachments = tuple(
        (
            item.attachment_id,
            item.parent_entity_id,
            item.child_entity_id,
            item.parent_frame_id,
            item.child_frame_id,
            item.parent_T_child,
            item.geometry_ids,
            item.parent_link_id,
            item.child_link_id,
        )
        for item in transform_snapshot.attachments
    )
    if scene_attachments != geometry_attachments:
        raise ValueError("scene and geometry attachment projections must be exactly identical")
    for attachment in transform_snapshot.attachments:
        parent_entity = entities.get(attachment.parent_entity_id)
        child_entity = entities.get(attachment.child_entity_id)
        if parent_entity is None or child_entity is None:
            raise ValueError("geometry attachment entity references must close against the scene catalog")
        for endpoint_frame_id, endpoint_entity_id, endpoint_link_id in (
            (
                attachment.parent_frame_id,
                attachment.parent_entity_id,
                attachment.parent_link_id,
            ),
            (
                attachment.child_frame_id,
                attachment.child_entity_id,
                attachment.child_link_id,
            ),
        ):
            endpoint_frame = frames.get(endpoint_frame_id)
            if endpoint_frame is None or endpoint_frame.owner_entity_id != endpoint_entity_id:
                raise ValueError("geometry attachment frame references must close against their entity owners")
            if endpoint_link_id is not None and endpoint_frame.owner_link_id != endpoint_link_id:
                raise ValueError("geometry attachment frame and link owners must agree")
        for attached_link_id, attached_entity_id in (
            (attachment.parent_link_id, attachment.parent_entity_id),
            (attachment.child_link_id, attachment.child_entity_id),
        ):
            if attached_link_id is None:
                continue
            attached_link = links.get(attached_link_id)
            if attached_link is None or attached_link.entity_id != attached_entity_id:
                raise ValueError("geometry attachment link references must close against their entity owners")
        parent_world_pose = frame_world_poses[attachment.parent_frame_id]
        child_world_pose = frame_world_poses[attachment.child_frame_id]
        expected_parent_T_child = _relative_pose(
            parent_world_pose,
            child_world_pose,
            attachment.parent_frame_id,
        )
        if not _poses_close(expected_parent_T_child, attachment.parent_T_child):
            raise ValueError("attachment relative pose contradicts its committed endpoint transforms")


def validate_geometry_delta_against(
    catalog: GeometryCatalogSnapshot,
    attachments: tuple[GeometryAttachmentRecord, ...],
    delta: GeometryDelta,
) -> tuple[tuple[GeometryCatalogEntry, ...], tuple[GeometryAttachmentRecord, ...]]:
    """Apply a delta to compact prior facts and validate resulting closure.

    This helper does not mutate inputs.  It is the provider-side publication
    gate for relationships that cannot be checked from an isolated delta.
    """

    if type(catalog) is not GeometryCatalogSnapshot:
        raise TypeError("geometry delta validation requires an exact geometry catalog")
    current_attachments = _typed_tuple(
        attachments,
        GeometryAttachmentRecord,
        "current geometry attachments",
        limit=_CATALOG_ITEM_LIMIT,
    )
    _require_unique_sorted(
        current_attachments,
        "attachment_id",
        "current geometry attachments",
    )
    if type(delta) is not GeometryDelta:
        raise TypeError("geometry delta validation requires an exact geometry delta")
    if (delta.run_id, delta.generation) != (catalog.run_id, catalog.generation):
        raise SceneGeometryError(
            SceneGeometryErrorCode.PLANNING_INPUT_STALE,
            "geometry delta does not match the catalog run and generation",
            run_id=catalog.run_id,
            generation=catalog.generation,
        )
    if (
        delta.previous_world_revision != catalog.world_revision
        or delta.previous_catalog_revision != catalog.catalog_revision
        or delta.previous_catalog_content_sha256 != catalog.content_sha256
        or delta.previous_geometry_revision != catalog.geometry_revision
    ):
        raise SceneGeometryError(
            SceneGeometryErrorCode.PLANNING_INPUT_STALE,
            "geometry delta base revisions do not match the current catalog",
            run_id=catalog.run_id,
            generation=catalog.generation,
        )
    if delta.kind is GeometryDeltaKind.RESYNC:
        raise SceneGeometryError(
            SceneGeometryErrorCode.DELTA_RESYNC_REQUIRED,
            "terminal geometry delta requires a fresh catalog and transform snapshot",
            run_id=catalog.run_id,
            generation=catalog.generation,
        )

    entries_by_id = {entry.geometry_id: entry for entry in catalog.entries}
    attachments_by_id = {attachment.attachment_id: attachment for attachment in current_attachments}
    if delta.kind is GeometryDeltaKind.TRANSFORM:
        unknown = {item.geometry_id for item in delta.transforms} - set(entries_by_id)
        if unknown:
            raise ValueError("geometry transform delta references geometry outside the scoped catalog")
        return catalog.entries, current_attachments

    for geometry_id in delta.removed_geometry_ids:
        if geometry_id not in entries_by_id:
            raise ValueError("geometry structural delta removes an unknown geometry ID")
        del entries_by_id[geometry_id]
    for entry in delta.upserted_entries:
        entries_by_id[entry.geometry_id] = entry
    for attachment_id in delta.removed_attachment_ids:
        if attachment_id not in attachments_by_id:
            raise ValueError("geometry structural delta removes an unknown attachment ID")
        del attachments_by_id[attachment_id]
    for attachment in delta.attachments:
        attachments_by_id[attachment.attachment_id] = attachment

    resulting_entries = tuple(sorted(entries_by_id.values(), key=lambda item: item.geometry_id))
    resulting_attachments = tuple(sorted(attachments_by_id.values(), key=lambda item: item.attachment_id))
    owners = {entry.geometry_id: (entry.entity_id, entry.link_id) for entry in resulting_entries}
    _validate_attachment_relations(
        resulting_attachments,
        known_geometry_ids=frozenset(owners),
        geometry_owners=owners,
    )
    return resulting_entries, resulting_attachments


@runtime_checkable
class GeometryDeltaSubscription(Protocol):
    @property
    def dropped(self) -> int: ...

    @property
    def closed(self) -> bool: ...

    async def get_async(self, timeout: float | None = None) -> GeometryDelta: ...

    def close(self) -> None: ...


@runtime_checkable
class SceneGeometryService(Protocol):
    """Capability-scoped collision catalog, resources, transforms, and deltas."""

    @property
    def service_id(self) -> str: ...

    @property
    def capabilities(self) -> GeometryCapabilities: ...

    def catalog(self, query: GeometryQuery | None = None) -> GeometryCatalogSnapshot: ...

    async def resolve(
        self,
        geometry_id: str,
        representation: GeometryRepresentation | str | None = None,
    ) -> ResolvedGeometryResource: ...

    def transforms(self, query: GeometryQuery | None = None) -> GeometryTransformSnapshot: ...

    def subscribe(self, query: GeometryQuery | None = None, capacity: int = 16) -> GeometryDeltaSubscription: ...


@runtime_checkable
class SceneGeometryBatchService(SceneGeometryService, Protocol):
    """Optional additive batch-resource extension for scene geometry."""

    async def resolve_many(
        self,
        geometry_ids: tuple[str, ...] | None = None,
    ) -> ResolvedGeometryResourceBatch: ...


guard_value_constructor(SceneGeometryError)
install_module_dataclass_guards(globals(), __name__)


__all__ = (
    "GEOMETRY_RESOURCE_BATCH_READ_LIMIT_BYTES",
    "GEOMETRY_RESOURCE_DECODED_LIMIT_BYTES",
    "GEOMETRY_RESOURCE_READ_LIMIT_BYTES",
    "SCENE_GEOMETRY_SERVICE_ID",
    "SCENE_GEOMETRY_SERVICE_KEY",
    "AxisAlignedBoundingBox",
    "CollisionFilterMetadata",
    "GeometryAttachmentRecord",
    "GeometryAxis",
    "GeometryAxisConvention",
    "GeometryCapabilities",
    "GeometryCatalogEntry",
    "GeometryCatalogSnapshot",
    "GeometryContentProfile",
    "GeometryDType",
    "GeometryDelta",
    "GeometryDeltaKind",
    "GeometryDeltaSubscription",
    "GeometryLocalPose",
    "GeometryLocatorScheme",
    "GeometryMotionClass",
    "GeometryPurpose",
    "GeometryQuery",
    "GeometryRepresentation",
    "GeometryResourceLeaseDescriptor",
    "GeometryResourceReadRequest",
    "GeometryResourceReadResult",
    "GeometryResourceSchema",
    "GeometrySdfSignConvention",
    "GeometryStorageKind",
    "GeometryTransform",
    "GeometryTransformSnapshot",
    "GeometryVoxelValueSemantics",
    "HeightfieldResourceSchema",
    "InlineBox",
    "InlineCapsule",
    "InlineCompound",
    "InlineCompoundPart",
    "InlineCylinder",
    "InlineGeometry",
    "InlineHalfspace",
    "InlinePrimitive",
    "InlineSphere",
    "MeshResourceSchema",
    "ResolvedGeometryResource",
    "ResolvedGeometryResourceBatch",
    "SceneGeometryBatchService",
    "SceneGeometryError",
    "SceneGeometryErrorCode",
    "SceneGeometryService",
    "ScopedResourceLocator",
    "SdfResourceSchema",
    "SignedGeometryAxis",
    "VoxelResourceSchema",
    "aabb_intersects_halfspace",
    "validate_geometry_delta_against",
    "validate_geometry_projection",
    "validate_geometry_resource_binding",
)
