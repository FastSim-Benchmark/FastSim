"""Backend-neutral liquid emitter and reservoir service contracts."""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import final

FLUID_EMITTER_SERVICE_KEY = "fluid.emitters"
FLUID_EMITTER_SERVICE_ID = "fastsim.fluid.emitters@1"

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$")
_FLUID_ID = re.compile(r"^fluids\.[A-Za-z][A-Za-z0-9_-]{0,127}$")
_IDENTITY_XYZW = (0.0, 0.0, 0.0, 1.0)


class FluidEmitterState(StrEnum):
    """Lifecycle state of one emitter."""

    ARMED = "armed"
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"
    STOPPED = "stopped"


class FluidTriggerMode(StrEnum):
    """Condition that opens an enabled emitter."""

    MANUAL = "manual"
    GRAVITY_POUR = "gravity_pour"


@dataclass(frozen=True, slots=True)
class FluidAttachment:
    """Outlet pose and direction relative to a scene entity, link or Frame.

    ``parent`` is a public scene entity ID, link ID or Frame ID. ``None`` means
    the world frame. ``link_name`` is the simple, explicit form for selecting
    an authored link below an articulation entity; it avoids opening the scene
    geometry service merely to follow an outlet. The vectors use SI units and
    the quaternion order is XYZW. A moving parent contributes its point
    velocity when ``inherit_velocity`` is true.
    """

    parent: str | None = None
    position_m: tuple[float, float, float] = (0.0, 0.0, 0.0)
    orientation_xyzw: tuple[float, float, float, float] = _IDENTITY_XYZW
    direction_local: tuple[float, float, float] = (0.0, 0.0, -1.0)
    inherit_velocity: bool = True
    link_name: str | None = None

    def __post_init__(self) -> None:
        if self.parent is not None:
            object.__setattr__(self, "parent", _identifier(self.parent, "attachment parent"))
        if self.link_name is not None:
            if self.parent is None:
                raise ValueError("attachment link_name requires a parent entity")
            object.__setattr__(self, "link_name", _identifier(self.link_name, "attachment link_name"))
        object.__setattr__(self, "position_m", _vector(self.position_m, 3, "attachment position_m"))
        orientation = _vector(self.orientation_xyzw, 4, "attachment orientation_xyzw")
        norm = math.sqrt(sum(value * value for value in orientation))
        if norm <= 1.0e-12 or abs(norm - 1.0) > 1.0e-5:
            raise ValueError("attachment orientation_xyzw must be a unit XYZW quaternion")
        object.__setattr__(self, "orientation_xyzw", tuple(value / norm for value in orientation))
        object.__setattr__(
            self,
            "direction_local",
            _unit_vector(self.direction_local, "attachment direction_local"),
        )
        if type(self.inherit_velocity) is not bool:
            raise TypeError("attachment inherit_velocity must be boolean")


@dataclass(frozen=True, slots=True)
class FluidTrigger:
    """Manual or gravity-oriented flow trigger with optional hysteresis."""

    mode: FluidTriggerMode = FluidTriggerMode.MANUAL
    start_angle_rad: float = math.radians(35.0)
    stop_angle_rad: float = math.radians(45.0)

    def __post_init__(self) -> None:
        if type(self.mode) is not FluidTriggerMode:
            raise TypeError("fluid trigger mode must be an exact FluidTriggerMode")
        start = _angle(self.start_angle_rad, "trigger start_angle_rad")
        stop = _angle(self.stop_angle_rad, "trigger stop_angle_rad")
        if stop < start:
            raise ValueError("trigger stop_angle_rad must be greater than or equal to start_angle_rad")
        object.__setattr__(self, "start_angle_rad", start)
        object.__setattr__(self, "stop_angle_rad", stop)

    @classmethod
    def gravity_pour(
        cls,
        *,
        start_angle_deg: float = 35.0,
        stop_angle_deg: float = 45.0,
    ) -> FluidTrigger:
        """Create a tilt trigger using user-friendly degree values."""

        return cls(
            mode=FluidTriggerMode.GRAVITY_POUR,
            start_angle_rad=math.radians(_finite(start_angle_deg, "start_angle_deg")),
            stop_angle_rad=math.radians(_finite(stop_angle_deg, "stop_angle_deg")),
        )


@dataclass(frozen=True, slots=True)
class FluidReservoirSpec:
    """A conserved logical liquid volume that may feed one or more emitters."""

    reservoir_id: str
    fluid_id: str
    capacity_ml: float
    initial_volume_ml: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "reservoir_id", _identifier(self.reservoir_id, "reservoir_id"))
        object.__setattr__(self, "fluid_id", _fluid_identifier(self.fluid_id))
        capacity = _positive(self.capacity_ml, "capacity_ml")
        initial = _non_negative(self.initial_volume_ml, "initial_volume_ml")
        if initial > capacity:
            raise ValueError("initial_volume_ml cannot exceed capacity_ml")
        object.__setattr__(self, "capacity_ml", capacity)
        object.__setattr__(self, "initial_volume_ml", initial)


