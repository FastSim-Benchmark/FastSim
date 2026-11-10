"""Portable, on-demand simulator query values and public service facade."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import final

import numpy as np

from ._validation import normalize_timeout
from .articulation_diagnostics import SimulationArticulationDiagnosticsRequest
from .contact_diagnostics import SimulationContactDiagnosticsRequest
from .performance import SimulationPerformanceSnapshot

SIMULATION_QUERY_SERVICE_KEY = "simulation.query"
SIMULATION_QUERY_SERVICE_ID = "fastsim.simulation-query@1"
SIMULATION_QUERY_PAYLOAD_LIMIT_BYTES = 64 * 1024 * 1024
_ENTITY_ID = re.compile(r"^(?:deformables|fluids|sensors)\.[A-Za-z][A-Za-z0-9_-]{0,127}$")
_TEXT_LIMIT = 1024


class SimulationQueryErrorCode(StrEnum):
    """Stable error categories independent of a simulator SDK."""

    CLOSED = "closed"
    INTEGRITY = "integrity"
    INVALID_REQUEST = "invalid_request"
    NOT_FOUND = "not_found"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    STALE_GENERATION = "stale_generation"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    UNSUPPORTED = "unsupported"


class SimulationQueryError(RuntimeError):
    """One detached public failure from an on-demand simulator read."""

    def __init__(
        self,
        code: SimulationQueryErrorCode,
        message: str,
        *,
        run_id: str | None = None,
        generation: int | None = None,
        entity_id: str | None = None,
    ) -> None:
        if type(code) is not SimulationQueryErrorCode:
            raise TypeError("simulation query error code is invalid")
        if type(message) is not str or not message or "\x00" in message:
            raise TypeError("simulation query error message must be an exact non-empty string")
        self.code = code
        self.message = message[:_TEXT_LIMIT]
        self.run_id = run_id
        self.generation = generation
        self.entity_id = entity_id
        super().__init__(f"simulation.query: {code.value}: {self.message}")
        self.__cause__ = None
        self.__context__ = None


@dataclass(frozen=True, slots=True)
class CameraRgbFrame:
    """One packed RGB24 scene-camera frame captured at a committed tick."""

    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    entity_id: str
    width_px: int
    height_px: int
    data: bytes
    dtype: str = "uint8"
    encoding: str = "rgb24"

    def __post_init__(self) -> None:
        _validate_envelope(self.run_id, self.generation, self.sim_tick, self.sim_time_s, self.entity_id)
        if type(self.width_px) is not int or self.width_px <= 0:
            raise ValueError("camera frame width_px must be a positive exact integer")
        if type(self.height_px) is not int or self.height_px <= 0:
            raise ValueError("camera frame height_px must be a positive exact integer")
        if self.dtype != "uint8" or self.encoding != "rgb24":
            raise ValueError("camera frame must use uint8 rgb24 encoding")
        if type(self.data) is not bytes:
            raise TypeError("camera frame data must be immutable bytes")
        expected = self.width_px * self.height_px * 3
        if expected > SIMULATION_QUERY_PAYLOAD_LIMIT_BYTES:
            raise ValueError("camera frame exceeds the simulation query payload limit")
        if len(self.data) != expected:
            raise ValueError("camera frame byte length differs from its RGB24 shape")


@dataclass(frozen=True, slots=True, eq=False)
class ParticleFluidSnapshot:
    """One detached world-frame fluid state backed by immutable byte buffers."""

    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    entity_id: str
    particle_count: int
    positions_m: np.ndarray
    velocities_m_s: np.ndarray

    def __post_init__(self) -> None:
        _validate_envelope(self.run_id, self.generation, self.sim_tick, self.sim_time_s, self.entity_id)
        if type(self.particle_count) is not int or self.particle_count <= 0:
            raise ValueError("particle_count must be a positive exact integer")
        expected_shape = (self.particle_count, 3)
        sealed: list[np.ndarray] = []
        for name, value in (("positions_m", self.positions_m), ("velocities_m_s", self.velocities_m_s)):
            if type(value) is not np.ndarray or value.shape != expected_shape or value.dtype != np.dtype("float64"):
                raise TypeError(f"{name} must be an exact float64 [particle, xyz] ndarray")
            if value.nbytes > SIMULATION_QUERY_PAYLOAD_LIMIT_BYTES:
                raise ValueError(f"{name} exceeds the simulation query payload limit")
            if not bool(np.isfinite(value).all()):
                raise ValueError(f"{name} must contain only finite values")
            payload = np.ascontiguousarray(value, dtype=np.float64).tobytes(order="C")
            detached = np.frombuffer(payload, dtype=np.float64).reshape(expected_shape)
            detached.flags.writeable = False
            sealed.append(detached)
        if sealed[0].nbytes + sealed[1].nbytes > SIMULATION_QUERY_PAYLOAD_LIMIT_BYTES:
            raise ValueError("particle-fluid snapshot exceeds the simulation query payload limit")
        object.__setattr__(self, "positions_m", sealed[0])
        object.__setattr__(self, "velocities_m_s", sealed[1])


@dataclass(frozen=True, slots=True, eq=False)
class DeformableSnapshot:
    """One detached world-frame deformable-node state."""

    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    entity_id: str
    node_count: int
    positions_m: np.ndarray
    velocities_m_s: np.ndarray

    def __post_init__(self) -> None:
        _validate_envelope(self.run_id, self.generation, self.sim_tick, self.sim_time_s, self.entity_id)
        if type(self.node_count) is not int or self.node_count <= 0:
            raise ValueError("node_count must be a positive exact integer")
        expected_shape = (self.node_count, 3)
        sealed: list[np.ndarray] = []
        for name, value in (("positions_m", self.positions_m), ("velocities_m_s", self.velocities_m_s)):
            if type(value) is not np.ndarray or value.shape != expected_shape or value.dtype != np.dtype("float64"):
                raise TypeError(f"{name} must be an exact float64 [node, xyz] ndarray")
            if value.nbytes > SIMULATION_QUERY_PAYLOAD_LIMIT_BYTES:
                raise ValueError(f"{name} exceeds the simulation query payload limit")
            if not bool(np.isfinite(value).all()):
                raise ValueError(f"{name} must contain only finite values")
            payload = np.ascontiguousarray(value, dtype=np.float64).tobytes(order="C")
            detached = np.frombuffer(payload, dtype=np.float64).reshape(expected_shape)
            detached.flags.writeable = False
            sealed.append(detached)
        if sealed[0].nbytes + sealed[1].nbytes > SIMULATION_QUERY_PAYLOAD_LIMIT_BYTES:
            raise ValueError("deformable snapshot exceeds the simulation query payload limit")
        object.__setattr__(self, "positions_m", sealed[0])
        object.__setattr__(self, "velocities_m_s", sealed[1])


@final
class SimulationQueryService:
    """Synchronous on-demand reads that never advance simulation physics."""

    __slots__ = (
        "__articulation_diagnostics",
        "__camera_rgb",
        "__contact_diagnostics",
        "__deformable",
        "__particle_fluid",
        "__performance",
        "__performance_control",
    )

    service_id = SIMULATION_QUERY_SERVICE_ID

    def __init__(
        self,
        *,
        camera_rgb: Callable[[str, float | None], CameraRgbFrame],
        particle_fluid: Callable[[str, float | None], ParticleFluidSnapshot],
        deformable: Callable[[str, float | None], DeformableSnapshot] | None = None,
        performance: Callable[[float | None], SimulationPerformanceSnapshot] | None = None,
        performance_control: Callable[[bool, float | None], None] | None = None,
        contact_diagnostics: Callable[[str, object, float | None], object] | None = None,
        articulation_diagnostics: Callable[
            [SimulationArticulationDiagnosticsRequest, float | None], object
        ] | None = None,
    ) -> None:
        if not callable(camera_rgb) or not callable(particle_fluid):
            raise TypeError("simulation query service requires callable read ports")
        if deformable is not None and not callable(deformable):
            raise TypeError("simulation deformable query port must be callable or null")
        if performance is not None and not callable(performance):
            raise TypeError("simulation performance query port must be callable or null")
        if performance_control is not None and not callable(performance_control):
            raise TypeError("simulation performance control port must be callable or null")
        self.__camera_rgb = camera_rgb
        self.__particle_fluid = particle_fluid
        self.__deformable = deformable
        self.__performance = performance
        self.__performance_control = performance_control
        if contact_diagnostics is not None and not callable(contact_diagnostics):
            raise TypeError("contact diagnostics port must be callable or null")
        self.__contact_diagnostics = contact_diagnostics
        if articulation_diagnostics is not None and not callable(articulation_diagnostics):
            raise TypeError("drive diagnostics port must be callable or null")
        self.__articulation_diagnostics = articulation_diagnostics

    def articulation_diagnostics(
        self, request: SimulationArticulationDiagnosticsRequest, timeout: float | None = None,
    ) -> Mapping[str, object]:
        if type(request) is not SimulationArticulationDiagnosticsRequest:
            raise TypeError("expected SimulationArticulationDiagnosticsRequest")
        timeout = normalize_timeout(timeout, "articulation diagnostics timeout")
        if self.__articulation_diagnostics is None:
            raise SimulationQueryError(SimulationQueryErrorCode.UNSUPPORTED, "drive diagnostics is unavailable")
        value = self.__articulation_diagnostics(request, timeout)
        if not isinstance(value, Mapping) or value.get("schema") != "articulation-diagnostics/1":
            raise SimulationQueryError(SimulationQueryErrorCode.INTEGRITY, "invalid drive diagnostics snapshot")
        return value

    def _contact_call(self, operation: str, payload: object, timeout: float | None) -> object:
        timeout = normalize_timeout(timeout, "contact diagnostics timeout")
        if self.__contact_diagnostics is None:
            raise SimulationQueryError(SimulationQueryErrorCode.UNSUPPORTED, "contact diagnostics is unavailable")
        return self.__contact_diagnostics(operation, payload, timeout)

    def start_contact_diagnostics(
        self, request: SimulationContactDiagnosticsRequest, timeout: float | None = None,
    ) -> int:
        if type(request) is not SimulationContactDiagnosticsRequest:
            raise TypeError("expected SimulationContactDiagnosticsRequest")
        value = self._contact_call("start", request, timeout)
        if type(value) is not int or value < 1:
            raise SimulationQueryError(SimulationQueryErrorCode.INTEGRITY, "invalid contact diagnostics epoch")
        return value

    def contact_diagnostics(
        self, epoch: int, after_sequence: int = 0, timeout: float | None = None,
    ) -> Mapping[str, object]:
        if type(epoch) is not int or epoch < 1 or type(after_sequence) is not int or after_sequence < 0:
            raise ValueError("invalid contact diagnostics epoch or cursor")
        value = self._contact_call("read", (epoch, after_sequence), timeout)
        if not isinstance(value, Mapping) or value.get("schema") != "contact-diagnostics/1":
            raise SimulationQueryError(SimulationQueryErrorCode.INTEGRITY, "invalid contact diagnostics batch")
        return value

    def stop_contact_diagnostics(self, timeout: float | None = None) -> None:
        if self._contact_call("stop", None, timeout) is not None:
            raise SimulationQueryError(
                SimulationQueryErrorCode.INTEGRITY, "invalid contact diagnostics acknowledgement",
            )

    def _set_performance_enabled(self, enabled: bool, timeout: float | None = None) -> None:
        """Private composition port; public applications own bounded observation leases."""

        if type(enabled) is not bool:
            raise TypeError("simulation performance enabled must be an exact boolean")
        timeout = normalize_timeout(timeout, "simulation performance control timeout")
        control = self.__performance_control
        if control is None:
            raise SimulationQueryError(
                SimulationQueryErrorCode.UNSUPPORTED,
                "simulation performance observation is unavailable",
            ) from None
        control(enabled, timeout)

    def performance(self, timeout: float | None = None) -> SimulationPerformanceSnapshot:
        """Read cumulative performance counters without stepping or capturing sensors."""

        timeout = normalize_timeout(timeout, "simulation performance query timeout")
        read = self.__performance
        if read is None:
            raise SimulationQueryError(
                SimulationQueryErrorCode.UNSUPPORTED,
                "simulation performance queries are unavailable",
            ) from None
        result = read(timeout)
        if type(result) is not SimulationPerformanceSnapshot:
            raise SimulationQueryError(
                SimulationQueryErrorCode.INTEGRITY,
                "simulation performance query returned an invalid snapshot",
            ) from None
        return result

    def camera_rgb(self, entity_id: str, timeout: float | None = None) -> CameraRgbFrame:
        entity_id = _query_entity_id(entity_id, "sensors")
        timeout = normalize_timeout(timeout, "simulation camera query timeout")
        return self.__camera_rgb(entity_id, timeout)

    def particle_fluid(self, entity_id: str, timeout: float | None = None) -> ParticleFluidSnapshot:
        entity_id = _query_entity_id(entity_id, "fluids")
        timeout = normalize_timeout(timeout, "simulation particle-fluid query timeout")
        return self.__particle_fluid(entity_id, timeout)

    def deformable(self, entity_id: str, timeout: float | None = None) -> DeformableSnapshot:
        entity_id = _query_entity_id(entity_id, "deformables")
        timeout = normalize_timeout(timeout, "simulation deformable query timeout")
        read = self.__deformable
        if read is None:
            raise SimulationQueryError(
                SimulationQueryErrorCode.UNSUPPORTED,
                "deformable state queries are unavailable",
                entity_id=entity_id,
            ) from None
        return read(entity_id, timeout)


def _query_entity_id(value: object, group: str) -> str:
    if type(value) is not str or _ENTITY_ID.fullmatch(value) is None or not value.startswith(f"{group}."):
        raise SimulationQueryError(
            SimulationQueryErrorCode.INVALID_REQUEST,
            f"entity_id must be a canonical {group}.* identifier",
        ) from None
    return value


def _validate_envelope(run_id: object, generation: object, tick: object, time_s: object, entity_id: object) -> None:
    if type(run_id) is not str or not run_id or len(run_id) > 256 or "\x00" in run_id:
        raise ValueError("simulation query run_id must be an exact bounded string")
    if type(generation) is not int or generation <= 0:
        raise ValueError("simulation query generation must be a positive exact integer")
    if type(tick) is not int or tick < 0:
        raise ValueError("simulation query sim_tick must be a non-negative exact integer")
    if type(time_s) not in {int, float} or not math.isfinite(float(time_s)) or float(time_s) < 0.0:
        raise ValueError("simulation query sim_time_s must be finite and non-negative")
    if type(entity_id) is not str or _ENTITY_ID.fullmatch(entity_id) is None:
        raise ValueError("simulation query entity_id is invalid")


__all__ = (
    "SIMULATION_QUERY_PAYLOAD_LIMIT_BYTES",
    "SIMULATION_QUERY_SERVICE_ID",
    "SIMULATION_QUERY_SERVICE_KEY",
    "CameraRgbFrame",
    "DeformableSnapshot",
    "ParticleFluidSnapshot",
    "SimulationQueryError",
    "SimulationQueryErrorCode",
    "SimulationQueryService",
)
