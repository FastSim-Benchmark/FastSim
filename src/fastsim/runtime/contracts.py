"""Backend-neutral contracts and immutable runtime value types."""

from __future__ import annotations

import hashlib
import math
import random
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from ._validation import canonical_float, canonical_int, canonical_string
from .errors import CancellationRequestedError, RuntimeInvariantError, ThreadAffinityError
from .recording import CommittedTickEnvelope


class RuntimeState(StrEnum):
    NEW = "new"
    PREPARING = "preparing"
    READY = "ready"
    STARTING = "starting"
    RUNNING = "running"
    PAUSING = "pausing"
    PAUSED = "paused"
    RESUMING = "resuming"
    RESETTING = "resetting"
    SINGLE_STEPPING = "single_stepping"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"
    CLOSED = "closed"


class RuntimeEventKind(StrEnum):
    STATE_CHANGED = "state_changed"
    BEFORE_STEP = "before_step"
    AFTER_STEP = "after_step"
    BEFORE_RESET = "before_reset"
    AFTER_RESET = "after_reset"
    WORLD_STATE_COMMITTED = "world_state_committed"
    OBSERVATION_COMMITTED = "observation_committed"
    PREPARED = "prepared"
    STARTED = "started"
    PAUSED = "paused"
    RESUMED = "resumed"
    RESET = "reset"
    STEP_COMPLETED = "step_completed"
    STOPPED = "stopped"
    CLOSED = "closed"
    FAILED = "failed"
    CALLBACK_FAILED = "callback_failed"
    CALLBACK_SLOW = "callback_slow"
    PROVIDER_FAILED = "provider_failed"
    MAILBOX_REJECTED = "mailbox_rejected"
    COMMAND_ACCEPTED = "command_accepted"
    COMMAND_STARTED = "command_started"
    COMMAND_TERMINATED = "command_terminated"
    PARTICIPANT_PREPARED = "participant_prepared"
    PARTICIPANT_GENERATION_STARTED = "participant_generation_started"
    PARTICIPANT_GENERATION_ENDED = "participant_generation_ended"
    PARTICIPANT_FAILED = "participant_failed"
    PARTICIPANT_CLOSED = "participant_closed"
    COMPLETION_REQUESTED = "completion_requested"
    TERMINAL_SEMANTIC_CUT = "terminal_semantic_cut"
    FINALIZER_RESULT = "finalizer_result"
    FINAL_OUTCOME = "final_outcome"
    CHECKPOINT_CREATED = "checkpoint_created"
    CHECKPOINT_RESTORED = "checkpoint_restored"


class CallbackFailurePolicy(StrEnum):
    FAIL_RUNTIME = "fail_runtime"
    ISOLATE = "isolate"


class MailboxOverflowPolicy(StrEnum):
    REJECT_NEW = "reject_new"
    BLOCK_WITH_TIMEOUT = "block_with_timeout"


class TicketState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    TIMED_OUT = "timed_out"


@dataclass(frozen=True, slots=True)
class BackendTick:
    step_index: int
    sim_time_seconds: float

    def __post_init__(self) -> None:
        try:
            step_index = canonical_int(self.step_index, "backend step index")
            sim_time_seconds = canonical_float(self.sim_time_seconds, "backend simulation time")
        except (TypeError, ValueError) as error:
            raise RuntimeInvariantError("backend tick must be finite and non-negative") from error
        if step_index < 0 or not math.isfinite(sim_time_seconds) or sim_time_seconds < 0.0:
            raise RuntimeInvariantError("backend tick must be finite and non-negative")
        object.__setattr__(self, "step_index", step_index)
        object.__setattr__(self, "sim_time_seconds", sim_time_seconds)


@dataclass(frozen=True, slots=True)
class RuntimePublicationClock:
    """One coherent runtime clock, independent of delayed payload observations."""

    generation: int
    sim_tick: int
    sim_time_s: float

    def __post_init__(self) -> None:
        if type(self.generation) is not int or self.generation < 0:
            raise RuntimeInvariantError("publication generation must be a nonnegative integer")
        if type(self.sim_tick) is not int or self.sim_tick < 0:
            raise RuntimeInvariantError("publication tick must be a nonnegative integer")
        value = canonical_float(self.sim_time_s, "publication simulation time")
        if not math.isfinite(value) or value < 0:
            raise RuntimeInvariantError("publication simulation time must be finite and nonnegative")
        object.__setattr__(self, "sim_time_s", value)