@dataclass(frozen=True, slots=True)
class FluidReservoirStatus:
    reservoir_id: str
    fluid_id: str
    generation: int
    capacity_ml: float
    initial_volume_ml: float
    remaining_volume_ml: float


@dataclass(frozen=True, slots=True)
class FluidEmitterRequest:
    """One deterministic liquid emission schedule.

    The simplest form keeps the legacy world-frame ``position_m`` and
    ``direction`` fields. Set ``attachment`` to bind the outlet to a moving
    entity/link/Frame. Exactly one rate representation is used: particles per
    second for low-level callers, or millilitres per second for normal liquid
    applications.
    """

    fluid_id: str
    position_m: tuple[float, float, float] = (0.0, 0.0, 0.0)
    direction: tuple[float, float, float] = (0.0, 0.0, -1.0)
    attachment: FluidAttachment | None = None
    reservoir_id: str | None = None
    speed_m_s: float = 0.8
    rate_particles_s: float | None = None
    flow_rate_ml_s: float | None = None
    particle_count: int | None = None
    volume_ml: float | None = None
    duration_s: float | None = None
    spread_radius_m: float = 0.012
    trigger: FluidTrigger = field(default_factory=FluidTrigger)
    enabled: bool = True
    seed: int = 0
    emitter_id: str | None = None
    spray_half_angle_rad: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "fluid_id", _fluid_identifier(self.fluid_id))
        object.__setattr__(self, "position_m", _vector(self.position_m, 3, "position_m"))
        object.__setattr__(self, "direction", _unit_vector(self.direction, "direction"))
        if self.attachment is not None and type(self.attachment) is not FluidAttachment:
            raise TypeError("attachment must be an exact FluidAttachment or None")
        if self.reservoir_id is not None:
            object.__setattr__(self, "reservoir_id", _identifier(self.reservoir_id, "reservoir_id"))
        object.__setattr__(self, "speed_m_s", _non_negative(self.speed_m_s, "speed_m_s"))
        if (self.rate_particles_s is None) == (self.flow_rate_ml_s is None):
            raise ValueError("exactly one of rate_particles_s or flow_rate_ml_s must be specified")
        if self.rate_particles_s is not None:
            object.__setattr__(self, "rate_particles_s", _positive(self.rate_particles_s, "rate_particles_s"))
        if self.flow_rate_ml_s is not None:
            object.__setattr__(self, "flow_rate_ml_s", _positive(self.flow_rate_ml_s, "flow_rate_ml_s"))
        if self.particle_count is not None and (
            type(self.particle_count) is not int or not 1 <= self.particle_count <= 10_000_000
        ):
            raise ValueError("particle_count must be an integer between 1 and 10000000")
        if self.volume_ml is not None:
            object.__setattr__(self, "volume_ml", _positive(self.volume_ml, "volume_ml"))
        if self.duration_s is not None:
            object.__setattr__(self, "duration_s", _positive(self.duration_s, "duration_s"))
        if (
            self.particle_count is None
            and self.volume_ml is None
            and self.duration_s is None
            and self.reservoir_id is None
        ):
            raise ValueError("a particle, volume, duration, or reservoir limit must be specified")
        object.__setattr__(self, "spread_radius_m", _non_negative(self.spread_radius_m, "spread_radius_m"))
        spray_half_angle = _angle(self.spray_half_angle_rad, "spray_half_angle_rad")
        if spray_half_angle > math.pi / 2.0:
            raise ValueError("spray_half_angle_rad must be no greater than pi/2")
        object.__setattr__(self, "spray_half_angle_rad", spray_half_angle)
        if type(self.trigger) is not FluidTrigger:
            raise TypeError("trigger must be an exact FluidTrigger")
        if type(self.enabled) is not bool:
            raise TypeError("enabled must be boolean")
        if type(self.seed) is not int or isinstance(self.seed, bool):
            raise TypeError("seed must be an integer")
        emitter_id = f"emitter-{uuid.uuid4().hex}" if self.emitter_id is None else self.emitter_id
        object.__setattr__(self, "emitter_id", _identifier(emitter_id, "emitter_id"))


@dataclass(frozen=True, slots=True)
class FluidEmitterStatus:
    emitter_id: str
    fluid_id: str
    state: FluidEmitterState
    generation: int
    started_tick: int
    emitted_particles: int
    reserved_particles: int
    emitted_volume_ml: float
    flowing: bool
    reservoir_id: str | None = None
    reservoir_remaining_ml: float | None = None
    stop_reason: str | None = None


