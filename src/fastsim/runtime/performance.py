"""SDK-free cumulative API-wall timing values; reading never resets counters."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

_COUNTER_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


@dataclass(frozen=True, slots=True)
class SimulationTimingCounter:
    """Successful calls and their elapsed wall nanoseconds, not GPU/CPU time."""

    name: str
    count: int
    total_ns: int

    def __post_init__(self) -> None:
        if type(self.name) is not str or _COUNTER_NAME.fullmatch(self.name) is None:
            raise ValueError("simulation timing name must be a bounded canonical identifier")
        for name, value in (("count", self.count), ("total_ns", self.total_ns)):
            if type(value) is not int or value < 0:
                raise ValueError(f"simulation timing {name} must be a non-negative exact integer")
        if self.count == 0 and self.total_ns != 0:
            raise ValueError("simulation timing without samples must have zero total_ns")


@dataclass(frozen=True, slots=True)
class SimulationPerformanceSnapshot:
    """Detached cumulative timings fenced by run, generation and opaque epoch.

    Parent/child timings overlap and must not be added into a fictitious total.
    A zero count means no sample; unsupported provider timings retain the actual
    adapter frame counter with an explicit unavailable reason.
    """

    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    epoch: str
    captured_monotonic_ns: int
    counters: tuple[SimulationTimingCounter, ...]
    provider_supported: bool
    unavailable_reason: str | None
    enabled: bool = False

    def __post_init__(self) -> None:
        for name, text in (("run_id", self.run_id), ("epoch", self.epoch)):
            if type(text) is not str or not text or len(text) > 256 or "\x00" in text:
                raise ValueError(f"simulation performance {name} must be a bounded non-empty string")
        for name, value, minimum in (
            ("generation", self.generation, 1),
            ("sim_tick", self.sim_tick, 0),
            ("captured_monotonic_ns", self.captured_monotonic_ns, 0),
        ):
            if type(value) is not int or value < minimum:
                raise ValueError(f"simulation performance {name} must be an exact integer >= {minimum}")
        if (
            type(self.sim_time_s) not in {float, int}
            or not math.isfinite(float(self.sim_time_s))
            or self.sim_time_s < 0
        ):
            raise ValueError("simulation performance sim_time_s must be finite and non-negative")
        if type(self.counters) is not tuple or len(self.counters) > 64:
            raise TypeError("simulation performance counters must be an exact bounded tuple")
        if any(type(counter) is not SimulationTimingCounter for counter in self.counters):
            raise TypeError("simulation performance counters must contain exact SimulationTimingCounter values")
        if len({counter.name for counter in self.counters}) != len(self.counters):
            raise ValueError("simulation performance counter names must be unique")
        if type(self.provider_supported) is not bool:
            raise TypeError("simulation performance provider_supported must be an exact boolean")
        if type(self.enabled) is not bool:
            raise TypeError("simulation performance enabled must be an exact boolean")
        if not self.enabled and (self.counters or self.captured_monotonic_ns != 0):
            raise ValueError("inactive simulation performance must contain no counters or captured clock")
        reason = self.unavailable_reason
        if self.provider_supported:
            if reason is not None:
                raise ValueError("supported provider timings must not have an unavailable reason")
        elif type(reason) is not str or not reason or len(reason) > 1024 or "\x00" in reason:
            raise ValueError("unsupported provider timings require a bounded unavailable reason")


__all__ = ("SimulationPerformanceSnapshot", "SimulationTimingCounter")