@dataclass(frozen=True, slots=True)
class RuntimeSnapshot:
    run_id: str
    state: RuntimeState
    tick: int
    sim_time_seconds: float
    wall_time_seconds: float
    generation: int

    def __post_init__(self) -> None:
        try:
            run_id = canonical_string(self.run_id, "runtime snapshot run_id")
            tick = canonical_int(self.tick, "runtime snapshot tick")
            sim_time_seconds = canonical_float(self.sim_time_seconds, "runtime snapshot simulation time")
            wall_time_seconds = canonical_float(self.wall_time_seconds, "runtime snapshot wall time")
            generation = canonical_int(self.generation, "runtime snapshot generation")
        except (TypeError, ValueError) as error:
            raise RuntimeInvariantError("runtime snapshot contains invalid portable values") from error
        if (
            not isinstance(self.state, RuntimeState)
            or tick < 0
            or generation < 0
            or not math.isfinite(sim_time_seconds)
            or sim_time_seconds < 0.0
            or not math.isfinite(wall_time_seconds)
            or wall_time_seconds < 0.0
        ):
            raise RuntimeInvariantError("runtime snapshot contains invalid portable values")
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "tick", tick)
        object.__setattr__(self, "sim_time_seconds", sim_time_seconds)
        object.__setattr__(self, "wall_time_seconds", wall_time_seconds)
        object.__setattr__(self, "generation", generation)


@dataclass(frozen=True, slots=True)
class RuntimeEvent:
    sequence: int
    run_id: str
    kind: RuntimeEventKind
    state: RuntimeState
    tick: int
    sim_time_seconds: float
    wall_time_seconds: float
    generation: int
    details: Mapping[str, Any] = field(default_factory=dict)
    committed: CommittedTickEnvelope | None = None
    published_monotonic_ns: int = field(default_factory=time.monotonic_ns)
    record_sequence: int | None = None

    def __post_init__(self) -> None:
        try:
            run_id = canonical_string(self.run_id, "runtime event run_id")
            sequence = canonical_int(self.sequence, "runtime event sequence")
            tick = canonical_int(self.tick, "runtime event tick")
            sim_time_seconds = canonical_float(self.sim_time_seconds, "runtime event simulation time")
            wall_time_seconds = canonical_float(self.wall_time_seconds, "runtime event wall time")
            generation = canonical_int(self.generation, "runtime event generation")
            published_monotonic_ns = canonical_int(
                self.published_monotonic_ns,
                "runtime event published_monotonic_ns",
            )
            record_sequence = (
                None
                if self.record_sequence is None
                else canonical_int(self.record_sequence, "runtime event record_sequence")
            )
        except (TypeError, ValueError) as error:
            raise RuntimeInvariantError("runtime event contains invalid portable values") from error
        if (
            not isinstance(self.kind, RuntimeEventKind)
            or not isinstance(self.state, RuntimeState)
            or sequence <= 0
            or tick < 0
            or generation < 0
            or not math.isfinite(sim_time_seconds)
            or sim_time_seconds < 0.0
            or not math.isfinite(wall_time_seconds)
            or wall_time_seconds < 0.0
            or published_monotonic_ns <= 0
            or (record_sequence is not None and record_sequence <= 0)
        ):
            raise RuntimeInvariantError("runtime event contains invalid portable values")
        details = dict(self.details)
        if any(type(key) is not str for key in details):
            raise RuntimeInvariantError("runtime event detail keys must be exact builtin strings")
        if self.committed is not None and type(self.committed) is not CommittedTickEnvelope:
            raise RuntimeInvariantError("runtime event committed stamp must be a CommittedTickEnvelope or None")
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "sequence", sequence)
        object.__setattr__(self, "tick", tick)
        object.__setattr__(self, "sim_time_seconds", sim_time_seconds)
        object.__setattr__(self, "wall_time_seconds", wall_time_seconds)
        object.__setattr__(self, "generation", generation)
        object.__setattr__(self, "published_monotonic_ns", published_monotonic_ns)
        object.__setattr__(self, "record_sequence", record_sequence)
        object.__setattr__(self, "details", MappingProxyType(details))


