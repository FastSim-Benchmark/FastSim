"""Portable committed identity and optional ordered-record capture primitives."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum

from ._validation import canonical_float, canonical_int, canonical_string
from .errors import RuntimeInvariantError

COMMITTED_TICK_SCHEMA = "fastsim-committed-tick/1"


class RecordingSource(StrEnum):
    """Identity-neutral publishers that may join one ordered capture."""

    LIFECYCLE = "lifecycle"
    CONTROL_AUDIT = "control.audit"
    PLUGIN_EVENT = "plugin.event"
    OBSERVATION = "observation"
    MEDIA = "media"
    FLUID_AUDIT = "fluid.audit"
    RENDER_STATE = "render.state.capture"


_ALL_RECORDING_SOURCES = frozenset(RecordingSource)


class RecordingSequencer:
    """One process-local O(1) allocator shared by all selected capture lanes."""

    __slots__ = ("_last", "_lock")

    def __init__(self) -> None:
        self._last = 0
        self._lock = threading.Lock()

    @property
    def last_sequence(self) -> int:
        with self._lock:
            return self._last

    def allocate(self) -> int:
        with self._lock:
            self._last += 1
            return self._last

    def __reduce__(self):
        raise TypeError("RecordingSequencer is a process-local capability and cannot be pickled")

    def __reduce_ex__(self, protocol: int):
        del protocol
        raise TypeError("RecordingSequencer is a process-local capability and cannot be pickled")


class RecordingCaptureContext:
    """Composition-owned identity for one globally ordered recording capture."""

    __slots__ = ("_run_id", "_selected_sources", "_sequencer")

    def __init__(
        self,
        run_id: str,
        selected_sources: Iterable[RecordingSource | str] = _ALL_RECORDING_SOURCES,
    ) -> None:
        self._run_id = canonical_string(run_id, "recording capture run_id")
        try:
            selected = frozenset(
                source if isinstance(source, RecordingSource) else RecordingSource(source)
                for source in selected_sources
            )
        except (TypeError, ValueError) as error:
            raise ValueError("recording selected_sources contains an unknown source") from error
        if not selected:
            raise ValueError("recording selected_sources must not be empty")
        self._selected_sources = selected
        self._sequencer = RecordingSequencer()

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def last_sequence(self) -> int:
        return self._sequencer.last_sequence

    @property
    def selected_sources(self) -> frozenset[RecordingSource]:
        return self._selected_sources

    def is_selected(self, source: RecordingSource | str) -> bool:
        try:
            canonical = source if isinstance(source, RecordingSource) else RecordingSource(source)
        except (TypeError, ValueError) as error:
            raise ValueError("recording source is unknown") from error
        return canonical in self._selected_sources

    def allocator_for(self, source: RecordingSource | str) -> Callable[[], int] | None:
        return self.next_sequence if self.is_selected(source) else None

    def next_sequence(self) -> int:
        return self._sequencer.allocate()

    def __reduce__(self):
        raise TypeError("RecordingCaptureContext is a process-local capability and cannot be pickled")

    def __reduce_ex__(self, protocol: int):
        del protocol
        raise TypeError("RecordingCaptureContext is a process-local capability and cannot be pickled")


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

    __slots__ = ("_latest", "_latest_snapshots", "_lock", "_run_id")

    def __init__(self, run_id: str) -> None:
        self._run_id = canonical_string(run_id, "committed tick source run_id")
        self._latest: CommittedTickEnvelope | None = None
        self._latest_snapshots: tuple[object, object] | None = None
        self._lock = threading.Lock()

    @property
    def latest(self) -> CommittedTickEnvelope | None:
        with self._lock:
            return self._latest

    @property
    def latest_snapshots(self) -> tuple[object, object] | None:
        """Return the immutable snapshots published with ``latest`` under one lock."""

        with self._lock:
            return self._latest_snapshots

    @property
    def latest_state(self) -> tuple[CommittedTickEnvelope, tuple[object, object]] | None:
        """Return the committed stamp and its snapshot pair from one lock boundary."""

        with self._lock:
            if self._latest is None or self._latest_snapshots is None:
                return None
            return self._latest, self._latest_snapshots

    def publish(
        self,
        envelope: CommittedTickEnvelope,
        snapshots: tuple[object, object],
        *,
        allow_tick_gap: bool = False,
    ) -> None:
        if type(envelope) is not CommittedTickEnvelope:
            raise TypeError("committed tick source accepts exact CommittedTickEnvelope values")
        if type(allow_tick_gap) is not bool:
            raise TypeError("allow_tick_gap must be boolean")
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
                valid_tick = (
                    envelope.sim_tick > previous.sim_tick
                    if allow_tick_gap
                    else envelope.sim_tick == previous.sim_tick + 1
                )
                if not valid_tick or envelope.sim_time_s <= previous.sim_time_s:
                    raise RuntimeInvariantError("committed ticks must advance exactly once within a generation")
            elif envelope.generation == previous.generation + 1:
                if envelope.sim_tick != 0 or envelope.sim_time_s != 0.0:
                    raise RuntimeInvariantError("a new committed generation must begin at tick/time zero")
            else:
                raise RuntimeInvariantError("committed generations must advance exactly once")
            self._latest = envelope
            self._latest_snapshots = snapshots


__all__ = (
    "COMMITTED_TICK_SCHEMA",
    "CommittedTickEnvelope",
    "RecordingCaptureContext",
    "RecordingSequencer",
    "RecordingSource",
)
