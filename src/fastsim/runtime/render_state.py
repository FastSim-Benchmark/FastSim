"""Portable recorded render-state capture and application contracts."""

from __future__ import annotations

import asyncio
import math
import re
import threading
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from fractions import Fraction
from typing import Any, Protocol, cast, final
from types import MappingProxyType

import numpy as np

from ._validation import normalize_timeout
from .errors import RuntimeInvariantError

RENDER_STATE_CAPTURE_SERVICE_KEY = "render.state.capture"
RENDER_STATE_CAPTURE_SERVICE_ID = "fastsim.render-state.capture@1"
RENDER_STATE_APPLY_SERVICE_KEY = "render.state.apply"
RENDER_STATE_APPLY_SERVICE_ID = "fastsim.render-state.apply@1"
RECORDED_RENDER_STATE_SCHEMA_VERSION = "fastsim-recorded-render-state/1"
ARTICULATION_RENDER_STATE_SCHEMA_VERSION = "fastsim-articulation-render-state/1"
RIGID_RENDER_STATE_SCHEMA_VERSION = "fastsim-rigid-render-state/1"
PARTICLE_FLUID_RENDER_STATE_SCHEMA_VERSION = "fastsim-particle-fluid-render-state/1"
RENDER_STATE_APPLY_RESULT_SCHEMA_VERSION = "fastsim-render-state-apply-result/1"

# UniRoboSim provider handoff.  The capability guarantees whole-frame preflight
# and atomic application with no physics step.  Per-entity commands and position
# targets are intentionally insufficient.
RENDER_STATE_WRITE_CAPABILITY = "render.state.apply@1"
RENDER_STATE_WRITE_PORT = "World.apply_render_state"

_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,255}$")
_ENTITY_ID = re.compile(r"^(?:robots|articulations|objects|fluids|deformables)\.[A-Za-z][A-Za-z0-9_-]{0,127}$")
_JOINT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_.:/-]{0,127}$")
_GEOMETRY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,511}$")
_MAX_ITEMS = 65_536
_MAX_FLUID_BYTES = 64 * 1024 * 1024
_MAX_FRAME_BYTES = 256 * 1024 * 1024
_MAX_CAPTURE_RATE_HZ = 240.0


class RenderStateApplyStatus(StrEnum):
    """Portable settlement for one frame application."""

    APPLIED = "applied"
    REJECTED = "rejected"


class RenderStateErrorCode(StrEnum):
    """Stable application failures detached from a simulator SDK."""

    BACKEND_ERROR = "backend_error"
    CLOSED = "closed"
    INTEGRITY = "integrity"
    INVALID_REQUEST = "invalid_request"
    STALE_GENERATION = "stale_generation"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    UNSUPPORTED = "unsupported"


class RenderStateError(RuntimeError):
    """Typed recorded-render-state service failure."""

    def __init__(self, code: RenderStateErrorCode, message: str) -> None:
        if type(code) is not RenderStateErrorCode:
            raise TypeError("render-state error code is invalid")
        if type(message) is not str or not message or "\x00" in message:
            raise TypeError("render-state error message must be a non-empty exact string")
        self.code = code
        self.message = message[:4096]
        self.service_id = RENDER_STATE_APPLY_SERVICE_ID
        super().__init__(f"{self.service_id}: {code.value}: {self.message}")
        self.__cause__ = None
        self.__context__ = None


@dataclass(frozen=True, slots=True)
class ArticulationRenderState:
    """Visual articulation state shared by robots and ordinary articulations."""

    entity_id: str
    joint_names: tuple[str, ...]
    joint_positions: tuple[float, ...]
    joint_velocities: tuple[float, ...]
    joint_position_units: tuple[str, ...]
    joint_velocity_units: tuple[str, ...]
    root_position_m: tuple[float, float, float] | None = None
    root_orientation_xyzw: tuple[float, float, float, float] | None = None
    root_linear_velocity_m_s: tuple[float, float, float] | None = None
    root_angular_velocity_rad_s: tuple[float, float, float] | None = None
    schema_version: str = field(default=ARTICULATION_RENDER_STATE_SCHEMA_VERSION, init=False)

    def __post_init__(self) -> None:
        _entity(self.entity_id, ("robots.", "articulations."))
        if (
            type(self.joint_names) is not tuple
            or not self.joint_names
            or any(type(name) is not str or _JOINT_NAME.fullmatch(name) is None for name in self.joint_names)
            or len(self.joint_names) != len(set(self.joint_names))
        ):
            raise ValueError("articulation render-state joint_names are invalid")
        positions = _float_tuple(self.joint_positions, "articulation render-state joint_positions")
        velocities = _float_tuple(self.joint_velocities, "articulation render-state joint_velocities")
        if len(positions) != len(self.joint_names):
            raise ValueError("articulation render-state positions must match joint_names")
        if len(velocities) != len(self.joint_names):
            raise ValueError("articulation render-state velocities must match joint_names")
        if (
            type(self.joint_position_units) is not tuple
            or len(self.joint_position_units) != len(self.joint_names)
            or any(type(unit) is not str or unit not in {"m", "rad"} for unit in self.joint_position_units)
        ):
            raise ValueError("articulation render-state units must match joint_names and use m or rad")
        expected_velocity_units = tuple(f"{unit}/s" for unit in self.joint_position_units)
        if self.joint_velocity_units != expected_velocity_units:
            raise ValueError("articulation render-state velocity units must close position units")
        object.__setattr__(self, "joint_positions", positions)
        object.__setattr__(self, "joint_velocities", velocities)
        root_values = (
            self.root_position_m,
            self.root_orientation_xyzw,
            self.root_linear_velocity_m_s,
            self.root_angular_velocity_rad_s,
        )
        if any(value is not None for value in root_values):
            if any(value is None for value in root_values):
                raise ValueError("articulation root pose/twist fields must be supplied together")
            assert self.root_position_m is not None
            assert self.root_orientation_xyzw is not None
            assert self.root_linear_velocity_m_s is not None
            assert self.root_angular_velocity_rad_s is not None
            object.__setattr__(self, "root_position_m", _vector(self.root_position_m, 3, "articulation root position"))
            root_orientation = _unit_quaternion(
                self.root_orientation_xyzw,
                "articulation root orientation",
            )
            object.__setattr__(self, "root_orientation_xyzw", root_orientation)
            object.__setattr__(
                self,
                "root_linear_velocity_m_s",
                _vector(self.root_linear_velocity_m_s, 3, "articulation root linear velocity"),
            )
            object.__setattr__(
                self,
                "root_angular_velocity_rad_s",
                _vector(self.root_angular_velocity_rad_s, 3, "articulation root angular velocity"),
            )