@runtime_checkable
class RuntimeBackend(Protocol):
    """Injected adapter matching UniRoboSim's build/reset/step/close lifecycle.

    ``prepare`` owns provider/session/world construction. ``reset`` and ``step``
    map to the live World. ``close`` must be idempotent. Every method is invoked
    exclusively by the RuntimeKernel's simulation-authority thread.
    """

    def prepare(self, plan: object, *, seed: int) -> BackendTick | object | None: ...

    def reset(self, *, seed: int) -> BackendTick | object | None: ...

    def step(self) -> BackendTick | object: ...

    def read_observation(self, entity_id: str, provider_key: str) -> object: ...

    def close(self) -> None: ...


@runtime_checkable
class AuthorityCommand(Protocol):
    """Trusted mutation submitted through the sole backend-authority boundary.

    ControlService and other core services may implement this protocol. Data and
    interface plugins must use their public services instead of constructing
    backend commands directly.
    """

    @property
    def operation(self) -> str: ...

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> object: ...


class CancellationToken:
    """Live thread-safe cancellation token for explicitly cooperative commands."""

    def __init__(self) -> None:
        self._requested = threading.Event()
        self._lock = threading.Lock()
        self._safe_point_sequence = 0
        self._last_safe_point: str | None = None

    @property
    def requested(self) -> bool:
        return self._requested.is_set()

    @property
    def safe_point_sequence(self) -> int:
        with self._lock:
            return self._safe_point_sequence

    @property
    def last_safe_point(self) -> str | None:
        with self._lock:
            return self._last_safe_point

    def _request(self) -> bool:
        self._requested.set()
        return True

    def safe_point(self, name: str = "safe_point") -> None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("cancellation safe-point name must be non-empty")
        with self._lock:
            self._safe_point_sequence += 1
            self._last_safe_point = name
        if self._requested.is_set():
            raise CancellationRequestedError(name)


@dataclass(frozen=True, slots=True)
class CooperativeExecutionContext:
    """Runtime snapshot plus the live token supplied only to cooperative work."""

    runtime: RuntimeSnapshot
    cancellation: CancellationToken

    def safe_point(self, name: str = "safe_point") -> None:
        self.cancellation.safe_point(name)


@runtime_checkable
class CooperativeAuthorityCommand(Protocol):
    """Explicit opt-in command contract for safe-point cancellation."""

    @property
    def operation(self) -> str: ...

    def execute_cooperatively(
        self,
        backend: RuntimeBackend,
        context: CooperativeExecutionContext,
    ) -> object: ...


SeedHook = Callable[[int, int], None]


def derive_generation_seed(base_seed: int, generation: int) -> int:
    """Derive a stable 32-bit seed without relying on process hash state."""

    if not isinstance(base_seed, int) or isinstance(base_seed, bool):
        raise TypeError("base seed must be an integer")
    if not isinstance(generation, int) or isinstance(generation, bool) or generation <= 0:
        raise ValueError("generation must be a positive integer")
    digest = hashlib.sha256(f"{base_seed}:{generation}".encode("ascii")).digest()
    return int.from_bytes(digest[:4], "big")


def default_seed_hook(seed: int, generation: int) -> None:
    """Seed process RNGs on the authority thread for legacy plugin compatibility."""

    derived = derive_generation_seed(seed, generation)
    random.seed(derived)
    try:
        import numpy as np

        np.random.seed(derived)
    except ImportError:
        pass


