"""Layer-neutral developer-visualization values and service facade.

FastSim deliberately reuses UniRoboSim's backend-neutral debug primitives.  Plugin
authors import them from this module and never need a simulator SDK.  Convenience
builders keep the common Mission-debugging cases small while ``publish`` remains a
batched low-level escape hatch.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from itertools import pairwise
from typing import Any, Protocol, cast, final

from unirobosim.api.debug import (
    DebugLifetime as VisualizationLifetime,
)
from unirobosim.api.debug import (
    DebugLifetimeMode as VisualizationLifetimeMode,
)
from unirobosim.api.debug import (
    DebugMeshResource as VisualizationMeshResource,
)
from unirobosim.api.debug import (
    DebugMeshStyle as VisualizationMeshStyle,
)
from unirobosim.api.debug import (
    DebugPrimitive as VisualizationPrimitive,
)
from unirobosim.api.debug import (
    DebugPrimitiveKind as VisualizationPrimitiveKind,
)
from unirobosim.api.frozen import FrozenMap
from unirobosim.api.values import ArrayValue

VISUALIZATION_SERVICE_KEY = "visualization"
VISUALIZATION_SERVICE_ID = "fastsim.visualization@1"
VISUALIZATION_NATIVE_OVERLAY_CAPABILITY = "debug.sink.native_overlay@1"

_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:/-]{0,255}$")
_MAX_GENERATION = 2**63 - 1


class _VisualizationRecordIdentity(Protocol):
    @property
    def sequence(self) -> int: ...

    @property
    def run_id(self) -> str: ...

    @property
    def generation(self) -> int: ...

    @property
    def sim_tick(self) -> int: ...

    @property
    def sim_time_s(self) -> float: ...


class VisualizationErrorCode(StrEnum):
    BACKEND_ERROR = "backend_error"
    CLOSED = "closed"
    INTEGRITY = "integrity"
    INVALID_REQUEST = "invalid_request"
    STALE_GENERATION = "stale_generation"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    UNSUPPORTED = "unsupported"


class VisualizationSeverity(StrEnum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class VisualizationError(RuntimeError):
    """Bounded failure from the visualization authority boundary."""

    def __init__(
        self,
        code: VisualizationErrorCode,
        message: str,
        *,
        run_id: str | None = None,
        generation: int | None = None,
    ) -> None:
        if type(code) is not VisualizationErrorCode:
            raise TypeError("visualization error code is invalid")
        if type(message) is not str or not message or "\x00" in message:
            raise TypeError("visualization error message must be non-empty text")
        if run_id is not None:
            run_id = _name(run_id, "run_id")
        if generation is not None:
            generation = _generation(generation)
        self.code = code
        self.message = message[:4096]
        self.run_id = run_id
        self.generation = generation
        self.service_id = VISUALIZATION_SERVICE_ID
        super().__init__(f"{self.service_id}: {code.value}: {self.message}")
        self.__cause__ = None
        self.__context__ = None


@dataclass(frozen=True, slots=True)
class VisualizationPublishResult:
    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    accepted_count: int
    dropped_count: int
    active_count: int
    filtered_count: int = 0
    elapsed_ms: float = 0.0
    budget_exceeded: bool = False
    sink_failures: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _name(self.run_id, "run_id"))
        object.__setattr__(self, "generation", _generation(self.generation))
        if type(self.sim_tick) is not int or self.sim_tick < 0:
            raise TypeError("visualization sim_tick must be a non-negative exact integer")
        object.__setattr__(self, "sim_time_s", _finite_nonnegative(self.sim_time_s, "sim_time_s"))
        object.__setattr__(self, "elapsed_ms", _finite_nonnegative(self.elapsed_ms, "elapsed_ms"))
        for name in ("accepted_count", "dropped_count", "active_count", "filtered_count"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise TypeError(f"visualization {name} must be a non-negative exact integer")
        if type(self.budget_exceeded) is not bool:
            raise TypeError("visualization budget_exceeded must be boolean")
        failures = tuple(self.sink_failures)
        if any(type(item) is not str or not item or "\x00" in item for item in failures):
            raise TypeError("visualization sink failures must be non-empty text")
        object.__setattr__(self, "sink_failures", failures)


@dataclass(frozen=True, slots=True)
class VisualizationClearResult:
    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    cleared_count: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _name(self.run_id, "run_id"))
        object.__setattr__(self, "generation", _generation(self.generation))
        if type(self.sim_tick) is not int or self.sim_tick < 0:
            raise TypeError("visualization sim_tick must be a non-negative exact integer")
        object.__setattr__(self, "sim_time_s", _finite_nonnegative(self.sim_time_s, "sim_time_s"))
        if type(self.cleared_count) is not int or self.cleared_count < 0:
            raise TypeError("visualization cleared_count must be a non-negative exact integer")


@dataclass(frozen=True, slots=True)
class VisualizationMetricRecord:
    sequence: int
    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    series_id: str
    values: FrozenMap
    units: FrozenMap
    metadata: FrozenMap

    def __post_init__(self) -> None:
        _record_identity(self)
        object.__setattr__(self, "series_id", _name(self.series_id, "series_id"))
        if not isinstance(self.values, FrozenMap) or not self.values:
            raise TypeError("visualization metric values must be a non-empty FrozenMap")
        if any(
            type(name) is not str or not isinstance(value, (int, float)) or isinstance(value, bool)
            for name, value in self.values.items()
        ):
            raise TypeError("visualization metric values must map names to numbers")
        if any(not math.isfinite(float(value)) for value in self.values.values()):
            raise ValueError("visualization metric values must be finite")
        if not isinstance(self.units, FrozenMap) or set(self.units) != set(self.values):
            raise TypeError("visualization metric units must match value names")
        if any(type(value) is not str or not value or "\x00" in value for value in self.units.values()):
            raise TypeError("visualization metric units must be non-empty text")
        if not isinstance(self.metadata, FrozenMap):
            raise TypeError("visualization metric metadata must be a FrozenMap")


@dataclass(frozen=True, slots=True)
class VisualizationEventRecord:
    sequence: int
    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    event_id: str
    category: str
    severity: VisualizationSeverity
    message: str
    metadata: FrozenMap

    def __post_init__(self) -> None:
        _record_identity(self)
        object.__setattr__(self, "event_id", _name(self.event_id, "event_id"))
        object.__setattr__(self, "category", _name(self.category, "event category"))
        if type(self.severity) is not VisualizationSeverity:
            raise TypeError("visualization event severity is invalid")
        if type(self.message) is not str or not self.message or "\x00" in self.message:
            raise TypeError("visualization event message must be non-empty text")
        if len(self.message.encode("utf-8")) > 4096:
            raise ValueError("visualization event message exceeds 4096 UTF-8 bytes")
        if not isinstance(self.metadata, FrozenMap):
            raise TypeError("visualization event metadata must be a FrozenMap")


@dataclass(frozen=True, slots=True)
class VisualizationSnapshot:
    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    sequence: int
    active_primitives: tuple[VisualizationPrimitive, ...]
    metric_samples: tuple[VisualizationMetricRecord, ...]
    events: tuple[VisualizationEventRecord, ...]

    def __post_init__(self) -> None:
        _record_identity(self)
        primitives = tuple(self.active_primitives)
        metrics = tuple(self.metric_samples)
        events = tuple(self.events)
        if any(type(item) is not VisualizationPrimitive for item in primitives):
            raise TypeError("visualization snapshot primitives are invalid")
        if len({item.key for item in primitives}) != len(primitives):
            raise ValueError("visualization snapshot contains duplicate primitive keys")
        if any(type(item) is not VisualizationMetricRecord for item in metrics):
            raise TypeError("visualization snapshot metric samples are invalid")
        if any(type(item) is not VisualizationEventRecord for item in events):
            raise TypeError("visualization snapshot events are invalid")
        object.__setattr__(self, "active_primitives", primitives)
        object.__setattr__(self, "metric_samples", metrics)
        object.__setattr__(self, "events", events)


@final
class VisualizationService:
    """Thread-safe facade implemented by the active FastSim Runtime bundle."""

    __slots__ = ("_clear", "_event", "_metric", "_publish", "_snapshot")
    service_id = VISUALIZATION_SERVICE_ID

    def __init__(
        self,
        publish: Callable[..., VisualizationPublishResult],
        clear: Callable[..., VisualizationClearResult],
        metric: Callable[..., VisualizationMetricRecord] | None = None,
        event: Callable[..., VisualizationEventRecord] | None = None,
        snapshot: Callable[[], VisualizationSnapshot] | None = None,
    ) -> None:
        if not callable(publish) or not callable(clear):
            raise TypeError("visualization service ports must be callable")
        self._publish = publish
        self._clear = clear
        self._metric = metric
        self._event = event
        self._snapshot = snapshot

    def publish(
        self,
        primitives: Sequence[VisualizationPrimitive],
        *,
        mesh_resources: Sequence[VisualizationMeshResource] = (),
        event_id: str | None = None,
        expected_generation: int | None = None,
        deadline_s: float | None = None,
    ) -> VisualizationPublishResult:
        values = tuple(primitives)
        if not values or any(type(item) is not VisualizationPrimitive for item in values):
            raise TypeError("visualization publish requires a non-empty sequence of exact primitives")
        if len({item.key for item in values}) != len(values):
            raise ValueError("visualization publish contains duplicate primitive keys")
        resources = tuple(mesh_resources)
        if any(type(item) is not VisualizationMeshResource for item in resources):
            raise TypeError("visualization mesh resources must contain exact resource values")
        if len({item.resource_id for item in resources}) != len(resources):
            raise ValueError("visualization publish contains duplicate mesh resource IDs")
        if event_id is not None:
            event_id = _name(event_id, "event_id")
        if expected_generation is not None:
            expected_generation = _generation(expected_generation)
        deadline_s = _deadline(deadline_s)
        if resources:
            return self._publish(
                values,
                event_id,
                expected_generation,
                deadline_s,
                mesh_resources=resources,
            )
        return self._publish(values, event_id, expected_generation, deadline_s)

    def clear(
        self,
        *,
        layer: str | None = None,
        group: str | None = None,
        primitive_id: str | None = None,
        expected_generation: int | None = None,
        deadline_s: float | None = None,
    ) -> VisualizationClearResult:
        values = tuple(_name(value, name) if value is not None else None for name, value in (
            ("layer", layer),
            ("group", group),
            ("primitive_id", primitive_id),
        ))
        if expected_generation is not None:
            expected_generation = _generation(expected_generation)
        return self._clear(*values, expected_generation, _deadline(deadline_s))

    def metric(
        self,
        series_id: str,
        value: float | Mapping[str, float],
        *,
        unit: str = "1",
        units: Mapping[str, str] | None = None,
        metadata: Mapping[str, object] | None = None,
    ) -> VisualizationMetricRecord:
        if self._metric is None:
            raise VisualizationError(VisualizationErrorCode.UNAVAILABLE, "visualization metrics are unavailable")
        series_id = _name(series_id, "series_id")
        if isinstance(value, Mapping):
            values = _numeric_map(value, "metric values")
        else:
            values = FrozenMap({"value": _finite(value, "metric value")})
        if units is None:
            if type(unit) is not str or not unit or "\x00" in unit:
                raise TypeError("visualization metric unit must be non-empty text")
            normalized_units = FrozenMap({name: unit for name in values})
        else:
            normalized_units = FrozenMap(dict(units))
            if set(normalized_units) != set(values):
                raise ValueError("visualization metric units must match value names")
        return self._metric(series_id, values, normalized_units, FrozenMap(dict(metadata or {})))

    def event(
        self,
        event_id: str,
        message: str,
        *,
        category: str = "application",
        severity: VisualizationSeverity | str = VisualizationSeverity.INFO,
        metadata: Mapping[str, object] | None = None,
    ) -> VisualizationEventRecord:
        if self._event is None:
            raise VisualizationError(VisualizationErrorCode.UNAVAILABLE, "visualization events are unavailable")
        try:
            normalized_severity = VisualizationSeverity(severity)
        except (TypeError, ValueError):
            raise ValueError("visualization event severity is invalid") from None
        return self._event(
            _name(event_id, "event_id"),
            _name(category, "event category"),
            normalized_severity,
            message,
            FrozenMap(dict(metadata or {})),
        )

    def snapshot(self) -> VisualizationSnapshot:
        if self._snapshot is None:
            raise VisualizationError(VisualizationErrorCode.UNAVAILABLE, "visualization snapshot is unavailable")
        return self._snapshot()


def points(
    primitive_id: str,
    positions_m: Sequence[Sequence[float]],
    *,
    layer: str = "debug",
    group: str = "points",
    frame_id: str = "world",
    color_rgba: Sequence[float] = (1.0, 1.0, 1.0, 1.0),
    size: float = 5.0,
    lifetime: VisualizationLifetime | None = None,
    source: str = "application",
    environment_index: int = 0,
    metadata: Mapping[str, object] | None = None,
) -> VisualizationPrimitive:
    rows = tuple(_vector(item, 3, "point") for item in positions_m)
    if not rows:
        raise ValueError("point visualization requires at least one position")
    return _primitive(
        primitive_id,
        layer,
        group,
        source,
        VisualizationPrimitiveKind.POINT_SET,
        ArrayValue((1, len(rows), 3), tuple(value for row in rows for value in row), dtype="float64"),
        frame_id,
        color_rgba,
        size,
        lifetime,
        environment_index,
        metadata,
    )


def lines(
    primitive_id: str,
    segments_m: Sequence[Sequence[Sequence[float]]],
    **kwargs: Any,
) -> VisualizationPrimitive:
    rows = tuple(tuple(_vector(point, 3, "line endpoint") for point in segment) for segment in segments_m)
    if not rows or any(len(segment) != 2 for segment in rows):
        raise ValueError("line visualization requires one or more endpoint pairs")
    return _primitive_from_kwargs(
        primitive_id,
        VisualizationPrimitiveKind.LINE_LIST,
        ArrayValue(
            (1, len(rows), 2, 3),
            tuple(value for segment in rows for point in segment for value in point),
            dtype="float64",
        ),
        "lines",
        kwargs,
    )


def poses(
    primitive_id: str,
    values: Sequence[tuple[Sequence[float], Sequence[float]]],
    **kwargs: Any,
) -> VisualizationPrimitive:
    rows = tuple(
        (*_vector(position, 3, "pose position"), *_unit_quaternion(orientation))
        for position, orientation in values
    )
    if not rows:
        raise ValueError("pose visualization requires at least one pose")
    return _primitive_from_kwargs(
        primitive_id,
        VisualizationPrimitiveKind.COORDINATE_AXES,
        ArrayValue((1, len(rows), 7), tuple(value for row in rows for value in row), dtype="float64"),
        "poses",
        kwargs,
    )


def labels(
    primitive_id: str,
    positions_m: Sequence[Sequence[float]],
    text: Sequence[str],
    **kwargs: Any,
) -> VisualizationPrimitive:
    rows = tuple(_vector(item, 3, "label position") for item in positions_m)
    labels_ = tuple(text)
    if not rows or len(rows) != len(labels_) or any(type(item) is not str or not item for item in labels_):
        raise ValueError("label positions and non-empty text must have the same positive length")
    return _primitive_from_kwargs(
        primitive_id,
        VisualizationPrimitiveKind.TEXT,
        ArrayValue((1, len(rows), 3), tuple(value for row in rows for value in row), dtype="float64"),
        "labels",
        kwargs,
        text=(labels_,),
    )


def boxes(
    primitive_id: str,
    values: Sequence[tuple[Sequence[float], Sequence[float], Sequence[float]]],
    **kwargs: Any,
) -> VisualizationPrimitive:
    rows = tuple(
        (*_vector(center, 3, "box center"), *_positive_vector(size, "box size"), *_unit_quaternion(orientation))
        for center, size, orientation in values
    )
    if not rows:
        raise ValueError("box visualization requires at least one box")
    return _primitive_from_kwargs(
        primitive_id,
        VisualizationPrimitiveKind.BOUNDING_BOX,
        ArrayValue((1, len(rows), 10), tuple(value for row in rows for value in row), dtype="float64"),
        "boxes",
        kwargs,
    )


def trajectory(
    primitive_id: str,
    positions_m: Sequence[Sequence[float]],
    *,
    sample_times_s: Sequence[float] | None = None,
    **kwargs: Any,
) -> VisualizationPrimitive:
    rows = tuple(_vector(item, 3, "trajectory position") for item in positions_m)
    if len(rows) < 2:
        raise ValueError("trajectory visualization requires at least two positions")
    times = None
    if sample_times_s is not None:
        normalized = tuple(_finite_nonnegative(item, "sample time") for item in sample_times_s)
        if len(normalized) != len(rows) or any(right <= left for left, right in pairwise(normalized)):
            raise ValueError("trajectory sample times must match positions and increase strictly")
        times = ArrayValue((1, len(normalized)), normalized, dtype="float64")
    return _primitive_from_kwargs(
        primitive_id,
        VisualizationPrimitiveKind.TRAJECTORY,
        ArrayValue((1, len(rows), 3), tuple(value for row in rows for value in row), dtype="float64"),
        "trajectories",
        kwargs,
        sample_times_s=times,
    )


def mesh_resource(
    resource_id: str,
    vertices_m: Sequence[Sequence[float]],
    triangle_indices: Sequence[Sequence[int]],
) -> VisualizationMeshResource:
    """Create immutable local-space triangle topology for one or more mesh instances."""

    vertices = tuple(_vector(row, 3, "mesh vertex") for row in vertices_m)
    if not vertices:
        raise ValueError("mesh visualization requires at least one vertex")
    triangles: list[tuple[int, int, int]] = []
    for row in triangle_indices:
        values = tuple(row)
        if len(values) != 3 or any(type(index) is not int for index in values):
            raise TypeError("mesh triangle indices must contain exact integer triples")
        triangles.append(cast(tuple[int, int, int], values))
    if not triangles:
        raise ValueError("mesh visualization requires at least one triangle")
    return VisualizationMeshResource(
        _name(resource_id, "mesh resource_id"),
        ArrayValue((len(vertices), 3), tuple(value for row in vertices for value in row), dtype="float32"),
        ArrayValue((len(triangles), 3), tuple(value for row in triangles for value in row), dtype="int32"),
    )


def mesh_instances(
    primitive_id: str,
    resource_id: str,
    values: Sequence[tuple[Sequence[float], Sequence[float], Sequence[float]]],
    *,
    style: VisualizationMeshStyle | str = VisualizationMeshStyle.SOLID,
    **kwargs: Any,
) -> VisualizationPrimitive:
    """Create batched render-only instances of an immutable mesh resource."""

    rows = tuple(
        (
            *_vector(position, 3, "mesh position"),
            *_unit_quaternion(orientation),
            *_positive_vector(scale, "mesh scale"),
        )
        for position, orientation, scale in values
    )
    if not rows:
        raise ValueError("mesh visualization requires at least one instance")
    try:
        normalized_style = VisualizationMeshStyle(style)
    except (TypeError, ValueError):
        raise ValueError("mesh visualization style is invalid") from None
    return _primitive_from_kwargs(
        primitive_id,
        VisualizationPrimitiveKind.MESH_INSTANCE,
        ArrayValue((1, len(rows), 10), tuple(value for row in rows for value in row), dtype="float64"),
        "meshes",
        kwargs,
        mesh_resource_id=_name(resource_id, "mesh resource_id"),
        mesh_style=normalized_style,
    )


def _primitive_from_kwargs(
    primitive_id: str,
    kind: VisualizationPrimitiveKind,
    geometry: ArrayValue,
    default_group: str,
    kwargs: dict[str, Any],
    **extra: Any,
) -> VisualizationPrimitive:
    unknown = set(kwargs) - {
        "layer", "group", "frame_id", "color_rgba", "size", "lifetime", "source", "environment_index", "metadata"
    }
    if unknown:
        raise TypeError(f"unsupported visualization options: {', '.join(sorted(unknown))}")
    return _primitive(
        primitive_id,
        kwargs.pop("layer", "debug"),
        kwargs.pop("group", default_group),
        kwargs.pop("source", "application"),
        kind,
        geometry,
        kwargs.pop("frame_id", "world"),
        kwargs.pop("color_rgba", (1.0, 1.0, 1.0, 1.0)),
        kwargs.pop("size", 1.0),
        kwargs.pop("lifetime", None),
        kwargs.pop("environment_index", 0),
        kwargs.pop("metadata", None),
        **extra,
    )


def _primitive(
    primitive_id: str,
    layer: str,
    group: str,
    source: str,
    kind: VisualizationPrimitiveKind,
    geometry: ArrayValue,
    frame_id: str,
    color_rgba: Sequence[float],
    size: float,
    lifetime: VisualizationLifetime | None,
    environment_index: int,
    metadata: Mapping[str, object] | None,
    **extra: Any,
) -> VisualizationPrimitive:
    if type(environment_index) is not int or environment_index < 0:
        raise TypeError("environment_index must be a non-negative exact integer")
    values = dict(metadata or {})
    if "fastsim.frame_id" in values:
        raise ValueError("metadata key 'fastsim.frame_id' is owned by FastSim")
    values["fastsim.frame_id"] = _name(frame_id, "frame_id")
    return VisualizationPrimitive(
        primitive_id=_name(primitive_id, "primitive_id"),
        layer=_name(layer, "layer"),
        group=_name(group, "group"),
        source=_name(source, "source"),
        kind=kind,
        geometry_m=geometry,
        environment_indices=(environment_index,),
        color_rgba=cast(tuple[float, float, float, float], tuple(float(item) for item in color_rgba)),
        size=float(size),
        lifetime=VisualizationLifetime.persistent() if lifetime is None else lifetime,
        metadata=FrozenMap(values),
        **extra,
    )


def _name(value: object, label: str) -> str:
    if type(value) is not str or _NAME.fullmatch(value) is None:
        raise TypeError(f"visualization {label} must be a stable ASCII identifier")
    return value


def _vector(value: Sequence[float], width: int, label: str) -> tuple[float, ...]:
    try:
        result = tuple(float(item) for item in value)
    except (TypeError, ValueError) as error:
        raise TypeError(f"visualization {label} must be numeric") from error
    if len(result) != width or not all(math.isfinite(item) for item in result):
        raise ValueError(f"visualization {label} must contain {width} finite values")
    return result


def _positive_vector(value: Sequence[float], label: str) -> tuple[float, float, float]:
    result = cast(tuple[float, float, float], _vector(value, 3, label))
    if any(item <= 0.0 for item in result):
        raise ValueError(f"visualization {label} values must be positive")
    return result


def _unit_quaternion(value: Sequence[float]) -> tuple[float, float, float, float]:
    result = cast(tuple[float, float, float, float], _vector(value, 4, "orientation"))
    norm = math.sqrt(sum(item * item for item in result))
    if not math.isclose(norm, 1.0, rel_tol=0.0, abs_tol=1e-5):
        raise ValueError("visualization orientation must be a unit XYZW quaternion")
    return result


def _generation(value: object) -> int:
    if type(value) is not int or not 1 <= value <= _MAX_GENERATION:
        raise TypeError("visualization generation must be a positive exact integer")
    return value


def _finite_nonnegative(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"visualization {label} must be numeric")
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"visualization {label} must be finite and non-negative")
    return result


def _finite(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"visualization {label} must be numeric")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"visualization {label} must be finite")
    return result


def _numeric_map(value: Mapping[str, float], label: str) -> FrozenMap:
    normalized: dict[str, float] = {}
    for name, item in value.items():
        normalized[_name(name, f"{label} name")] = _finite(item, label)
    if not normalized:
        raise ValueError(f"visualization {label} must not be empty")
    return FrozenMap(normalized)


def _record_identity(value: _VisualizationRecordIdentity) -> None:
    sequence = value.sequence
    sim_tick = value.sim_tick
    object.__setattr__(value, "run_id", _name(value.run_id, "run_id"))
    object.__setattr__(value, "generation", _generation(value.generation))
    if type(sequence) is not int or sequence < 0:
        raise TypeError("visualization sequence must be a non-negative exact integer")
    if type(sim_tick) is not int or sim_tick < 0:
        raise TypeError("visualization sim_tick must be a non-negative exact integer")
    object.__setattr__(value, "sim_time_s", _finite_nonnegative(value.sim_time_s, "sim_time_s"))


def _deadline(value: float | None) -> float | None:
    if value is None:
        return None
    duration = _finite_nonnegative(value, "deadline_s")
    if duration <= 0.0:
        raise ValueError("visualization deadline_s must be positive")
    return time.monotonic() + duration


__all__ = (
    "VISUALIZATION_NATIVE_OVERLAY_CAPABILITY",
    "VISUALIZATION_SERVICE_ID",
    "VISUALIZATION_SERVICE_KEY",
    "VisualizationClearResult",
    "VisualizationError",
    "VisualizationErrorCode",
    "VisualizationEventRecord",
    "VisualizationLifetime",
    "VisualizationLifetimeMode",
    "VisualizationMeshResource",
    "VisualizationMeshStyle",
    "VisualizationMetricRecord",
    "VisualizationPrimitive",
    "VisualizationPrimitiveKind",
    "VisualizationPublishResult",
    "VisualizationService",
    "VisualizationSeverity",
    "VisualizationSnapshot",
    "boxes",
    "labels",
    "lines",
    "mesh_instances",
    "mesh_resource",
    "points",
    "poses",
    "trajectory",
)