@dataclass(frozen=True, slots=True)
class RigidRenderState:
    """Visual world pose for one free rigid object."""

    entity_id: str
    position_m: tuple[float, float, float]
    orientation_xyzw: tuple[float, float, float, float]
    linear_velocity_m_s: tuple[float, float, float]
    angular_velocity_rad_s: tuple[float, float, float]
    schema_version: str = field(default=RIGID_RENDER_STATE_SCHEMA_VERSION, init=False)

    def __post_init__(self) -> None:
        _entity(self.entity_id, ("objects.",))
        object.__setattr__(self, "position_m", _vector(self.position_m, 3, "rigid render-state position_m"))
        object.__setattr__(
            self,
            "orientation_xyzw",
            _unit_quaternion(self.orientation_xyzw, "rigid render-state orientation_xyzw"),
        )
        object.__setattr__(
            self,
            "linear_velocity_m_s",
            _vector(self.linear_velocity_m_s, 3, "rigid render-state linear_velocity_m_s"),
        )
        object.__setattr__(
            self,
            "angular_velocity_rad_s",
            _vector(self.angular_velocity_rad_s, 3, "rigid render-state angular_velocity_rad_s"),
        )


@dataclass(frozen=True, slots=True)
class ParticleFluidRenderState:
    """World positions packed as immutable little-endian float32 XYZ rows.

    Core deliberately does not compress or quantize this buffer.  The Record FSR
    worker owns storage codecs; Core only drops velocity and Python scalar objects.
    """

    entity_id: str
    particle_count: int
    positions_f32le: bytes
    colors_rgba_f32le: bytes | None = None
    encoding: str = field(default="f32le-xyz", init=False)
    schema_version: str = field(default=PARTICLE_FLUID_RENDER_STATE_SCHEMA_VERSION, init=False)

    def __post_init__(self) -> None:
        _entity(self.entity_id, ("fluids.",))
        count = _positive_int(self.particle_count, "particle-fluid render-state particle_count")
        if type(self.positions_f32le) is not bytes:
            raise TypeError("particle-fluid render-state positions_f32le must be immutable bytes")
        expected = count * 3 * 4
        if expected > _MAX_FLUID_BYTES or len(self.positions_f32le) != expected:
            raise ValueError("particle-fluid render-state byte length differs from its particle shape")
        values = np.frombuffer(self.positions_f32le, dtype="<f4")
        if not bool(np.isfinite(values).all()):
            raise ValueError("particle-fluid render-state positions must be finite")

        if self.colors_rgba_f32le is not None:
            if type(self.colors_rgba_f32le) is not bytes or len(self.colors_rgba_f32le) != count * 16:
                raise ValueError("particle-fluid RGBA byte length differs from particle shape")
            colors = np.frombuffer(self.colors_rgba_f32le, dtype="<f4")
            if not bool(np.isfinite(colors).all()) or bool(((colors < 0) | (colors > 1)).any()):
                raise ValueError("particle-fluid RGBA must be finite normalized values")

    def positions_m(self) -> np.ndarray:
        """Return a read-only zero-copy ``[particle, xyz]`` view."""

        result = np.frombuffer(self.positions_f32le, dtype="<f4").reshape(self.particle_count, 3)
        result.flags.writeable = False
        return result


