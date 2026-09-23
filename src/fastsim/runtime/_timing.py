"""Small owner-thread timing accumulator shared by adapter and camera broker."""

from __future__ import annotations

from .performance import SimulationTimingCounter


class _TimingCounters:
    """No timer, worker, lock, or destructive-read side effects of its own."""

    def __init__(self, names: tuple[str, ...]) -> None:
        self._values = {name: (0, 0) for name in names}

    def record(self, name: str, elapsed_ns: int) -> None:
        count, total = self._values[name]
        self._values[name] = (count + 1, total + max(0, elapsed_ns))

    def clear(self) -> None:
        self._values = dict.fromkeys(self._values, (0, 0))

    def snapshot(self) -> tuple[SimulationTimingCounter, ...]:
        return tuple(SimulationTimingCounter(name, count, total) for name, (count, total) in self._values.items())
