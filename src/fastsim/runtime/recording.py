"""Portable identity for one fully committed simulation tick."""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass, field

from ._validation import canonical_float, canonical_int, canonical_string
from .errors import RuntimeInvariantError

COMMITTED_TICK_SCHEMA = "fastsim-committed-tick/1"


@dataclass(frozen=True, slots=True)
class CommittedTickEnvelope:
    """One coherent WorldState + Observation commit boundary.

    The runtime publishes this value only after both snapshots for the tick are
    available.  Consumers can therefore use it as the shared causal stamp for
    lifecycle, control-audit and plugin-event records without re-reading the two
    hubs and racing a later physics step.
    """

    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    observation_sequence: int
    captured_monotonic_ns: int
    schema: str = field(default=COMMITTED_TICK_SCHEMA, init=False)

    def __post_init__(self) -> None:
        try:
            run_id = canonical_string(self.run_id, "committed tick run_id")
            generation = canonical_int(self.generation, "committed tick generation")
            sim_tick = canonical_int(self.sim_tick, "committed tick sim_tick")
            sim_time_s = canonical_float(self.sim_time_s, "committed tick sim_time_s")
            observation_sequence = canonical_int(
                self.observation_sequence,
                "committed tick observation_sequence",
            )
            captured_monotonic_ns = canonical_int(
                self.captured_monotonic_ns,
                "committed tick captured_monotonic_ns",
            )
        except (TypeError, ValueError) as error:
            raise RuntimeInvariantError("committed tick contains invalid portable values") from error
        if (
            generation <= 0
            or sim_tick < 0
            or not math.isfinite(sim_time_s)
            or sim_time_s < 0.0
            or observation_sequence <= 0
            or captured_monotonic_ns <= 0
        ):
            raise RuntimeInvariantError("committed tick contains invalid portable values")
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "generation", generation)
        object.__setattr__(self, "sim_tick", sim_tick)
        object.__setattr__(self, "sim_time_s", sim_time_s)
        object.__setattr__(self, "observation_sequence", observation_sequence)
        object.__setattr__(self, "captured_monotonic_ns", captured_monotonic_ns)


class _CommittedTickSource:
    """Thread-safe monotonic source owned exclusively by ``RuntimeKernel``."""

    __slots__ = ("_latest", "_lock", "_run_id")

    def __init__(self, run_id: str) -> None:
        self._run_id = canonical_string(run_id, "committed tick source run_id")
        self._latest: CommittedTickEnvelope | None = None
        self._lock = threading.Lock()

    @property
    def latest(self) -> CommittedTickEnvelope | None:
        with self._lock:
            return self._latest

    def publish(self, envelope: CommittedTickEnvelope) -> None:
        if type(envelope) is not CommittedTickEnvelope:
            raise TypeError("committed tick source accepts exact CommittedTickEnvelope values")
        with self._lock:
            previous = self._latest
            if envelope.run_id != self._run_id:
                raise RuntimeInvariantError("committed tick run_id differs from its runtime")
            if previous is None:
                if envelope.generation != 1 or envelope.sim_tick != 0:
                    raise RuntimeInvariantError("first committed tick must be generation 1 tick 0")
            elif envelope.observation_sequence <= previous.observation_sequence:
                raise RuntimeInvariantError("committed observation sequence must increase")
            elif envelope.captured_monotonic_ns < previous.captured_monotonic_ns:
                raise RuntimeInvariantError("committed capture timestamp must not decrease")
            elif envelope.generation == previous.generation:
                if envelope.sim_tick != previous.sim_tick + 1 or envelope.sim_time_s <= previous.sim_time_s:
                    raise RuntimeInvariantError("committed ticks must advance exactly once within a generation")
            elif envelope.generation == previous.generation + 1:
                if envelope.sim_tick != 0 or envelope.sim_time_s != 0.0:
                    raise RuntimeInvariantError("a new committed generation must begin at tick/time zero")
            else:
                raise RuntimeInvariantError("committed generations must advance exactly once")
            self._latest = envelope


__all__ = ("COMMITTED_TICK_SCHEMA", "CommittedTickEnvelope")