@dataclass(frozen=True, slots=True)
class RuntimeOptions:
    mailbox_capacity: int = 64
    # Three public command events are retained per accepted command.  The
    # default covers the 1,600-command concurrency/replay acceptance workload
    # plus lifecycle events without requiring consumers to rely on ticket IDs.
    event_history_capacity: int = 8192
    observation_history_capacity: int = 256
    mailbox_batch_limit: int = 64
    idle_wait_seconds: float = 0.01
    step_pacing_seconds: float | None = None
    mailbox_overflow_policy: MailboxOverflowPolicy = MailboxOverflowPolicy.REJECT_NEW
    mailbox_submit_timeout_seconds: float = 0.1
    callback_budget_seconds: float | None = None

    def __post_init__(self) -> None:
        integer_values = (
            self.mailbox_capacity,
            self.event_history_capacity,
            self.observation_history_capacity,
            self.mailbox_batch_limit,
        )
        if any(not isinstance(value, int) or isinstance(value, bool) or value <= 0 for value in integer_values):
            raise ValueError("runtime capacities and batch limit must be positive integers")
        if not math.isfinite(self.idle_wait_seconds) or self.idle_wait_seconds <= 0:
            raise ValueError("idle_wait_seconds must be finite and positive")
        if self.step_pacing_seconds is not None and (
            not math.isfinite(self.step_pacing_seconds) or self.step_pacing_seconds < 0
        ):
            raise ValueError("step_pacing_seconds must be finite and non-negative")
        if not isinstance(self.mailbox_overflow_policy, MailboxOverflowPolicy):
            raise TypeError("mailbox_overflow_policy must be MailboxOverflowPolicy")
        if not math.isfinite(self.mailbox_submit_timeout_seconds) or self.mailbox_submit_timeout_seconds < 0:
            raise ValueError("mailbox_submit_timeout_seconds must be finite and non-negative")
        if self.callback_budget_seconds is not None and (
            not math.isfinite(self.callback_budget_seconds) or self.callback_budget_seconds <= 0
        ):
            raise ValueError("callback_budget_seconds must be finite and positive")


_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")


@dataclass(frozen=True, slots=True, order=True)
class EntityId:
    value: str

    def __post_init__(self) -> None:
        try:
            value = canonical_string(self.value, "entity ID")
        except (TypeError, ValueError) as error:
            raise ValueError("entity ID must be a stable non-empty identifier") from error
        if not _IDENTIFIER.fullmatch(value):
            raise ValueError("entity ID must be a stable non-empty identifier")
        object.__setattr__(self, "value", value)

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True, order=True)
class ObservationKey:
    value: str

    def __post_init__(self) -> None:
        try:
            value = canonical_string(self.value, "observation key")
        except (TypeError, ValueError) as error:
            raise ValueError("observation key must be a stable non-empty identifier") from error
        if not _IDENTIFIER.fullmatch(value):
            raise ValueError("observation key must be a stable non-empty identifier")
        object.__setattr__(self, "value", value)

    def __str__(self) -> str:
        return self.value


class AuthorityGuard:
    """Small reusable thread-affinity guard for adapters and runtime internals."""

    def __init__(self) -> None:
        self._owner_thread_id: int | None = None

    @property
    def owner_thread_id(self) -> int | None:
        return self._owner_thread_id

    def bind(self) -> None:
        thread_id = threading.get_ident()
        if self._owner_thread_id is None:
            self._owner_thread_id = thread_id
        elif self._owner_thread_id != thread_id:
            raise ThreadAffinityError("simulation authority cannot migrate between threads")

    def assert_current(self) -> None:
        if self._owner_thread_id is None or threading.get_ident() != self._owner_thread_id:
            raise ThreadAffinityError("operation requires the simulation-authority thread")


def normalize_backend_tick(value: object | None, fallback: BackendTick) -> BackendTick:
    """Normalize UniRoboSim Tick-like return values without importing its SDK."""

    if value is None:
        return fallback
    if isinstance(value, BackendTick):
        return value
    tick = getattr(value, "tick", value)
    step_index = getattr(tick, "step_index", None)
    sim_time = getattr(tick, "sim_time_seconds", None)
    if step_index is None or sim_time is None:
        raise RuntimeInvariantError("backend must return a Tick-like value")
    return BackendTick(step_index=step_index, sim_time_seconds=sim_time)


def monotonic_wall_time() -> float:
    return time.monotonic()