@dataclass(frozen=True, slots=True)
class DeformableRenderState:
    """World positions packed as immutable little-endian float32 XYZ rows.

    Core deliberately does not compress or quantize this buffer.  The Record FSR
    worker owns storage codecs; Core only drops velocity and Python scalar objects.
    """

    entity_id: str
    node_count: int
    positions_f32le: bytes
    encoding: str = field(default="f32le-xyz", init=False)
    schema_version: str = field(default="fastsim-deformable-render-state/1", init=False)

    def __post_init__(self) -> None:
        _entity(self.entity_id, ("deformables.",))
        count = _positive_int(self.node_count, "deformable render-state node_count")
        if type(self.positions_f32le) is not bytes:
            raise TypeError("deformable render-state positions_f32le must be immutable bytes")
        expected = count * 3 * 4
        if expected > _MAX_FLUID_BYTES or len(self.positions_f32le) != expected:
            raise ValueError("deformable render-state byte length differs from its particle shape")
        values = np.frombuffer(self.positions_f32le, dtype="<f4")
        if not bool(np.isfinite(values).all()):
            raise ValueError("deformable render-state positions must be finite")

    def positions_m(self) -> np.ndarray:
        """Return a read-only zero-copy ``[node, xyz]`` view."""

        result = np.frombuffer(self.positions_f32le, dtype="<f4").reshape(self.node_count, 3)
        result.flags.writeable = False
        return result


@dataclass(frozen=True, slots=True)
class DeformableRenderTopology:
    entity_id: str
    topology: str
    rest_positions_m: tuple[tuple[float, float, float], ...]
    surface_triangles: tuple[tuple[int, int, int], ...] = ()
    tetrahedra: tuple[tuple[int, int, int, int], ...] = ()

    def __post_init__(self) -> None:
        _entity(self.entity_id, ("deformables.",))
        if self.topology not in {"surface", "volume"} or not self.rest_positions_m:
            raise ValueError("invalid deformable topology")
        for point in self.rest_positions_m:
            _vector(point, 3, "deformable rest position")
        for faces, width in ((self.surface_triangles, 3), (self.tetrahedra, 4)):
            for face in faces:
                if len(face) != width or len(set(face)) != width or any(type(i) is not int or not 0 <= i < len(self.rest_positions_m) for i in face):
                    raise ValueError("deformable topology index out of range")


@dataclass(frozen=True, slots=True)
class GeometryRenderState:
    """Actual world pose of one catalogued geometry at the frame's commit."""

    geometry_id: str
    position_m: tuple[float, float, float]
    orientation_xyzw: tuple[float, float, float, float]

    def __post_init__(self) -> None:
        _geometry_ids((self.geometry_id,))
        object.__setattr__(self, "position_m", _vector(self.position_m, 3, "geometry position"))
        object.__setattr__(self, "orientation_xyzw", _unit_quaternion(self.orientation_xyzw, "geometry orientation"))


@dataclass(frozen=True, slots=True)
class RecordedRenderStateEnvelope:
    """One coherent post-commit visual frame, with optional sampled geometry."""

    sequence: int
    record_sequence: int | None
    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    articulations: tuple[ArticulationRenderState, ...]
    rigids: tuple[RigidRenderState, ...]
    particle_fluids: tuple[ParticleFluidRenderState, ...]
    estimated_size_bytes: int
    geometry_states: tuple[GeometryRenderState, ...] | None = None
    deformables: tuple[DeformableRenderState, ...] = ()
    deformable_topologies: tuple[DeformableRenderTopology, ...] = ()
    schema_version: str = field(default=RECORDED_RENDER_STATE_SCHEMA_VERSION, init=False)

    def __post_init__(self) -> None:
        _positive_int(self.sequence, "recorded render-state sequence")
        if self.record_sequence is not None:
            _positive_int(self.record_sequence, "recorded render-state record_sequence")
        _run(self.run_id)
        _positive_int(self.generation, "recorded render-state generation")
        _nonnegative_int(self.sim_tick, "recorded render-state sim_tick")
        object.__setattr__(self, "sim_time_s", _nonnegative_float(self.sim_time_s, "recorded render-state time"))
        _exact_tuple(self.articulations, ArticulationRenderState, "recorded render-state articulations")
        _exact_tuple(self.rigids, RigidRenderState, "recorded render-state rigids")
        _exact_tuple(self.particle_fluids, ParticleFluidRenderState, "recorded render-state particle_fluids")
        _exact_tuple(self.deformables, DeformableRenderState, "recorded deformables")
        if self.geometry_states is not None:
            _exact_tuple(self.geometry_states, GeometryRenderState, "recorded render-state geometry")
            _geometry_ids(tuple(item.geometry_id for item in self.geometry_states))
        ids = tuple(
            state.entity_id
            for states in (self.articulations, self.rigids, self.particle_fluids, self.deformables)
            for state in states
        )
        if not ids or len(ids) != len(set(ids)):
            raise ValueError("recorded render-state frame must contain unique non-empty entity state")
        size = _positive_int(self.estimated_size_bytes, "recorded render-state estimated_size_bytes")
        if size > _MAX_FRAME_BYTES:
            raise ValueError("recorded render-state frame exceeds the public payload limit")


