"""Stable public re-exports for on-demand simulator queries."""

from fastsim.runtime.performance import SimulationPerformanceSnapshot, SimulationTimingCounter
from fastsim.runtime.simulation_query import (
    SIMULATION_QUERY_PAYLOAD_LIMIT_BYTES,
    SIMULATION_QUERY_SERVICE_ID,
    SIMULATION_QUERY_SERVICE_KEY,
    CameraRgbFrame,
    DeformableSnapshot,
    ParticleFluidSnapshot,
    SimulationQueryError,
    SimulationQueryErrorCode,
    SimulationQueryService,
)

__all__ = (
    "SIMULATION_QUERY_PAYLOAD_LIMIT_BYTES",
    "SIMULATION_QUERY_SERVICE_ID",
    "SIMULATION_QUERY_SERVICE_KEY",
    "CameraRgbFrame",
    "DeformableSnapshot",
    "ParticleFluidSnapshot",
    "SimulationPerformanceSnapshot",
    "SimulationQueryError",
    "SimulationQueryErrorCode",
    "SimulationQueryService",
    "SimulationTimingCounter",
)
