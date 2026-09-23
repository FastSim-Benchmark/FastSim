"""Validate the optional public UniRoboSim timing port at its integration boundary."""

from __future__ import annotations

from typing import Any

from fastsim.runtime.performance import SimulationTimingCounter


def _set_provider_performance(world: Any, api: Any, enabled: bool) -> str | None:
    control = getattr(world, "set_performance_enabled", None)
    if not callable(control):
        return "provider World does not support explicit performance observation"
    try:
        result = control(enabled)
    except api.UnsupportedCapabilityError:
        return "provider native driver does not support explicit performance observation"
    if result is not None:
        raise ValueError("provider performance control returned an invalid acknowledgement")
    return None


def _provider_performance(
    world: Any,
    api: Any,
    *,
    expected_tick: object,
    world_id: str,
) -> tuple[tuple[SimulationTimingCounter, ...], str, str | None]:
    read = getattr(world, "performance_snapshot", None)
    if not callable(read):
        return (), "unsupported", "provider World does not expose world.performance@1"
    snapshot_type = getattr(api, "PerformanceSnapshot", None)
    counter_type = getattr(api, "PerformanceCounter", None)
    if snapshot_type is None or counter_type is None:
        return (), "unsupported", "installed UniRoboSim does not expose world.performance@1 values"
    try:
        value = read()
    except api.UnsupportedCapabilityError:
        return (), "unsupported", "provider native driver does not support world.performance@1"
    if type(value) is not snapshot_type:
        raise ValueError("provider performance snapshot type is invalid")
    if (
        type(value.world_id) is not str
        or value.world_id != world_id
        or type(value.generation) is not int
        or value.generation <= 0
        or value.generation != world.generation
        or type(value.tick) is not api.Tick
        or value.tick != expected_tick
        or world.tick != expected_tick
        or type(value.epoch) is not int
        or value.epoch < 0
        or type(value.captured_monotonic_ns) is not int
        or value.captured_monotonic_ns < 0
        or type(value.counters) is not tuple
        or len(value.counters) > 60
        or type(value.enabled) is not bool
    ):
        raise ValueError("provider performance snapshot identity or envelope is invalid")
    if not value.enabled:
        if value.counters or value.captured_monotonic_ns != 0:
            raise ValueError("inactive provider performance contains samples")
        return (), f"{value.generation}:{value.epoch}", "provider performance observation is inactive"
    counters = []
    for item in value.counters:
        if type(item) is not counter_type:
            raise ValueError("provider performance counter type is invalid")
        name = "native_frame" if item.name == "frame" else item.name
        # These are owned by Core; providers must not shadow their measurements.
        if name in {"camera_capture_query", "camera_fanout"}:
            raise ValueError("provider performance counter shadows a Core-owned name")
        counters.append(SimulationTimingCounter(name, item.count, item.total_ns))
    if len({counter.name for counter in counters}) != len(counters):
        raise ValueError("provider performance counter names are not unique")
    return tuple(counters), f"{value.generation}:{value.epoch}", None


__all__: tuple[str, ...] = ()