@dataclass(frozen=True, slots=True)
class RenderStateApplyResult:
    """Target settlement retaining source and target timeline identities."""

    status: RenderStateApplyStatus
    source_run_id: str
    source_generation: int
    source_sim_tick: int
    target_run_id: str
    target_generation: int
    target_sim_tick: int
    applied_entity_count: int
    error_code: RenderStateErrorCode | None = None
    message: str | None = None
    appearance_conversion_notes: tuple[str, ...] = ()
    render_visibility_overrides: tuple[Mapping[str, str], ...] = ()
    schema_version: str = field(default=RENDER_STATE_APPLY_RESULT_SCHEMA_VERSION, init=False)

    def __post_init__(self) -> None:
        if type(self.status) is not RenderStateApplyStatus:
            raise TypeError("render-state apply status is invalid")
        _run(self.source_run_id)
        _run(self.target_run_id)
        _positive_int(self.source_generation, "render-state source generation")
        _positive_int(self.target_generation, "render-state target generation")
        _nonnegative_int(self.source_sim_tick, "render-state source tick")
        _nonnegative_int(self.target_sim_tick, "render-state target tick")
        _nonnegative_int(self.applied_entity_count, "render-state applied entity count")
        if type(self.appearance_conversion_notes) is not tuple or any(type(note) is not str for note in self.appearance_conversion_notes):
            raise TypeError("appearance conversion notes must be strings")
        if type(self.render_visibility_overrides) is not tuple or len(self.render_visibility_overrides) > 32:
            raise TypeError("visibility receipts must be a bounded tuple")
        receipt_fields = {"entity_id", "relative_prim_path", "native_prim_path", "expected_visibility", "before_visibility", "before_effective_visibility", "visibility", "effective_visibility"}
        for item in self.render_visibility_overrides:
            if not isinstance(item, Mapping) or set(item) != receipt_fields or any(type(v) is not str for v in item.values()):
                raise ValueError("visibility receipt fields are invalid")
            _render_visibility_options(( {k: item[k] for k in ("entity_id", "relative_prim_path", "expected_visibility", "visibility")}, ))
            if item["before_visibility"] != "invisible" or item["before_effective_visibility"] != "invisible" or item["effective_visibility"] != "inherited" or not item["native_prim_path"].startswith("/"):
                raise ValueError("visibility receipt does not prove the requested change")
        if self.status is not RenderStateApplyStatus.APPLIED and self.render_visibility_overrides:
            raise ValueError("rejected result cannot contain applied visibility receipts")
        object.__setattr__(self, "render_visibility_overrides", tuple(MappingProxyType(dict(item)) for item in self.render_visibility_overrides))
        if self.status is RenderStateApplyStatus.APPLIED:
            if self.error_code is not None or self.message is not None or self.applied_entity_count <= 0:
                raise ValueError("applied render-state result cannot contain an error")
        elif type(self.error_code) is not RenderStateErrorCode or type(self.message) is not str or not self.message:
            raise ValueError("rejected render-state result requires a typed error and message")


