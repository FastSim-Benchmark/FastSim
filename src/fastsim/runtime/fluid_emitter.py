"""Backend-neutral liquid emitter and reservoir service contracts."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import final

from fastsim.plan.fluid import (
    FluidAttachment,
    FluidEmitterRequest,
    FluidReservoirSpec,
    FluidTrigger,
    FluidTriggerMode,
    _identifier,
    _non_negative,
)

FLUID_EMITTER_SERVICE_KEY = "fluid.emitters"
FLUID_EMITTER_SERVICE_ID = "fastsim.fluid.emitters@1"


class FluidEmitterState(StrEnum):
    """Lifecycle state of one emitter."""

    ARMED = "armed"
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"
    STOPPED = "stopped"


@dataclass(frozen=True, slots=True)
class FluidReservoirStatus:
    reservoir_id: str
    fluid_id: str
    generation: int
    capacity_ml: float
    initial_volume_ml: float
    remaining_volume_ml: float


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
