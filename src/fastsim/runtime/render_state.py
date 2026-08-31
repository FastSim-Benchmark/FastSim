"""Portable recorded render-state capture and application contracts."""

from __future__ import annotations

import asyncio
import math
import re
import threading
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from fractions import Fraction
from typing import cast, final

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
_ENTITY_ID = re.compile(r"^(?:robots|articulations|objects|fluids)\.[A-Za-z][A-Za-z0-9_-]{0,127}$")
_JOINT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_.:/-]{0,127}$")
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

    def positions_m(self) -> np.ndarray:
        """Return a read-only zero-copy ``[particle, xyz]`` view."""

        result = np.frombuffer(self.positions_f32le, dtype="<f4").reshape(self.particle_count, 3)
        result.flags.writeable = False
        return result


@dataclass(frozen=True, slots=True)
class RecordedRenderStateEnvelope:
    """One coherent post-commit visual frame independent of planning geometry."""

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
        ids = tuple(
            state.entity_id
            for states in (self.articulations, self.rigids, self.particle_fluids)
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
        if self.status is RenderStateApplyStatus.APPLIED:
            if self.error_code is not None or self.message is not None or self.applied_entity_count <= 0:
                raise ValueError("applied render-state result cannot contain an error")
        elif type(self.error_code) is not RenderStateErrorCode or type(self.message) is not str or not self.message:
            raise ValueError("rejected render-state result requires a typed error and message")


class RenderStateSubscription:
    """Bounded lossless capture subscription."""

    __slots__ = ("_capacity", "_closed", "_condition", "_items", "_on_close", "_rate_hz")

    def __init__(
        self,
        capacity: int,
        rate_hz: float,
        on_close: Callable[[RenderStateSubscription], None],
    ) -> None:
        if type(capacity) is not int or not 1 <= capacity <= _MAX_ITEMS:
            raise ValueError(f"render-state capacity must be an exact integer in [1, {_MAX_ITEMS}]")
        self._capacity = capacity
        self._rate_hz = _capture_rate(rate_hz)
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

    def _has_capacity(self) -> bool:
        with self._condition:
            return not self._closed and len(self._items) < self._capacity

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

    def _close_from_hub(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()


class RenderStateHub:
    """History-free ordered fanout for post-commit render frames."""

    __slots__ = (
        "_allocator",
        "_closed",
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

    def subscribe(self, *, capacity: int = 8, rate_hz: float = 30.0) -> RenderStateSubscription:
        subscription = RenderStateSubscription(capacity, rate_hz, self._remove)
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
    ) -> RecordedRenderStateEnvelope | None:
        if not self._subscriptions:
            return None
        with self._publish_lock:
            subscriptions = tuple(
                subscription
                for subscription in self._subscriptions
                if not subscription.closed
                and subscription._is_due(previous_sim_tick, sim_tick, self._physics_hz)
            )
            if not subscriptions:
                return None
            if any(not subscription._has_capacity() for subscription in subscriptions):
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
                estimated_size_bytes=_estimated_size(articulations, rigids, particle_fluids),
            )
            detached = tuple(subscription for subscription in subscriptions if not subscription._publish(envelope))
        if detached:
            self._remove_many(detached)
        return envelope

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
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

    __slots__ = ("__last_sequence", "__subscribe", "__subscriber_count")
    service_id = RENDER_STATE_CAPTURE_SERVICE_ID

    def __init__(
        self,
        subscribe: Callable[..., RenderStateSubscription],
        subscriber_count: Callable[[], int],
        last_sequence: Callable[[], int],
    ) -> None:
        if not all(callable(port) for port in (subscribe, subscriber_count, last_sequence)):
            raise TypeError("render-state capture service requires callable ports")
        self.__subscribe = subscribe
        self.__subscriber_count = subscriber_count
        self.__last_sequence = last_sequence

    @property
    def subscriber_count(self) -> int:
        return self.__subscriber_count()

    @property
    def last_sequence(self) -> int:
        return self.__last_sequence()

    def subscribe(self, *, capacity: int = 8, rate_hz: float = 30.0) -> RenderStateSubscription:
        return self.__subscribe(capacity=capacity, rate_hz=rate_hz)


@final
class RenderStateApplyService:
    """Authority-backed facade granted to the Replay control producer."""

    __slots__ = ("__apply", "__apply_async")
    service_id = RENDER_STATE_APPLY_SERVICE_ID

    def __init__(
        self,
        apply: Callable[[RecordedRenderStateEnvelope, float | None], RenderStateApplyResult],
        apply_async: Callable[
            [RecordedRenderStateEnvelope, float | None], Awaitable[RenderStateApplyResult]
        ],
    ) -> None:
        if not callable(apply) or not callable(apply_async):
            raise TypeError("render-state apply service requires callable sync and async ports")
        self.__apply = apply
        self.__apply_async = apply_async

    def load(
        self,
        frame: RecordedRenderStateEnvelope,
        timeout: float | None = None,
    ) -> RenderStateApplyResult:
        if type(frame) is not RecordedRenderStateEnvelope:
            raise TypeError("render-state apply requires an exact RecordedRenderStateEnvelope")
        timeout = normalize_timeout(timeout, "render-state apply timeout")
        return self.__apply(frame, timeout)

    def apply(
        self,
        frame: RecordedRenderStateEnvelope,
        timeout: float | None = None,
    ) -> RenderStateApplyResult:
        """Compatibility spelling for callers that treat each frame as a command."""

        return self.load(frame, timeout)

    async def load_async(
        self,
        frame: RecordedRenderStateEnvelope,
        timeout: float | None = None,
    ) -> RenderStateApplyResult:
        if type(frame) is not RecordedRenderStateEnvelope:
            raise TypeError("render-state apply requires an exact RecordedRenderStateEnvelope")
        timeout = normalize_timeout(timeout, "render-state apply timeout")
        return await self.__apply_async(frame, timeout)


def _estimated_size(
    articulations: tuple[ArticulationRenderState, ...],
    rigids: tuple[RigidRenderState, ...],
    particle_fluids: tuple[ParticleFluidRenderState, ...],
) -> int:
    return (
        512
        + sum(384 + 80 * len(item.joint_names) for item in articulations)
        + 384 * len(rigids)
        + sum(192 + len(item.positions_f32le) for item in particle_fluids)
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
    "ParticleFluidRenderState",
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