class RenderStateSubscription:
    """Bounded lossless capture subscription."""

    __slots__ = (
        "_capacity",
        "_closed",
        "_condition",
        "_geometry_generation",
        "_geometry_ids",
        "_geometry_index",
        "_geometry_rate",
        "_items",
        "_on_close",
        "_rate_hz",
    )

    def __init__(
        self,
        capacity: int,
        rate_hz: float,
        on_close: Callable[[RenderStateSubscription], None],
        geometry_ids: tuple[str, ...] | None = None,
        geometry_rate_hz: float | None = None,
    ) -> None:
        if type(capacity) is not int or not 1 <= capacity <= _MAX_ITEMS:
            raise ValueError(f"render-state capacity must be an exact integer in [1, {_MAX_ITEMS}]")
        self._capacity = capacity
        self._rate_hz = _capture_rate(rate_hz)
        if (geometry_ids is None) != (geometry_rate_hz is None):
            raise ValueError("geometry_ids and geometry_rate_hz must be supplied together")
        self._geometry_ids = None if geometry_ids is None else _geometry_ids(geometry_ids)
        self._geometry_rate = None if geometry_rate_hz is None else Fraction(str(_capture_rate(geometry_rate_hz)))
        if self._geometry_rate is not None and self._geometry_rate > Fraction(str(self._rate_hz)):
            raise ValueError("geometry capture rate must not exceed the source rate")
        self._geometry_generation: int | None = None
        self._geometry_index = -1
        self._on_close = on_close
        self._items: deque[RecordedRenderStateEnvelope] = deque()
        self._closed = False
        self._condition = threading.Condition()

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    @property
    def queued_items(self) -> int:
        with self._condition:
            return len(self._items)

    def get(self, timeout: float | None = None) -> RecordedRenderStateEnvelope:
        timeout = normalize_timeout(timeout, "render-state subscription timeout")
        with self._condition:
            ready = self._condition.wait_for(lambda: bool(self._items) or self._closed, timeout)
            if not ready:
                raise TimeoutError("render-state subscription timed out")
            if self._items:
                return self._items.popleft()
            raise RuntimeError("render-state subscription is closed")

    async def get_async(self, timeout: float | None = None) -> RecordedRenderStateEnvelope:
        return await asyncio.to_thread(self.get, timeout)

    def close(self) -> None:
        notify = False
        with self._condition:
            if not self._closed:
                self._closed = True
                self._condition.notify_all()
                notify = True
        if notify:
            self._on_close(self)

    def _is_full(self) -> bool:
        with self._condition:
            return not self._closed and len(self._items) >= self._capacity

    def _publish(self, envelope: RecordedRenderStateEnvelope) -> bool:
        with self._condition:
            if self._closed:
                return False
            if len(self._items) >= self._capacity:
                raise RuntimeInvariantError("required render-state subscription overflowed")
            self._items.append(envelope)
            self._condition.notify()
            return True

    def _is_due(self, previous_tick: int, tick: int, physics_hz: Fraction) -> bool:
        rate = Fraction(str(self._rate_hz))
        return (tick * rate) // physics_hz > (previous_tick * rate) // physics_hz

    def _geometry_due(self, generation: int, tick: int, physics_hz: Fraction) -> bool:
        return self._geometry_rate is not None and (
            self._geometry_generation != generation
            or (tick * self._geometry_rate) // physics_hz > self._geometry_index
        )

    def _close_from_hub(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()


@dataclass(frozen=True, slots=True)
class _RenderCaptureSelection:
    """Authority-owned selection frozen before native reads, never recomputed at publish."""

    owner: object
    epoch: int
    sequence: int
    generation: int
    previous_tick: int
    tick: int
    subscriptions: tuple[RenderStateSubscription, ...]
    geometry_samples: tuple[tuple[RenderStateSubscription, int], ...]
    geometry_ids: tuple[str, ...] | None


class RenderStateHub:
    """History-free ordered fanout for post-commit render frames."""

    __slots__ = (
        "_allocator",
        "_closed",
        "_epoch",
        "_generation",
        "_lock",
        "_physics_hz",
        "_publish_lock",
        "_run_id",
        "_sequence",
        "_subscriptions",
    )

    def __init__(
        self,
        run_id: str,
        *,
        physics_hz: float = 60.0,
        record_sequence_allocator: Callable[[], int] | None = None,
    ) -> None:
        self._run_id = _run(run_id)
        self._physics_hz = Fraction(str(_positive_rate(physics_hz, label="render-state physics_hz")))
        if record_sequence_allocator is not None and not callable(record_sequence_allocator):
            raise TypeError("render-state record_sequence_allocator must be callable or None")
        self._allocator = record_sequence_allocator
        self._subscriptions: tuple[RenderStateSubscription, ...] = ()
        self._sequence = 0
        self._epoch = 0
        self._generation: int | None = None
        self._closed = False
        self._lock = threading.Lock()
        self._publish_lock = threading.Lock()

    @property
    def has_subscribers(self) -> bool:
        return bool(self._subscriptions)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscriptions)

    @property
    def last_sequence(self) -> int:
        with self._publish_lock:
            return self._sequence

    def subscribe(
        self, *, capacity: int = 8, rate_hz: float = 30.0,
        geometry_ids: tuple[str, ...] | None = None, geometry_rate_hz: float | None = None,
    ) -> RenderStateSubscription:
        subscription = RenderStateSubscription(capacity, rate_hz, self._remove, geometry_ids, geometry_rate_hz)
        with self._lock:
            if self._closed:
                raise RuntimeError("render-state hub is closed")
            self._subscriptions = (*self._subscriptions, subscription)
        return subscription

    def capture_due(self, previous_tick: int, tick: int) -> bool:
        """Return whether any live subscriber samples this committed tick."""

        _nonnegative_int(previous_tick, "render-state previous tick")
        _nonnegative_int(tick, "render-state tick")
        if tick <= previous_tick:
            raise ValueError("render-state sampling tick must advance")
        subscriptions = self._subscriptions
        return any(
            not subscription.closed and subscription._is_due(previous_tick, tick, self._physics_hz)
            for subscription in subscriptions
        )

    def begin_capture(self, generation: int, previous_tick: int, tick: int) -> _RenderCaptureSelection | None:
        """Freeze subscribers and geometry due clocks before any native read."""
        _positive_int(generation, "render-state generation")
        _nonnegative_int(previous_tick, "render-state previous tick")
        _nonnegative_int(tick, "render-state tick")
        if tick <= previous_tick:
            raise ValueError("render-state sampling tick must advance")
        with self._publish_lock:
            if self._closed or (self._generation is not None and generation < self._generation):
                return None
            if generation != self._generation:
                self._generation = generation
                self._epoch += 1
            with self._lock:
                subscriptions = tuple(
                    subscription for subscription in self._subscriptions
                    if not subscription.closed and subscription._is_due(previous_tick, tick, self._physics_hz)
                )
            if not subscriptions:
                return None
            samples = tuple(
                (subscription, int((tick * subscription._geometry_rate) // self._physics_hz))
                for subscription in subscriptions
                if subscription._geometry_rate is not None
                and subscription._geometry_due(generation, tick, self._physics_hz)
            )
            ids = None if not samples else tuple(sorted({
                item for subscription, _ in samples for item in subscription._geometry_ids or ()
            }))
            return _RenderCaptureSelection(
                self, self._epoch, self._sequence, generation, previous_tick, tick, subscriptions, samples, ids,
            )

    def geometry_capture_ids(self, generation: int, previous_tick: int, tick: int) -> tuple[str, ...] | None:
        """Preview due geometry; producers must retain begin_capture() through publish()."""
        capture = self.begin_capture(generation, previous_tick, tick)
        return None if capture is None else capture.geometry_ids

    def invalidate_captures(self) -> None:
        """Retire pending selections at reset, restore, failure or terminal cut."""
        with self._publish_lock:
            self._epoch += 1
            for subscription in self._subscriptions:
                subscription._geometry_generation = None
                subscription._geometry_index = -1

    def publish(
        self,
        *,
        previous_sim_tick: int,
        generation: int,
        sim_tick: int,
        sim_time_s: float,
        articulations: tuple[ArticulationRenderState, ...],
        rigids: tuple[RigidRenderState, ...],
        particle_fluids: tuple[ParticleFluidRenderState, ...],
        geometry_states: tuple[GeometryRenderState, ...] | None = None,
        capture: _RenderCaptureSelection | None = None,
        deformables: tuple[DeformableRenderState, ...] = (),
        deformable_topologies: tuple[DeformableRenderTopology, ...] = (),
    ) -> RecordedRenderStateEnvelope | None:
        if capture is None:
            capture = self.begin_capture(generation, previous_sim_tick, sim_tick)
            if capture is None:
                return None
        if type(capture) is not _RenderCaptureSelection or capture.owner is not self:
            raise RuntimeInvariantError("render-state capture selection belongs to a different hub")
        if (generation, previous_sim_tick, sim_tick) != (capture.generation, capture.previous_tick, capture.tick):
            raise RuntimeInvariantError("render-state capture selection clock changed")
        with self._publish_lock:
            if self._closed or capture.epoch != self._epoch or capture.generation != self._generation:
                return None
            if capture.sequence != self._sequence:
                raise RuntimeInvariantError("render-state capture selection was already consumed or superseded")
            # Validation uses the original selection even if a subscriber closed
            # while native data was being read. A newly joined subscriber waits.
            due_ids = capture.geometry_ids
            actual_ids = None if geometry_states is None else tuple(item.geometry_id for item in geometry_states)
            if actual_ids != due_ids:
                raise RuntimeInvariantError("recorded geometry does not close the due capture selection")
            subscriptions = tuple(subscription for subscription in capture.subscriptions if not subscription.closed)
            if not subscriptions:
                return None
            if any(subscription._is_full() for subscription in subscriptions):
                raise RuntimeInvariantError("required render-state subscription overflowed")
            self._sequence += 1
            record_sequence = None if self._allocator is None else self._allocator()
            envelope = RecordedRenderStateEnvelope(
                sequence=self._sequence,
                record_sequence=record_sequence,
                run_id=self._run_id,
                generation=generation,
                sim_tick=sim_tick,
                sim_time_s=sim_time_s,
                articulations=articulations,
                rigids=rigids,
                particle_fluids=particle_fluids,
                deformables=deformables,
                deformable_topologies=deformable_topologies,
                geometry_states=geometry_states,
                estimated_size_bytes=_estimated_size(articulations, rigids, particle_fluids)
                + 128 * len(geometry_states or ())
                + sum(192 + len(item.positions_f32le) for item in deformables),
            )
            detached = tuple(subscription for subscription in subscriptions if not subscription._publish(envelope))
            for subscription, index in capture.geometry_samples:
                subscription._geometry_generation = generation
                subscription._geometry_index = index
        if detached:
            self._remove_many(detached)
        return envelope

    def close(self) -> None:
        with self._publish_lock:
            with self._lock:
                if self._closed:
                    return
                self._closed = True
                self._epoch += 1
                subscriptions, self._subscriptions = self._subscriptions, ()
            for subscription in subscriptions:
                subscription._close_from_hub()

    def _remove(self, subscription: RenderStateSubscription) -> None:
        self._remove_many((subscription,))

    def _remove_many(self, subscriptions: tuple[RenderStateSubscription, ...]) -> None:
        identities = {id(subscription) for subscription in subscriptions}
        with self._lock:
            self._subscriptions = tuple(
                subscription for subscription in self._subscriptions if id(subscription) not in identities
            )


@final
class RenderStateCaptureService:
    """Subscription-only facade granted to the Record data consumer."""

    __slots__ = ("__last_sequence", "__subscribe", "__subscriber_count", "__capture_appearance")
    service_id = RENDER_STATE_CAPTURE_SERVICE_ID

    def __init__(
        self,
        subscribe: Callable[..., RenderStateSubscription],
        subscriber_count: Callable[[], int],
        last_sequence: Callable[[], int],
        capture_appearance: Callable[..., Any] | None = None,
    ) -> None:
        if not all(callable(port) for port in (subscribe, subscriber_count, last_sequence)):
            raise TypeError("render-state capture service requires callable ports")
        self.__subscribe = subscribe
        self.__subscriber_count = subscriber_count
        self.__last_sequence = last_sequence
        self.__capture_appearance = capture_appearance

    async def capture_appearance_async(self, timeout: float | None = 30.0) -> object:
        """Capture native appearance on the authority thread, or None if unsupported."""
        if self.__capture_appearance is None:
            return None
        return await self.__capture_appearance(timeout)

    @property
    def subscriber_count(self) -> int:
        return self.__subscriber_count()

    @property
    def last_sequence(self) -> int:
        return self.__last_sequence()

    def subscribe(
        self, *, capacity: int = 8, rate_hz: float = 30.0,
        geometry_ids: tuple[str, ...] | None = None, geometry_rate_hz: float | None = None,
    ) -> RenderStateSubscription:
        if geometry_ids is None and geometry_rate_hz is None:
            return self.__subscribe(capacity=capacity, rate_hz=rate_hz)
        return self.__subscribe(capacity=capacity, rate_hz=rate_hz,
                                geometry_ids=geometry_ids, geometry_rate_hz=geometry_rate_hz)


class _RenderApplyPort(Protocol):
    def __call__(self, frame: RecordedRenderStateEnvelope, timeout: float | None, *,
                 enable_global_illumination: bool | None = None,
                 enable_ambient_occlusion: bool | None = None) -> RenderStateApplyResult: ...


class _AsyncRenderApplyPort(Protocol):
    def __call__(self, frame: RecordedRenderStateEnvelope, timeout: float | None, *,
                 enable_global_illumination: bool | None = None,
                 enable_ambient_occlusion: bool | None = None) -> Awaitable[RenderStateApplyResult]: ...


@final
class RenderStateApplyService:
    """Authority-backed facade granted to the Replay control producer."""

    __slots__ = ("__apply", "__apply_async", "__supports_quality", "__supports_visibility")
    service_id = RENDER_STATE_APPLY_SERVICE_ID

    def __init__(
        self,
        apply: _RenderApplyPort,
        apply_async: _AsyncRenderApplyPort,
        *,
        supports_render_quality: Callable[[], bool] | None = None,
        supports_render_visibility: Callable[[], bool] | None = None,
    ) -> None:
        if not callable(apply) or not callable(apply_async):
            raise TypeError("render-state apply service requires callable sync and async ports")
        self.__apply = apply
        self.__apply_async = apply_async
        self.__supports_quality = supports_render_quality or (lambda: False)
        self.__supports_visibility = supports_render_visibility or (lambda: False)

    @property
    def supports_render_visibility(self) -> bool:
        return self.__supports_visibility() is True

    @property
    def supports_render_quality(self) -> bool:
        return self.__supports_quality() is True

    def load(
        self,
        frame: RecordedRenderStateEnvelope,
        timeout: float | None = None,
        *,
        enable_global_illumination: bool | None = None,
        enable_ambient_occlusion: bool | None = None,
    ) -> RenderStateApplyResult:
        if type(frame) is not RecordedRenderStateEnvelope:
            raise TypeError("render-state apply requires an exact RecordedRenderStateEnvelope")
        timeout = normalize_timeout(timeout, "render-state apply timeout")
        options = _render_quality_options(enable_global_illumination, enable_ambient_occlusion)
        return self.__apply(frame, timeout, **options)

    def apply(
        self,
        frame: RecordedRenderStateEnvelope,
        timeout: float | None = None,
        *,
        enable_global_illumination: bool | None = None,
        enable_ambient_occlusion: bool | None = None,
    ) -> RenderStateApplyResult:
        """Compatibility spelling for callers that treat each frame as a command."""

        return self.load(frame, timeout, enable_global_illumination=enable_global_illumination, enable_ambient_occlusion=enable_ambient_occlusion)

    async def load_async(
        self,
        frame: RecordedRenderStateEnvelope,
        timeout: float | None = None,
        *,
        enable_global_illumination: bool | None = None,
        enable_ambient_occlusion: bool | None = None,
        appearance: Mapping[str, object] | None = None,
        structural_compatibility: bool = False,
        visibility_overrides: tuple[Mapping[str, str], ...] = (),
    ) -> RenderStateApplyResult:
        if type(frame) is not RecordedRenderStateEnvelope:
            raise TypeError("render-state apply requires an exact RecordedRenderStateEnvelope")
        timeout = normalize_timeout(timeout, "render-state apply timeout")
        options = _render_quality_options(enable_global_illumination, enable_ambient_occlusion)
        if visibility_overrides:
            if structural_compatibility:
                raise ValueError("visibility overrides require strict replay compatibility")
            if not self.supports_render_visibility:
                raise RuntimeError("backend does not support render visibility")
            options["visibility_overrides"] = _render_visibility_options(visibility_overrides)
        elif type(visibility_overrides) is not tuple:
            raise TypeError("visibility overrides must be a tuple")
        if appearance is not None:
            options["appearance"] = appearance
        if structural_compatibility:
            options["structural_compatibility"] = True
        return await self.__apply_async(frame, timeout, **options)


def _render_quality_options(gi: bool | None, ao: bool | None) -> dict[str, bool]:
    if gi is None and ao is None:
        return {}
    if type(gi) is not bool or type(ao) is not bool:
        raise TypeError("GI and AO must both be supplied as booleans")
    return {"enable_global_illumination": gi, "enable_ambient_occlusion": ao}


def _estimated_size(
    articulations: tuple[ArticulationRenderState, ...],
    rigids: tuple[RigidRenderState, ...],
    particle_fluids: tuple[ParticleFluidRenderState, ...],
) -> int:
    return (
        512
        + sum(384 + 80 * len(item.joint_names) for item in articulations)
        + 384 * len(rigids)
        + sum(192 + len(item.positions_f32le) + len(item.colors_rgba_f32le or b"") for item in particle_fluids)
    )


def _run(value: object) -> str:
    if type(value) is not str or _RUN_ID.fullmatch(value) is None:
        raise ValueError("render-state run_id is invalid")
    return value


def _entity(value: object, prefixes: tuple[str, ...]) -> str:
    if (
        type(value) is not str
        or _ENTITY_ID.fullmatch(value) is None
        or not any(value.startswith(prefix) for prefix in prefixes)
    ):
        raise ValueError("render-state entity_id is invalid for its state kind")
    return value


def _float_tuple(value: object, label: str) -> tuple[float, ...]:
    if type(value) is not tuple:
        raise TypeError(f"{label} must be an exact tuple")
    result = tuple(_finite_float(item, label) for item in value)
    if not result:
        raise ValueError(f"{label} must not be empty")
    return result


def _geometry_ids(value: tuple[str, ...]) -> tuple[str, ...]:
    if type(value) is not tuple or len(value) > _MAX_ITEMS:
        raise ValueError("geometry_ids must be a bounded immutable tuple")
    if any(type(item) is not str or not _GEOMETRY_ID.fullmatch(item) for item in value):
        raise ValueError("geometry_ids must contain bounded identifiers")
    if value != tuple(sorted(set(value))):
        raise ValueError("geometry_ids must be unique and sorted")
    return value


def _vector(value: object, width: int, label: str):
    result = _float_tuple(value, label)
    if len(result) != width:
        raise ValueError(f"{label} must contain exactly {width} values")
    return result


def _unit_quaternion(value: object, label: str) -> tuple[float, float, float, float]:
    orientation = _vector(value, 4, label)
    norm = math.sqrt(sum(component * component for component in orientation))
    if not math.isclose(norm, 1.0, rel_tol=0.0, abs_tol=1.0e-5):
        raise ValueError(f"{label} must be a unit quaternion")
    return cast(tuple[float, float, float, float], tuple(component / norm for component in orientation))


def _finite_float(value: object, label: str) -> float:
    if type(value) not in {int, float}:
        raise TypeError(f"{label} values must be exact numbers")
    result = float(cast(int | float, value))
    if not math.isfinite(result):
        raise ValueError(f"{label} values must be finite")
    return result


def _nonnegative_float(value: object, label: str) -> float:
    result = _finite_float(value, label)
    if result < 0.0:
        raise ValueError(f"{label} must be non-negative")
    return result


def _positive_int(value: object, label: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{label} must be a positive exact integer")
    return value


def _nonnegative_int(value: object, label: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a non-negative exact integer")
    return value


def _capture_rate(value: object, *, label: str = "render-state rate_hz") -> float:
    result = _finite_float(value, label)
    if result <= 0.0 or result > _MAX_CAPTURE_RATE_HZ:
        raise ValueError(f"{label} must be in (0, {_MAX_CAPTURE_RATE_HZ}]")
    return result


def _positive_rate(value: object, *, label: str) -> float:
    result = _finite_float(value, label)
    if result <= 0.0:
        raise ValueError(f"{label} must be positive")
    return result


def _exact_tuple(value: object, item_type: type, label: str) -> None:
    if type(value) is not tuple or any(type(item) is not item_type for item in value):
        raise TypeError(f"{label} must be an exact immutable tuple")


__all__ = (
    "ARTICULATION_RENDER_STATE_SCHEMA_VERSION",
    "PARTICLE_FLUID_RENDER_STATE_SCHEMA_VERSION",
    "RECORDED_RENDER_STATE_SCHEMA_VERSION",
    "RENDER_STATE_APPLY_RESULT_SCHEMA_VERSION",
    "RENDER_STATE_APPLY_SERVICE_ID",
    "RENDER_STATE_APPLY_SERVICE_KEY",
    "RENDER_STATE_CAPTURE_SERVICE_ID",
    "RENDER_STATE_CAPTURE_SERVICE_KEY",
    "RENDER_STATE_WRITE_CAPABILITY",
    "RENDER_STATE_WRITE_PORT",
    "RIGID_RENDER_STATE_SCHEMA_VERSION",
    "ArticulationRenderState",
    "GeometryRenderState",
    "ParticleFluidRenderState",
    "DeformableRenderState",
    "DeformableRenderTopology",
    "RecordedRenderStateEnvelope",
    "RenderStateApplyResult",
    "RenderStateApplyService",
    "RenderStateApplyStatus",
    "RenderStateCaptureService",
    "RenderStateError",
    "RenderStateErrorCode",
    "RenderStateHub",
    "RenderStateSubscription",
    "RigidRenderState",
)


def _render_visibility_options(overrides):
    if type(overrides) is not tuple or len(overrides) > 32:
        raise ValueError("visibility overrides must be a bounded tuple")
    out = []
    paths = set()
    fields = {"entity_id", "relative_prim_path", "expected_visibility", "visibility"}
    for item in overrides:
        if not isinstance(item, Mapping) or set(item) != fields:
            raise ValueError("visibility override fields differ")
        if item["entity_id"] != "environment" or item["expected_visibility"] != "invisible" or item["visibility"] != "inherited":
            raise ValueError("only environment invisible to inherited visibility is supported")
        path = item["relative_prim_path"]
        if type(path) is not str or len(path) > 1024 or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:/[A-Za-z_][A-Za-z0-9_]*)*", path):
            raise ValueError("visibility requires a bounded relative prim path")
        if path in paths:
            raise ValueError("duplicate visibility path")
        paths.add(path)
        out.append(MappingProxyType(dict(item)))
    return tuple(out)