@final
class FluidEmitterService:
    """Synchronous facade safe for managed plugin tasks."""

    __slots__ = (
        "__create_reservoir",
        "__reservoir_status",
        "__set_enabled",
        "__set_reservoir_volume",
        "__start",
        "__status",
        "__stop",
    )
    service_id = FLUID_EMITTER_SERVICE_ID

    def __init__(
        self,
        start: Callable[[FluidEmitterRequest], FluidEmitterStatus],
        stop: Callable[[str], FluidEmitterStatus],
        status: Callable[[str], FluidEmitterStatus],
        *,
        set_enabled: Callable[[str, bool], FluidEmitterStatus],
        create_reservoir: Callable[[FluidReservoirSpec], FluidReservoirStatus],
        reservoir_status: Callable[[str], FluidReservoirStatus],
        set_reservoir_volume: Callable[[str, float], FluidReservoirStatus],
    ) -> None:
        ports = (
            start,
            stop,
            status,
            set_enabled,
            create_reservoir,
            reservoir_status,
            set_reservoir_volume,
        )
        if any(not callable(port) for port in ports):
            raise TypeError("fluid emitter service requires callable ports")
        self.__start = start
        self.__stop = stop
        self.__status = status
        self.__set_enabled = set_enabled
        self.__create_reservoir = create_reservoir
        self.__reservoir_status = reservoir_status
        self.__set_reservoir_volume = set_reservoir_volume

    def start(self, request: FluidEmitterRequest) -> FluidEmitterStatus:
        if type(request) is not FluidEmitterRequest:
            raise TypeError("request must be an exact FluidEmitterRequest")
        return self.__start(request)

    def stop(self, emitter_id: str) -> FluidEmitterStatus:
        return self.__stop(_identifier(emitter_id, "emitter_id"))

    def status(self, emitter_id: str) -> FluidEmitterStatus:
        return self.__status(_identifier(emitter_id, "emitter_id"))

    def set_enabled(self, emitter_id: str, enabled: bool) -> FluidEmitterStatus:
        if type(enabled) is not bool:
            raise TypeError("enabled must be boolean")
        return self.__set_enabled(_identifier(emitter_id, "emitter_id"), enabled)

    def create_reservoir(self, spec: FluidReservoirSpec) -> FluidReservoirStatus:
        if type(spec) is not FluidReservoirSpec:
            raise TypeError("spec must be an exact FluidReservoirSpec")
        return self.__create_reservoir(spec)

    def reservoir_status(self, reservoir_id: str) -> FluidReservoirStatus:
        return self.__reservoir_status(_identifier(reservoir_id, "reservoir_id"))

    def set_reservoir_volume(self, reservoir_id: str, volume_ml: float) -> FluidReservoirStatus:
        return self.__set_reservoir_volume(
            _identifier(reservoir_id, "reservoir_id"),
            _non_negative(volume_ml, "volume_ml"),
        )


def _fluid_identifier(value: object) -> str:
    if type(value) is not str or _FLUID_ID.fullmatch(value) is None:
        raise ValueError("fluid_id must be a canonical fluids.<name> entity ID")
    return value


def _identifier(value: object, name: str) -> str:
    if type(value) is not str or _ID.fullmatch(value) is None:
        raise ValueError(f"{name} is invalid")
    return value


def _vector(value: Sequence[float], width: int, name: str) -> tuple[float, ...]:
    try:
        result = tuple(float(item) for item in value)
    except (TypeError, ValueError):
        raise TypeError(f"{name} must contain {width} finite numbers") from None
    if len(result) != width or any(not math.isfinite(item) for item in result):
        raise ValueError(f"{name} must contain {width} finite numbers")
    return result


def _unit_vector(value: Sequence[float], name: str) -> tuple[float, float, float]:
    result = _vector(value, 3, name)
    length = math.hypot(*result)
    if length <= 1.0e-12:
        raise ValueError(f"{name} must be non-zero")
    if math.isinf(length):
        # Finite components can still have an unrepresentable total norm.
        # Scale first so normalization never turns a valid direction into zero.
        scale = max(abs(item) for item in result)
        result = tuple(item / scale for item in result)
        length = math.hypot(*result)
    return tuple(item / length for item in result)  # type: ignore[return-value]


def _finite(value: object, name: str) -> float:
    if type(value) not in {int, float} or not math.isfinite(float(value)):
        raise ValueError(f"{name} must be finite")
    return float(value)


def _positive(value: object, name: str) -> float:
    result = _finite(value, name)
    if result <= 0.0:
        raise ValueError(f"{name} must be positive")
    return result


def _non_negative(value: object, name: str) -> float:
    result = _finite(value, name)
    if result < 0.0:
        raise ValueError(f"{name} must be non-negative")
    return result


def _angle(value: object, name: str) -> float:
    result = _finite(value, name)
    if not 0.0 <= result <= math.pi:
        raise ValueError(f"{name} must be between 0 and pi")
    return result


__all__ = (
    "FLUID_EMITTER_SERVICE_ID",
    "FLUID_EMITTER_SERVICE_KEY",
    "FluidAttachment",
    "FluidEmitterRequest",
    "FluidEmitterService",
    "FluidEmitterState",
    "FluidEmitterStatus",
    "FluidReservoirSpec",
    "FluidReservoirStatus",
    "FluidTrigger",
    "FluidTriggerMode",
)
