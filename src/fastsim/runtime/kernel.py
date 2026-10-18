"""Instance-scoped FastSim lifecycle and simulation-authority runtime."""

from __future__ import annotations

import math
import queue
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar, cast

from ._authority_reads import (
    _AuthorityReadOutcome,
    _AuthorityReadRequest,
    _canonical_authority_read_operation,
    _ExpectedAuthorityReadFailure,
)
from ._validation import bounded_exception_text, bounded_type_name, canonical_string, normalize_timeout
from .contracts import (
    AuthorityCommand,
    AuthorityGuard,
    BackendTick,
    CallbackFailurePolicy,
    CancellationToken,
    CooperativeAuthorityCommand,
    CooperativeExecutionContext,
    MailboxOverflowPolicy,
    RuntimeBackend,
    RuntimeEvent,
    RuntimeEventKind,
    RuntimeOptions,
    RuntimePublicationClock,
    RuntimeSnapshot,
    RuntimeState,
    SeedHook,
    default_seed_hook,
    derive_generation_seed,
    monotonic_wall_time,
    normalize_backend_tick,
)
from .errors import (
    AuthorityParticipantExecutionError,
    AuthorityParticipantRegistrationError,
    CallbackExecutionError,
    CancellationRequestedError,
    InvalidRuntimeStateError,
    MailboxFullError,
    MailboxSubmitTimeoutError,
    RecordingHistoryUnavailableError,
    RequiredObservationError,
    RuntimeFailedError,
    RuntimeGenerationChangedError,
    RuntimeInvariantError,
    TerminalOperationSupersededError,
    ThreadAffinityError,
)
from .observations import ObservationHub, ObservationSnapshot, ProviderFailurePolicy
from .participants import (
    AuthorityCloseReason,
    AuthorityGenerationEnding,
    AuthorityGenerationEndReason,
    AuthorityGenerationStarted,
    AuthorityGenerationStartReason,
    AuthorityParticipantClose,
    AuthorityParticipantSpec,
    AuthorityPostCommitDirective,
    AuthorityPrepareContext,
    AuthorityStepMode,
    AuthorityTickCommit,
    AuthorityTickStart,
)
from .recording import CommittedTickEnvelope, _CommittedTickSource
from .tickets import RuntimeTicket
from .world_state import WorldStateFieldSchema, WorldStateHub, WorldStateSnapshot, WorldStateValue

T = TypeVar("T")
_INHERIT_RECORD_SEQUENCE_ALLOCATOR = object()


def _validate_committed_snapshot_pair(
    envelope: CommittedTickEnvelope,
    world_state: WorldStateSnapshot,
    observation: ObservationSnapshot,
) -> None:
    """Fail closed when a public state read observes an invalid committed pair."""

    if type(world_state) is not WorldStateSnapshot or type(observation) is not ObservationSnapshot:
        raise RuntimeInvariantError("committed state requires exact portable snapshot types")
    if (
        world_state.run_id != envelope.run_id
        or observation.run_id != envelope.run_id
        or world_state.generation != envelope.generation
        or observation.generation != envelope.generation
        or world_state.sim_tick != envelope.sim_tick
        or observation.sim_tick != envelope.sim_tick
        or world_state.sim_time_s != envelope.sim_time_s
        or observation.sim_time_s != envelope.sim_time_s
        or observation.sequence != envelope.observation_sequence
        or world_state.captured_monotonic_ns != envelope.captured_monotonic_ns
        or observation.captured_monotonic_ns != envelope.captured_monotonic_ns
    ):
        raise RuntimeInvariantError("committed state snapshots do not match their committed tick envelope")


def _bounded_exception_text(error: BaseException) -> str:
    """Render an exception for portable diagnostics without trusting ``__str__``."""

    return bounded_exception_text(error)


@dataclass(slots=True)
class _Envelope(Generic[T]):
    operation: str
    execute: Callable[[], T]
    ticket: RuntimeTicket[T]
    mutation: bool = False
    accepted_generation: int | None = None
    execute_deadline_monotonic: float | None = None
    render_frame_clock: BackendTick | None = None
    accepted: threading.Event = field(default_factory=threading.Event)


@dataclass(frozen=True, slots=True)
class _RegisteredCallback:
    event_kind: RuntimeEventKind | None
    priority: int
    sequence: int
    name: str
    callback: Callable[[RuntimeEvent], None]
    failure_policy: CallbackFailurePolicy


class RuntimeEventSubscription:
    """Bounded ordered runtime-event stream for interfaces and diagnostics."""

    def __init__(self, capacity: int):
        if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity <= 0:
            raise ValueError("event subscription capacity must be a positive integer")
        self._capacity = capacity
        self._items: deque[RuntimeEvent] = deque()
        self._dropped = 0
        self._closed = False
        self._condition = threading.Condition()

    @property
    def dropped(self) -> int:
        with self._condition:
            return self._dropped

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    def _publish(self, event: RuntimeEvent) -> None:
        with self._condition:
            if self._closed:
                return
            if len(self._items) >= self._capacity:
                self._items.popleft()
                self._dropped += 1
            self._items.append(event)
            self._condition.notify()

    def _bootstrap(self, events: tuple[RuntimeEvent, ...]) -> None:
        with self._condition:
            if self._closed or self._items:
                raise RuntimeError("runtime event subscription cannot be bootstrapped")
            if len(events) > self._capacity:
                raise RecordingHistoryUnavailableError("runtime event replay exceeds subscription capacity")
            self._items.extend(events)
            if events:
                self._condition.notify_all()

    def get(self, timeout: float | None = None) -> RuntimeEvent:
        timeout = normalize_timeout(timeout, "runtime event subscription timeout")
        with self._condition:
            available = self._condition.wait_for(lambda: bool(self._items) or self._closed, timeout)
            if not available:
                raise TimeoutError("runtime event subscription timed out")
            if not self._items:
                raise RuntimeError("runtime event subscription is closed")
            return self._items.popleft()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def __enter__(self) -> RuntimeEventSubscription:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class RuntimeKernel:
    """Own one backend on one authority thread with a bounded request boundary.

    The kernel is intentionally independent from the legacy ``FastSim`` singleton.
    It consumes only an immutable plan-like object and an injected backend adapter.
    Scene construction, control semantics, and plugin business logic live outside
    this class.
    """

    def __init__(
        self,
        plan: object,
        backend: RuntimeBackend,
        *,
        options: RuntimeOptions | None = None,
        seed: int | None = None,
        seed_hook: SeedHook = default_seed_hook,
        thread_name: str | None = None,
        run_id: str | None = None,
        authority_participants: Iterable[AuthorityParticipantSpec] = (),
        record_sequence_allocator: Callable[[], int] | None = None,
        observation_record_sequence_allocator: Callable[[], int] | object | None = (_INHERIT_RECORD_SEQUENCE_ALLOCATOR),
        observation_channel_record_sequence_allocator: Callable[[], int] | None = None,
        observation_channel_capture_keys: Iterable[str] = (),
        observation_once_channels: Iterable[str] = (),
        start_paused: bool = False,
    ):
        if not isinstance(backend, RuntimeBackend):
            raise TypeError("backend does not implement RuntimeBackend")
        self._plan = plan
        self._backend = backend
        self._options = options or RuntimeOptions()
        self._base_seed = self._plan_seed(plan) if seed is None else seed
        if not isinstance(self._base_seed, int) or isinstance(self._base_seed, bool):
            raise TypeError("runtime seed must be an integer")
        if not callable(seed_hook):
            raise TypeError("seed_hook must be callable")
        if type(start_paused) is not bool:
            raise TypeError("start_paused must be boolean")
        if record_sequence_allocator is not None and not callable(record_sequence_allocator):
            raise TypeError("record_sequence_allocator must be callable or None")
        if observation_record_sequence_allocator is _INHERIT_RECORD_SEQUENCE_ALLOCATOR:
            observation_allocator = record_sequence_allocator
        elif observation_record_sequence_allocator is None or callable(observation_record_sequence_allocator):
            observation_allocator = observation_record_sequence_allocator
        else:
            raise TypeError("observation_record_sequence_allocator must be callable or None")
        if observation_channel_record_sequence_allocator is not None and not callable(
            observation_channel_record_sequence_allocator
        ):
            raise TypeError("observation_channel_record_sequence_allocator must be callable or None")
        self._seed_hook = seed_hook
        self._start_paused = start_paused
        self._physics_dt = self._plan_physics_dt(plan)
        self._thread_name = thread_name or f"fastsim-authority-{id(self):x}"
        try:
            self._run_id = canonical_string(uuid.uuid4().hex if run_id is None else run_id, "runtime run_id")
        except (TypeError, ValueError) as error:
            raise ValueError("runtime run_id must be non-empty") from error
        self._authority_participants = self._seal_authority_participants(authority_participants)
        self._record_sequence_allocator = record_sequence_allocator
        self._prepared_participants: list[AuthorityParticipantSpec] = []
        self._generation_participants: list[AuthorityParticipantSpec] = []
        self._closed_participant_ids: set[str] = set()

        self._state = RuntimeState.NEW
        self._tick = 0
        self._sim_time = 0.0
        self._generation = 0
        self._publication_clock = RuntimePublicationClock(0, 0, 0.0)
        self._failure: BaseException | None = None
        self._failure_operation: str | None = None
        self._backend_prepared = False
        self._backend_stopped = False
        self._backend_closed = False
        self._cleanup_complete = False
        self._cleanup_terminal_failure: BaseException | None = None
        self._authority_guard = AuthorityGuard()

        self._mailbox: queue.Queue[_Envelope[Any]] = queue.Queue(self._options.mailbox_capacity)
        self._deferred_mailbox: deque[_Envelope[Any]] = deque()
        self._pending_mutations: deque[_Envelope[Any]] = deque()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._thread_started = threading.Event()
        self._thread_exited = threading.Event()
        self._terminal_lock = threading.Lock()
        self._terminal: _Envelope[RuntimeSnapshot] | None = None
        self._pause_lock = threading.Lock()
        self._pause_barrier: _Envelope[RuntimeSnapshot] | None = None
        self._physics_in_progress = False
        self._physics_holds: dict[str, tuple[int, Callable[[], bool] | None]] = {}
        self._close_lock = threading.Lock()
        self._cleanup_retry_ready = threading.Event()
        self._cleanup_sequence = 0
        self._exit_requested = False

        self._state_lock = threading.RLock()
        self._event_lock = threading.RLock()
        self._event_sequence = 0
        self._submission_lock = threading.Lock()
        self._ticket_sequence = 0
        self._submission_sequence = 0
        self._execution_sequence = 0
        self._events: deque[RuntimeEvent] = deque(maxlen=self._options.event_history_capacity)
        self._event_history_evicted = False
        self._event_history_evicted_record_sequence = 0
        self._event_subscriptions: set[RuntimeEventSubscription] = set()
        self._event_stream_closed = False
        self._callbacks: list[_RegisteredCallback] = []
        self._callback_sequence = 0
        self._committed_ticks = _CommittedTickSource(self._run_id)

        runtime_mapping = self._runtime_mapping(plan)
        self.observations = ObservationHub(
            self._options.observation_history_capacity,
            run_id=self._run_id,
            record_sequence_allocator=observation_allocator,
            channel_record_sequence_allocator=observation_channel_record_sequence_allocator,
            channel_capture_keys=observation_channel_capture_keys,
            physics_hz=runtime_mapping.get("physics_hz"),
            sensor_hz=runtime_mapping.get("sensor_hz"),
            rate_policy=runtime_mapping.get("rate_policy", "exact"),
            once_channels=observation_once_channels,
        )
        self.world_state = WorldStateHub(
            self._options.observation_history_capacity,
            run_id=self._run_id,
        )
        self.world_states = self.world_state

    @staticmethod
    def _runtime_mapping(plan: object) -> Mapping[str, Any]:
        value = getattr(plan, "runtime", None)
        if value is None and isinstance(plan, Mapping):
            value = plan.get("runtime", {})
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise TypeError("plan.runtime must be a mapping")
        return value

    @classmethod
    def _plan_seed(cls, plan: object) -> int:
        return cls._runtime_mapping(plan).get("seed", 0)

    @classmethod
    def _plan_physics_dt(cls, plan: object) -> float:
        value = cls._runtime_mapping(plan).get("physics_hz", 60.0)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
            raise ValueError("plan runtime physics_hz must be positive")
        return 1.0 / float(value)

    @staticmethod
    def _seal_authority_participants(
        participants: Iterable[AuthorityParticipantSpec],
    ) -> tuple[AuthorityParticipantSpec, ...]:
        try:
            sealed = tuple(participants)
        except TypeError as error:
            raise AuthorityParticipantRegistrationError(
                "authority participants must be an iterable of AuthorityParticipantSpec"
            ) from error
        for spec in sealed:
            if not isinstance(spec, AuthorityParticipantSpec):
                raise AuthorityParticipantRegistrationError(
                    "authority participants must contain only AuthorityParticipantSpec values"
                )
        ids = [spec.participant_id for spec in sealed]
        orders = [spec.order for spec in sealed]
        duplicate_ids = sorted({participant_id for participant_id in ids if ids.count(participant_id) > 1})
        duplicate_orders = sorted({order for order in orders if orders.count(order) > 1})
        if duplicate_ids:
            raise AuthorityParticipantRegistrationError(
                f"duplicate authority participant IDs: {', '.join(duplicate_ids)}"
            )
        if duplicate_orders:
            values = ", ".join(str(order) for order in duplicate_orders)
            raise AuthorityParticipantRegistrationError(f"duplicate authority participant orders: {values}")
        return tuple(sorted(sealed, key=lambda spec: (spec.order, spec.participant_id)))

    @property
    def state(self) -> RuntimeState:
        with self._state_lock:
            return self._state

    @property
    def failure(self) -> BaseException | None:
        with self._state_lock:
            return self._failure

    @property
    def failure_operation(self) -> str | None:
        with self._state_lock:
            return self._failure_operation

    @property
    def authority_thread_id(self) -> int | None:
        return self._authority_guard.owner_thread_id

    @property
    def authority_thread_alive(self) -> bool:
        thread = self._thread
        return bool(thread and thread.is_alive())

    @property
    def authority_participant_ids(self) -> tuple[str, ...]:
        """Return the sealed participant identities without exposing instances."""

        return tuple(spec.participant_id for spec in self._authority_participants)

    @property
    def mailbox_size(self) -> int:
        return self._mailbox.qsize() + len(self._deferred_mailbox)

    @property
    def terminal_operation(self) -> str | None:
        """Return the terminal operation that won linearization, if any."""

        with self._terminal_lock:
            return None if self._terminal is None else self._terminal.operation

    @property
    def snapshot(self) -> RuntimeSnapshot:
        with self._state_lock:
            return RuntimeSnapshot(
                run_id=self._run_id,
                state=self._state,
                tick=self._tick,
                sim_time_seconds=self._sim_time,
                wall_time_seconds=monotonic_wall_time(),
                generation=self._generation,
            )

    @property
    def publication_clock(self) -> RuntimePublicationClock:
        """Read one immutable clock reference without acquiring the authority lock.

        Writers replace it under _state_lock at the same clock commit boundary.
        Audit publishers may hold their sequence lock while reading this property;
        taking _state_lock here would introduce an authority/audit lock inversion.
        """
        return self._publication_clock

    @property
    def event_history(self) -> tuple[RuntimeEvent, ...]:
        with self._event_lock:
            return tuple(self._events)

    @property
    def last_event_sequence(self) -> int:
        """Return the last allocated lifecycle sequence without copying history."""

        with self._event_lock:
            return self._event_sequence

    def publish_application_event(
        self,
        kind: RuntimeEventKind,
        details: Mapping[str, Any],
    ) -> RuntimeEvent:
        """Publish one Core-owned application marker on the lifecycle stream."""

        allowed = {
            RuntimeEventKind.COMPLETION_REQUESTED,
            RuntimeEventKind.TERMINAL_SEMANTIC_CUT,
            RuntimeEventKind.FINALIZER_RESULT,
            RuntimeEventKind.FINAL_OUTCOME,
            RuntimeEventKind.CHECKPOINT_CREATED,
            RuntimeEventKind.CHECKPOINT_RESTORED,
        }
        if kind not in allowed:
            raise ValueError("application event kind is outside the Core-owned marker set")
        if not isinstance(details, Mapping):
            raise TypeError("application event details must be a mapping")
        return self._record_event(kind, details)

    @property
    def committed_tick(self) -> CommittedTickEnvelope | None:
        """Return the latest fully committed WorldState + Observation boundary."""

        return self._committed_ticks.latest

    @property
    def committed_state(self) -> tuple[WorldStateSnapshot, ObservationSnapshot] | None:
        """Return the immutable WorldState + Observation pair published at one boundary."""

        state = self._committed_ticks.latest_state
        if state is None:
            return None
        envelope, snapshots = state
        world_state, observation = snapshots
        _validate_committed_snapshot_pair(envelope, world_state, observation)
        return cast(tuple[WorldStateSnapshot, ObservationSnapshot], snapshots)

    def subscribe_events(
        self,
        capacity: int = 64,
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
    ) -> RuntimeEventSubscription:
        if type(replay_history) is not bool:
            raise TypeError("replay_history must be boolean")
        if from_record_sequence is not None and (type(from_record_sequence) is not int or from_record_sequence <= 0):
            raise ValueError("from_record_sequence must be a positive exact integer or None")
        if from_record_sequence is not None and not replay_history:
            raise ValueError("from_record_sequence requires replay_history=True")
        with self._event_lock:
            if self._event_stream_closed or self.state in {
                RuntimeState.FAILED,
                RuntimeState.STOPPED,
                RuntimeState.CLOSED,
            }:
                raise RuntimeError("runtime event stream is closed")
            self._event_subscriptions = {item for item in self._event_subscriptions if not item.closed}
            subscription = RuntimeEventSubscription(capacity)
            if replay_history:
                if self._record_sequence_allocator is None:
                    if from_record_sequence is not None:
                        raise RecordingHistoryUnavailableError("runtime event source has no ordered capture sequence")
                    if self._event_history_evicted:
                        raise RecordingHistoryUnavailableError("runtime event replay prefix has been evicted")
                    replay = tuple(self._events)
                else:
                    first = 1 if from_record_sequence is None else from_record_sequence
                    if self._event_history_evicted_record_sequence >= first:
                        raise RecordingHistoryUnavailableError("runtime event ordered replay prefix has been evicted")
                    replay = tuple(
                        event
                        for event in self._events
                        if event.record_sequence is not None and event.record_sequence >= first
                    )
                subscription._bootstrap(replay)
            self._event_subscriptions.add(subscription)
        return subscription

    def add_callback(
        self,
        event_kind: RuntimeEventKind | None,
        callback: Callable[[RuntimeEvent], None],
        *,
        priority: int = 0,
        failure_policy: CallbackFailurePolicy = CallbackFailurePolicy.FAIL_RUNTIME,
        name: str | None = None,
    ) -> int:
        if event_kind is not None and not isinstance(event_kind, RuntimeEventKind):
            raise TypeError("event_kind must be RuntimeEventKind or None")
        if not callable(callback):
            raise TypeError("callback must be callable")
        if not isinstance(priority, int) or isinstance(priority, bool):
            raise TypeError("callback priority must be an integer")
        with self._event_lock:
            self._callback_sequence += 1
            self._callbacks.append(
                _RegisteredCallback(
                    event_kind=event_kind,
                    priority=priority,
                    sequence=self._callback_sequence,
                    name=name or getattr(callback, "__name__", bounded_type_name(callback)),
                    callback=callback,
                    failure_policy=failure_policy,
                )
            )
            self._callbacks.sort(key=lambda item: (item.priority, item.sequence))
            return self._callback_sequence

    def remove_callback(self, token: int) -> bool:
        """Remove a callback; an in-progress dispatch retains its stable snapshot."""

        if not isinstance(token, int) or isinstance(token, bool):
            raise TypeError("callback token must be an integer")
        with self._event_lock:
            before = len(self._callbacks)
            self._callbacks = [callback for callback in self._callbacks if callback.sequence != token]
            return len(self._callbacks) != before

    def assert_authority_thread(self) -> None:
        self._authority_guard.assert_current()

    def prepare(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime prepare timeout")
        if self.state is not RuntimeState.NEW:
            raise InvalidRuntimeStateError(
                operation="prepare",
                current_state=self.state.value,
                allowed_states=(RuntimeState.NEW.value,),
            )
        self.observations.seal()
        self._ensure_thread()
        return self._wait(self._submit("prepare", self._do_prepare), timeout)

    def start(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime start timeout")
        return self._wait(self.request_start(), timeout)

    def pause(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime pause timeout")
        return self._wait(self.request_pause(), timeout)

    def _pause_with_fence(
        self,
        fence: Callable[[], T],
        timeout: float | None = None,
    ) -> tuple[T, RuntimeSnapshot]:
        """Close an external gate and install pause at one linearization point.

        This is a trusted Core primitive for the application composition root.
        The fence runs while ``_pause_lock`` excludes the start of another
        physics tick.  If a tick already owns that boundary, it may finish and
        observe the closed gate in ``after_commit``; otherwise the installed
        pause barrier wins before physics.  External callers use
        :meth:`RuntimeService.pause` and never receive this capability.

        The fence must only publish a bounded, non-blocking gate mutation.  It
        must never wait for a Runtime ticket while ``_pause_lock`` is held.
        """

        timeout = normalize_timeout(timeout, "runtime fenced-pause timeout")
        value, ticket = self._request_pause_with_fence(fence)
        return value, self._wait(ticket, timeout)

    def resume(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime resume timeout")
        return self._wait(self.request_resume(), timeout)

    def single_step(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime single-step timeout")
        return self._wait(self.request_single_step(), timeout)

    def reset(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime reset timeout")
        return self._wait(self.request_reset(), timeout)

    def synchronize(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime synchronize timeout")
        return self._wait(self.request_synchronize(), timeout)

    def request_physics_hold(
        self, token: str, ready: Callable[[], bool] | None = None, *, generation: int | None = None
    ) -> RuntimeTicket[RuntimeSnapshot]:
        def acquire() -> RuntimeSnapshot:
            self._require_state("physics.hold.acquire", RuntimeState.READY, RuntimeState.RUNNING, RuntimeState.PAUSED)
            if generation is not None and generation != self._generation:
                raise RuntimeGenerationChangedError("generation changed before physics hold acquisition")
            if token in self._physics_holds:
                raise ValueError("duplicate physics hold")
            self._physics_holds[token] = (self._generation, ready)
            return self.snapshot

        return self._submit("physics.hold.acquire", acquire, pin_generation=True)

    def request_hold_snapshot(self, token: str, generation: int) -> RuntimeTicket[RuntimeSnapshot | None]:
        def read() -> RuntimeSnapshot | None:
            self._validate_physics_hold(token, generation)
            self._physics_is_held()
            if self._physics_holds[token][1] is not None:
                return None
            return self.snapshot

        return self._submit("physics.hold.snapshot", read, pin_generation=True)

    def request_hold_execution(
        self, token: str, generation: int, terminal: Callable[[], bool]
    ) -> RuntimeTicket[RuntimeSnapshot]:
        def execute() -> RuntimeSnapshot:
            self._validate_physics_hold(token, generation)
            if self._physics_holds[token][1] is not None:
                raise ValueError("physics hold already executing")
            self._physics_holds[token] = (generation, terminal)
            return self.snapshot

        return self._submit("physics.hold.execute", execute, pin_generation=True)

    def request_hold_abort(self, token: str, generation: int) -> RuntimeTicket[RuntimeSnapshot]:
        def abort() -> RuntimeSnapshot:
            # Old generations cannot affect a reset Run. Releasing an error hold
            # leaves manual pause in place, never resumes failed/old control.
            if self._generation == generation and token in self._physics_holds:
                if self.state is RuntimeState.RUNNING:
                    self._do_pause()
                self._physics_holds.pop(token, None)
            return self.snapshot

        return self._submit("physics.hold.abort", abort)

    def _validate_physics_hold(self, token: str, generation: int) -> None:
        if generation != self._generation or token not in self._physics_holds:
            raise RuntimeGenerationChangedError("physics hold is absent or belongs to an old generation")

    def _physics_is_held(self) -> bool:
        held = False
        for token, (generation, terminal) in tuple(self._physics_holds.items()):
            if terminal is not None and terminal():
                self._physics_holds[token] = (generation, None)
                terminal = None
            held |= terminal is None
        return held

    def request_start(self) -> RuntimeTicket[RuntimeSnapshot]:
        return self._request_lifecycle("start", self._do_start, RuntimeState.READY)

    def request_pause(self) -> RuntimeTicket[RuntimeSnapshot]:
        _, ticket = self._request_pause_with_fence(lambda: None)
        return ticket

    def _request_pause_with_fence(
        self,
        fence: Callable[[], T],
    ) -> tuple[T, RuntimeTicket[RuntimeSnapshot]]:
        if not callable(fence):
            raise TypeError("runtime pause fence must be callable")
        with self._pause_lock:
            state = self.state
            if state is not RuntimeState.RUNNING:
                raise InvalidRuntimeStateError(
                    operation="pause",
                    current_state=state.value,
                    allowed_states=(RuntimeState.RUNNING.value,),
                )
            value = fence()
            existing = self._pause_barrier
            if existing is not None and not existing.ticket.done:
                return value, existing.ticket
            with self._submission_lock:
                self._ticket_sequence += 1
                self._submission_sequence += 1
                ticket: RuntimeTicket[RuntimeSnapshot] = RuntimeTicket(
                    "pause",
                    ticket_id=self._ticket_sequence,
                    submission_sequence=self._submission_sequence,
                    generation=self.snapshot.generation,
                    on_terminal=self._on_ticket_terminal,
                )
                envelope = _Envelope(
                    operation="pause",
                    execute=self._do_pause,
                    ticket=ticket,
                    accepted_generation=self.snapshot.generation,
                )
                self._record_command_event(RuntimeEventKind.COMMAND_ACCEPTED, ticket)
                envelope.accepted.set()
                self._pause_barrier = envelope
        self._wake.set()
        return value, ticket

    def request_resume(self) -> RuntimeTicket[RuntimeSnapshot]:
        return self._request_lifecycle("resume", self._do_resume, RuntimeState.PAUSED)

    def request_single_step(self) -> RuntimeTicket[RuntimeSnapshot]:
        return self._request_lifecycle(
            "single_step",
            self._do_single_step,
            RuntimeState.PAUSED,
        )

    def request_reset(self) -> RuntimeTicket[RuntimeSnapshot]:
        return self._request_lifecycle(
            "reset",
            self._do_reset,
            RuntimeState.READY,
            RuntimeState.RUNNING,
            RuntimeState.PAUSED,
        )

    def request_synchronize(self) -> RuntimeTicket[RuntimeSnapshot]:
        return self._request_lifecycle(
            "synchronize",
            lambda: self.snapshot,
            RuntimeState.READY,
            RuntimeState.RUNNING,
            RuntimeState.PAUSED,
            mutation=True,
        )

    def _request_lifecycle(
        self,
        operation: str,
        execute: Callable[[], RuntimeSnapshot],
        *allowed: RuntimeState,
        mutation: bool = False,
    ) -> RuntimeTicket[RuntimeSnapshot]:
        state = self.state
        if state not in allowed:
            raise InvalidRuntimeStateError(
                operation=operation,
                current_state=state.value,
                allowed_states=tuple(item.value for item in allowed),
            )
        return self._submit(operation, execute, mutation=mutation)

    def submit_authority(
        self,
        command: AuthorityCommand | CooperativeAuthorityCommand,
        *,
        submit_timeout: float | None = None,
        execute_deadline_seconds: float | None = None,
    ) -> RuntimeTicket[object]:
        """Submit one trusted core command without exposing the backend elsewhere."""

        cooperative = isinstance(command, CooperativeAuthorityCommand)
        if not cooperative and not isinstance(command, AuthorityCommand):
            raise TypeError("command does not implement AuthorityCommand or CooperativeAuthorityCommand")
        if not isinstance(command.operation, str) or not command.operation.strip():
            raise ValueError("authority command operation must be non-empty")
        submit_timeout = normalize_timeout(submit_timeout, "authority submit timeout")
        execute_deadline_seconds = normalize_timeout(
            execute_deadline_seconds,
            "authority execute deadline",
            positive=True,
        )

        cancellation_token = CancellationToken() if cooperative else None

        def execute() -> object:
            self._require_state(
                command.operation,
                RuntimeState.READY,
                RuntimeState.RUNNING,
                RuntimeState.PAUSED,
            )
            self.assert_authority_thread()
            if cooperative:
                assert cancellation_token is not None
                return command.execute_cooperatively(
                    self._backend,
                    CooperativeExecutionContext(self.snapshot, cancellation_token),
                )
            return command.execute(self._backend, self.snapshot)

        deadline = None if execute_deadline_seconds is None else time.monotonic() + execute_deadline_seconds
        return self._submit(
            command.operation,
            execute,
            mutation=True,
            submit_timeout=submit_timeout,
            execute_deadline_monotonic=deadline,
            cancellation_token=cancellation_token,
        )

    def submit_render_frame(
        self,
        command: AuthorityCommand,
        *,
        source_tick: int,
        source_sim_time_seconds: float,
        submit_timeout: float | None = None,
        execute_deadline_seconds: float | None = None,
    ) -> RuntimeTicket[object]:
        """Apply state and commit one replay frame without advancing physics.

        This trusted composition-root port is intentionally distinct from the
        ordinary mutation boundary.  It is accepted only while paused and its
        source clock must advance strictly.  After the command
        succeeds, Core commits WorldState/Observation and invokes normal
        ``after_commit`` participants (including encoded media), but never calls
        :meth:`RuntimeBackend.step`.
        """

        if not isinstance(command, AuthorityCommand):
            raise TypeError("render-frame command does not implement AuthorityCommand")
        if not isinstance(command.operation, str) or not command.operation.strip():
            raise ValueError("render-frame command operation must be non-empty")
        if type(source_tick) is not int or source_tick < 0:
            raise ValueError("render-frame source_tick must be a non-negative exact integer")
        if (
            type(source_sim_time_seconds) not in {int, float}
            or not math.isfinite(float(source_sim_time_seconds))
            or float(source_sim_time_seconds) < 0.0
        ):
            raise ValueError("render-frame source_sim_time_seconds must be finite and non-negative")
        submit_timeout = normalize_timeout(submit_timeout, "render-frame submit timeout")
        execute_deadline_seconds = normalize_timeout(
            execute_deadline_seconds,
            "render-frame execute deadline",
            positive=True,
        )
        requested_clock = BackendTick(source_tick, float(source_sim_time_seconds))

        def execute() -> object:
            self._require_state(command.operation, RuntimeState.PAUSED)
            self.assert_authority_thread()
            return command.execute(self._backend, self.snapshot)

        deadline = None if execute_deadline_seconds is None else time.monotonic() + execute_deadline_seconds
        return self._submit(
            command.operation,
            execute,
            mutation=True,
            submit_timeout=submit_timeout,
            execute_deadline_monotonic=deadline,
            render_frame_clock=requested_clock,
        )

    def submit_authority_read(
        self,
        request: _AuthorityReadRequest[T],
        *,
        submit_timeout: float | None = None,
        execute_deadline_seconds: float | None = None,
    ) -> RuntimeTicket[_AuthorityReadOutcome[T]]:
        """Submit one private, generation-pinned read on the authority thread.

        Unlike authority mutations, reads execute directly from the shared
        mailbox while RUNNING and never enter the tick mutation barrier.  The
        returned outcome still requires generation validation before its payload
        can be released by a private provider.
        """

        # Capture the private request shape exactly once.  In particular, avoid a
        # runtime-checkable Protocol probe followed by a second property read:
        # descriptors must not be able to swap operation/execute between checks.
        operation = _canonical_authority_read_operation(request.operation)
        execute_request = request.execute
        if not callable(execute_request):
            raise TypeError("authority-read execute must be callable")
        submit_timeout = normalize_timeout(submit_timeout, "authority-read submit timeout")
        execute_deadline_seconds = normalize_timeout(
            execute_deadline_seconds,
            "authority-read execute deadline",
            positive=True,
        )

        def execute() -> _AuthorityReadOutcome[T]:
            self._require_state(operation, RuntimeState.READY, RuntimeState.RUNNING, RuntimeState.PAUSED)
            self.assert_authority_thread()
            context = self.snapshot
            try:
                value = execute_request(self._backend, context)
            except _ExpectedAuthorityReadFailure as error:
                failure = error.failure
                error.__traceback__ = None
                error.__cause__ = None
                error.__context__ = None
                return _AuthorityReadOutcome.failed(context, failure)
            return _AuthorityReadOutcome.success(context, value)

        deadline = None if execute_deadline_seconds is None else time.monotonic() + execute_deadline_seconds
        return self._submit(
            operation,
            execute,
            mutation=False,
            pin_generation=True,
            submit_timeout=submit_timeout,
            execute_deadline_monotonic=deadline,
        )

    def stop(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime stop timeout")
        state = self.state
        allowed = (RuntimeState.READY, RuntimeState.RUNNING, RuntimeState.PAUSED)
        if state not in allowed:
            raise InvalidRuntimeStateError(
                operation="stop",
                current_state=state.value,
                allowed_states=tuple(item.value for item in allowed),
            )
        ticket = self._request_terminal("stop", lambda: self._do_stop(close=False))
        if ticket.operation != "stop":
            raise TerminalOperationSupersededError("stop", ticket.operation)
        result = self._wait(ticket, timeout)
        self._join_authority(timeout)
        return result

    def close(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime close timeout")
        deadline = None if timeout is None else time.monotonic() + timeout
        remaining = self._remaining_deadline(deadline)
        acquired = self._close_lock.acquire() if remaining is None else self._close_lock.acquire(timeout=remaining)
        if not acquired:
            raise TimeoutError("runtime close did not acquire the terminal owner before caller deadline")
        try:
            return self._close_serialized(deadline)
        finally:
            self._close_lock.release()

    def _close_serialized(self, deadline: float | None) -> RuntimeSnapshot:
        state = self.state
        if state is RuntimeState.CLOSED:
            return self.snapshot
        if state is RuntimeState.FAILED:
            self._await_cleanup_retry_ready_or_exit(deadline)
            if not self._thread_exited.is_set():
                ticket = self._request_cleanup_retry()
                try:
                    self._wait(ticket, self._remaining_deadline(deadline))
                except BaseException:
                    if self._backend_closed:
                        self._await_authority_exit(self._remaining_deadline(deadline))
                    raise
                self._await_authority_exit(self._remaining_deadline(deadline))
            self._require_cleanup_complete_before_close()
            self._close_after_terminal()
            return self.snapshot
        if state is RuntimeState.STOPPED:
            self._require_cleanup_complete_before_close()
            self._close_after_terminal()
            return self.snapshot
        if state is RuntimeState.NEW and not self.authority_thread_alive:
            self._cleanup_complete = True
            with self._state_lock:
                self._state = RuntimeState.CLOSED
            self._record_event(RuntimeEventKind.STATE_CHANGED, {"previous": "new", "current": "closed"})
            self._record_event(RuntimeEventKind.CLOSED, {})
            self.observations.close()
            self.world_state.close()
            self._close_event_subscriptions()
            return self.snapshot
        try:
            ticket = self._request_terminal("close", lambda: self._do_stop(close=True))
        except RuntimeFailedError:
            return self._close_serialized(deadline)
        try:
            result = self._wait(ticket, self._remaining_deadline(deadline))
        except BaseException:
            if self._backend_closed:
                self._await_authority_exit(self._remaining_deadline(deadline))
            raise
        self._await_authority_exit(self._remaining_deadline(deadline))
        if self.state is RuntimeState.STOPPED:
            self._require_cleanup_complete_before_close()
            self._close_after_terminal()
            return self.snapshot
        if self.state is RuntimeState.FAILED:
            self._require_cleanup_complete_before_close()
            self._close_after_terminal()
            return self.snapshot
        return result

    def wait_until_terminated(self, timeout: float | None = None) -> RuntimeSnapshot:
        """Wait until the simulation-authority thread has completely exited.

        This is an observation barrier only.  It neither requests shutdown nor
        changes lifecycle state, so callers can first inspect ``FAILED`` and then
        explicitly call :meth:`close`.
        """

        timeout = normalize_timeout(timeout, "runtime termination wait timeout")
        thread = self._thread
        if thread is None:
            return self.snapshot
        self._await_authority_exit(timeout)
        return self.snapshot

    def wait_for_tick(self, minimum_tick: int, timeout: float = 2.0) -> RuntimeSnapshot:
        if not isinstance(minimum_tick, int) or isinstance(minimum_tick, bool) or minimum_tick < 0:
            raise ValueError("minimum_tick must be a non-negative integer")
        timeout = normalize_timeout(timeout, "runtime tick wait timeout", allow_none=False)
        assert timeout is not None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            snapshot = self.snapshot
            if snapshot.tick >= minimum_tick:
                return snapshot
            if snapshot.state in {RuntimeState.FAILED, RuntimeState.STOPPED, RuntimeState.CLOSED}:
                raise RuntimeFailedError(f"runtime reached {snapshot.state.value} before requested tick")
            time.sleep(min(0.001, self._options.idle_wait_seconds))
        raise TimeoutError(f"runtime did not reach tick {minimum_tick}")

    def _ensure_thread(self) -> None:
        with self._state_lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(target=self._run, name=self._thread_name, daemon=False)
            self._thread.start()
        if not self._thread_started.wait(2.0):
            raise RuntimeError("simulation authority thread did not start")

    def _submit(
        self,
        operation: str,
        execute: Callable[[], T],
        *,
        mutation: bool = False,
        pin_generation: bool = False,
        submit_timeout: float | None = None,
        execute_deadline_monotonic: float | None = None,
        cancellation_token: CancellationToken | None = None,
        render_frame_clock: BackendTick | None = None,
    ) -> RuntimeTicket[T]:
        # Keep lifecycle validation and publication in the admission lock shared
        # by terminal draining. A caller cannot enqueue behind the final drain.
        with self._submission_lock:
            state = self.state
            if state is RuntimeState.NEW and operation != "prepare":
                raise InvalidRuntimeStateError(
                    operation=operation,
                    current_state=state.value,
                    allowed_states=(),
                )
            if state is RuntimeState.FAILED:
                raise RuntimeFailedError("runtime is failed") from self.failure
            if state in {RuntimeState.STOPPED, RuntimeState.CLOSED, RuntimeState.STOPPING}:
                raise InvalidRuntimeStateError(
                    operation=operation,
                    current_state=state.value,
                    allowed_states=(),
                )
            accepted_generation = self.snapshot.generation
            self._ticket_sequence += 1
            ticket: RuntimeTicket[T] = RuntimeTicket(
                operation,
                ticket_id=self._ticket_sequence,
                submission_sequence=0,
                generation=accepted_generation,
                cancellation_token=cancellation_token,
                on_terminal=self._on_ticket_terminal,
            )
            envelope = _Envelope(
                operation=operation,
                execute=execute,
                ticket=ticket,
                mutation=mutation,
                accepted_generation=accepted_generation if mutation or pin_generation else None,
                execute_deadline_monotonic=execute_deadline_monotonic,
                render_frame_clock=render_frame_clock,
            )
            try:
                if self._options.mailbox_overflow_policy is MailboxOverflowPolicy.REJECT_NEW:
                    self._mailbox.put_nowait(envelope)
                else:
                    wait = self._options.mailbox_submit_timeout_seconds if submit_timeout is None else submit_timeout
                    wait = normalize_timeout(wait, "authority submit timeout", allow_none=False)
                    assert wait is not None
                    self._mailbox.put(envelope, timeout=wait)
            except queue.Full as error:
                self._record_event(RuntimeEventKind.MAILBOX_REJECTED, {"operation": operation})
                if self._options.mailbox_overflow_policy is MailboxOverflowPolicy.BLOCK_WITH_TIMEOUT:
                    raise MailboxSubmitTimeoutError(
                        f"runtime mailbox remained full for the submit timeout ({wait}s)"
                    ) from error
                raise MailboxFullError(
                    f"runtime mailbox is full ({self._options.mailbox_capacity} requests)"
                ) from error
            self._submission_sequence += 1
            ticket._accept(self._submission_sequence)
            self._record_command_event(RuntimeEventKind.COMMAND_ACCEPTED, ticket)
            envelope.accepted.set()
        self._wake.set()
        return ticket

    def _request_terminal(
        self,
        operation: str,
        execute: Callable[[], RuntimeSnapshot],
    ) -> RuntimeTicket[RuntimeSnapshot]:
        if self.state is RuntimeState.NEW:
            self._ensure_thread()
        with self._terminal_lock:
            if self._terminal is not None:
                return self._terminal.ticket
            if self.state is RuntimeState.FAILED:
                raise RuntimeFailedError("runtime failed before the terminal request linearized") from self.failure
            with self._submission_lock:
                self._ticket_sequence += 1
                self._submission_sequence += 1
                ticket: RuntimeTicket[RuntimeSnapshot] = RuntimeTicket(
                    operation,
                    ticket_id=self._ticket_sequence,
                    submission_sequence=self._submission_sequence,
                    generation=self.snapshot.generation,
                    on_terminal=self._on_ticket_terminal,
                )
                envelope = _Envelope(operation=operation, execute=execute, ticket=ticket)
                self._record_command_event(RuntimeEventKind.COMMAND_ACCEPTED, ticket)
                envelope.accepted.set()
                self._terminal = envelope
        self._wake.set()
        return ticket

    def _request_cleanup_retry(self) -> RuntimeTicket[RuntimeSnapshot]:
        """Queue one cleanup-only terminal request for the parked authority."""

        if self.state is not RuntimeState.FAILED or self._backend_closed:
            raise RuntimeInvariantError("cleanup retry requires a failed runtime with an owned backend")

        def retry() -> RuntimeSnapshot:
            self.assert_authority_thread()
            self._cleanup_retry_ready.clear()
            self._close_resources_once(
                generation_reason=AuthorityGenerationEndReason.FAILURE,
                close_reason=AuthorityCloseReason.FAILURE,
                cause=self.failure,
            )
            return self.snapshot

        with self._terminal_lock:
            if self._terminal is not None and not self._terminal.ticket.done:
                return self._terminal.ticket
            with self._submission_lock:
                self._ticket_sequence += 1
                self._submission_sequence += 1
                ticket: RuntimeTicket[RuntimeSnapshot] = RuntimeTicket(
                    "close.cleanup_retry",
                    ticket_id=self._ticket_sequence,
                    submission_sequence=self._submission_sequence,
                    generation=self.snapshot.generation,
                    on_terminal=self._on_ticket_terminal,
                )
                envelope = _Envelope(operation="close.cleanup_retry", execute=retry, ticket=ticket)
                self._record_command_event(RuntimeEventKind.COMMAND_ACCEPTED, ticket)
                envelope.accepted.set()
                self._terminal = envelope
        self._wake.set()
        return ticket

    def _wait(self, ticket: RuntimeTicket[T], timeout: float | None) -> T:
        if threading.get_ident() == self.authority_thread_id:
            raise ThreadAffinityError("authority callbacks cannot synchronously wait on runtime requests")
        timeout = normalize_timeout(timeout, "runtime ticket wait timeout")
        return ticket.result(timeout)

    def _join_authority(self, timeout: float | None) -> None:
        thread = self._thread
        if thread is None or thread is threading.current_thread():
            return
        thread.join(timeout)
        if thread.is_alive():
            raise TimeoutError("simulation authority did not terminate before caller deadline")

    def _await_authority_exit(self, timeout: float | None) -> None:
        """Wait for the exit signal and join within one caller deadline."""

        thread = self._thread
        if thread is None or thread is threading.current_thread():
            return
        started = time.monotonic()
        if not self._thread_exited.wait(timeout):
            raise TimeoutError("simulation authority did not terminate before caller deadline")
        remaining = None if timeout is None else max(0.0, timeout - (time.monotonic() - started))
        self._join_authority(remaining)

    @staticmethod
    def _remaining_deadline(deadline: float | None) -> float | None:
        if deadline is None:
            return None
        return max(0.0, deadline - time.monotonic())

    def _await_cleanup_retry_ready_or_exit(self, deadline: float | None) -> None:
        """Wait until initial failure cleanup finishes without racing its owner."""

        while not self._thread_exited.is_set():
            with self._terminal_lock:
                terminal_settled = self._terminal is None or self._terminal.ticket.done
            if self._cleanup_retry_ready.is_set() and terminal_settled:
                return
            remaining = self._remaining_deadline(deadline)
            if remaining is not None and remaining <= 0.0:
                raise TimeoutError("runtime cleanup did not reach a retry boundary before caller deadline")
            self._cleanup_retry_ready.wait(None if remaining is None else min(remaining, 0.01))

    def _require_cleanup_complete_before_close(self) -> None:
        if self._backend_prepared and not self._backend_closed:
            raise RuntimeInvariantError("simulation authority exited while the backend was still owned")
        if not self._cleanup_complete:
            error = RuntimeFailedError("runtime cleanup is incomplete and cannot be reported as closed")
            if self._cleanup_terminal_failure is not None:
                raise error from self._cleanup_terminal_failure
            raise error

    def _run(self) -> None:
        self._authority_guard.bind()
        self._thread_started.set()
        try:
            while not self._exit_requested:
                terminal = self._take_terminal()
                if terminal is not None:
                    self._execute_envelope(terminal, terminal=True)
                    continue

                pause = self._take_pause_barrier()
                if pause is not None:
                    self._execute_pause_barrier(pause)
                    continue

                processed = 0
                while processed < self._options.mailbox_batch_limit:
                    try:
                        envelope = self._next_mailbox_envelope()
                    except queue.Empty:
                        break
                    envelope.accepted.wait()
                    if envelope.mutation and self.state is RuntimeState.RUNNING and not self._physics_is_held():
                        self._pending_mutations.append(envelope)
                    else:
                        self._execute_envelope(envelope, terminal=False)
                    processed += 1
                    if self._exit_requested or self.state is RuntimeState.FAILED:
                        break

                if self._exit_requested:
                    continue
                if self.state is RuntimeState.FAILED:
                    self._wake.wait(self._options.idle_wait_seconds)
                    self._wake.clear()
                    continue
                if self._physics_is_held():
                    self._apply_pending_mutations()
                    if processed == 0:
                        self._wake.wait(self._options.idle_wait_seconds)
                        self._wake.clear()
                    continue
                if self.state is RuntimeState.RUNNING:
                    pause = self._begin_physics_or_take_pause()
                    if pause is not None:
                        self._execute_pause_barrier(pause)
                        continue
                    started = time.monotonic()
                    try:
                        self._do_step()
                    except BaseException as error:
                        self._fail(error, "step")
                    finally:
                        self._finish_physics_boundary()
                    pacing = self._options.step_pacing_seconds
                    if pacing is not None:
                        remaining = pacing - (time.monotonic() - started)
                        if remaining > 0:
                            self._wake.wait(remaining)
                            self._wake.clear()
                elif processed == 0:
                    self._wake.wait(self._options.idle_wait_seconds)
                    self._wake.clear()
        except BaseException as error:
            self._fail(error, "authority_loop")
            self._run_cleanup_only()
        finally:
            self._fail_pending()
            self._thread_exited.set()

    def _run_cleanup_only(self) -> None:
        """Keep the original authority alive until its backend ownership is released."""

        while not self._exit_requested:
            terminal = self._take_terminal()
            if terminal is not None:
                self._execute_envelope(terminal, terminal=True)
                continue
            self._wake.wait(self._options.idle_wait_seconds)
            self._wake.clear()

    def _take_terminal(self) -> _Envelope[RuntimeSnapshot] | None:
        with self._terminal_lock:
            if self._terminal is None or self._terminal.ticket.done:
                return None
            return self._terminal

    def _take_pause_barrier(self) -> _Envelope[RuntimeSnapshot] | None:
        with self._pause_lock:
            if self._pause_barrier is None or self._pause_barrier.ticket.done:
                return None
            return self._pause_barrier

    def _begin_physics_or_take_pause(self) -> _Envelope[RuntimeSnapshot] | None:
        """Linearize a pause barrier against the next physics tick.

        The authority loop calls this immediately before physics.  A pause that
        acquired ``_pause_lock`` first owns the between-ticks boundary and must
        run without another step.  Otherwise the current tick is considered in
        progress before a concurrent pause can linearize and that one complete
        tick is allowed to commit.
        """

        with self._pause_lock:
            pause = self._pause_barrier
            if pause is not None and not pause.ticket.done:
                return pause
            self._physics_in_progress = True
            return None

    def _finish_physics_boundary(self) -> None:
        with self._pause_lock:
            self._physics_in_progress = False

    def _next_mailbox_envelope(self) -> _Envelope[Any]:
        if self._deferred_mailbox:
            return self._deferred_mailbox.popleft()
        return self._mailbox.get_nowait()

    def _execute_pause_barrier(self, pause: _Envelope[RuntimeSnapshot]) -> None:
        """Execute every request accepted before pause, then pause without physics."""

        boundary_sequence = pause.ticket.submission_sequence
        while self._pending_mutations:
            pending = self._pending_mutations[0]
            if pending.ticket.submission_sequence >= boundary_sequence:
                break
            self._pending_mutations.popleft()
            self._execute_envelope(pending, terminal=False)
            if self.state is RuntimeState.FAILED:
                pause.ticket._fail(RuntimeFailedError("runtime failed before the pause barrier"))
                return
        while True:
            try:
                envelope = self._next_mailbox_envelope()
            except queue.Empty:
                break
            if envelope.ticket.submission_sequence >= boundary_sequence:
                self._deferred_mailbox.appendleft(envelope)
                break
            envelope.accepted.wait()
            self._execute_envelope(envelope, terminal=False)
            if self.state is RuntimeState.FAILED:
                pause.ticket._fail(RuntimeFailedError("runtime failed before the pause barrier"))
                return
        self._execute_envelope(pause, terminal=False)
        if self.state is RuntimeState.PAUSED:
            # A pause can arrive while the mailbox batch is being drained.
            # Mutations accepted after its fence may already be in the pending
            # queue; return them ahead of newer mailbox work so they execute at
            # the paused boundary without needing another physics tick.
            while self._pending_mutations:
                self._deferred_mailbox.appendleft(self._pending_mutations.pop())

    def _settle_pending_terminal_after_failure(self) -> None:
        """Resolve an accepted terminal that a winning runtime failure bypassed."""

        with self._terminal_lock:
            envelope = self._terminal
            if envelope is None or envelope.ticket.done:
                return
            execution_sequence = self._execution_sequence + 1
            if not envelope.ticket._begin(execution_sequence):
                return
            self._execution_sequence = execution_sequence
            self._record_command_event(RuntimeEventKind.COMMAND_STARTED, envelope.ticket)
            if envelope.operation == "close" and self._cleanup_complete:
                envelope.ticket._succeed(self.snapshot)
            else:
                envelope.ticket._fail(
                    RuntimeFailedError(f"terminal operation {envelope.operation!r} was superseded by runtime failure")
                )

    def _execute_envelope(self, envelope: _Envelope[Any], *, terminal: bool) -> None:
        envelope.accepted.wait()
        if envelope.execute_deadline_monotonic is not None and time.monotonic() >= envelope.execute_deadline_monotonic:
            envelope.ticket._expire_if_pending()
            return
        if envelope.accepted_generation is not None and envelope.accepted_generation != self._generation:
            request_kind = "mutation" if envelope.mutation else "authority read"
            envelope.ticket._fail(
                RuntimeGenerationChangedError(
                    f"{request_kind} {envelope.operation!r} was accepted in generation "
                    f"{envelope.accepted_generation} but current generation is {self._generation}"
                )
            )
            return
        execution_sequence = self._execution_sequence + 1
        if not envelope.ticket._begin(execution_sequence):
            return
        self._execution_sequence = execution_sequence
        self._record_command_event(RuntimeEventKind.COMMAND_STARTED, envelope.ticket)
        cleanup_sequence = self._cleanup_sequence
        try:
            result = envelope.execute()
            if envelope.render_frame_clock is not None:
                self._commit_render_frame(envelope.render_frame_clock)
        except CancellationRequestedError:
            envelope.ticket._cancel_running()
        except InvalidRuntimeStateError as error:
            envelope.ticket._fail(error)
        except BaseException as error:
            # Commit the runtime failure and release backend resources before
            # waking the ticket waiter.  The terminal ticket event is then the
            # last observable command event before live event streams close.
            if envelope.operation.startswith("physics.hold."):
                envelope.ticket._fail(error)
            else:
                self._fail(
                    error,
                    envelope.operation,
                    close_event_subscriptions=False,
                    cleanup_already_attempted=self._cleanup_sequence != cleanup_sequence,
                )
                envelope.ticket._fail(error)
                self._close_event_subscriptions()
        else:
            if (
                not envelope.mutation
                and envelope.accepted_generation is not None
                and envelope.accepted_generation != self._generation
            ):
                envelope.ticket._fail(
                    RuntimeGenerationChangedError(
                        f"request {envelope.operation!r} produced a result for generation "
                        f"{envelope.accepted_generation} but current generation is {self._generation}"
                    )
                )
            else:
                envelope.ticket._succeed(result)
        if terminal:
            self._exit_requested = self._backend_closed
            # Publish the terminal command event before ending the public event
            # stream.  This keeps stop/close auditable to live subscribers as
            # well as through the retained event history.
            self._close_event_subscriptions()

    def _invoke_participant(
        self,
        spec: AuthorityParticipantSpec,
        phase: str,
        invoke: Callable[[], T],
    ) -> T:
        self.assert_authority_thread()
        try:
            return invoke()
        except BaseException as error:
            wrapped = AuthorityParticipantExecutionError(spec.participant_id, phase, error)
            self._record_event(
                RuntimeEventKind.PARTICIPANT_FAILED,
                {
                    "participant_id": spec.participant_id,
                    "order": spec.order,
                    "phase": phase,
                    "error_type": bounded_type_name(error, fallback="UnknownError"),
                    "message": _bounded_exception_text(error),
                },
            )
            raise wrapped from error

    def _prepare_authority_participants(self) -> None:
        context = AuthorityPrepareContext(
            run_id=self._run_id,
            base_seed=self._base_seed,
            physics_dt_seconds=self._physics_dt,
        )
        for spec in self._authority_participants:
            # Once prepare has been entered the participant may own partial
            # resources, so failure cleanup must close it as well.
            self._prepared_participants.append(spec)
            self._invoke_participant(
                spec,
                "prepare",
                lambda spec=spec: spec.participant.prepare(context),
            )
            self._record_event(
                RuntimeEventKind.PARTICIPANT_PREPARED,
                {"participant_id": spec.participant_id, "order": spec.order},
            )

    def _start_participant_generation(
        self,
        *,
        seed: int,
        reason: AuthorityGenerationStartReason,
        world_state: WorldStateSnapshot,
        observation: ObservationSnapshot,
    ) -> None:
        if self._generation_participants:
            raise RuntimeInvariantError("authority participant generation is already active")
        context = AuthorityGenerationStarted(
            runtime=self.snapshot,
            seed=seed,
            reason=reason,
            world_state=world_state,
            observation=observation,
        )
        for spec in self._prepared_participants:
            # As with prepare, an entered generation hook participates in reverse
            # cleanup even when it fails partway through acquisition.
            self._generation_participants.append(spec)
            self._invoke_participant(
                spec,
                "generation_started",
                lambda spec=spec: spec.participant.generation_started(context),
            )
            self._record_event(
                RuntimeEventKind.PARTICIPANT_GENERATION_STARTED,
                {
                    "participant_id": spec.participant_id,
                    "order": spec.order,
                    "reason": reason.value,
                },
            )

    def _end_participant_generation(
        self,
        reason: AuthorityGenerationEndReason,
        *,
        cause: BaseException | None = None,
    ) -> None:
        if not self._generation_participants:
            return
        world_state, observation = self._latest_committed_snapshots()
        context = AuthorityGenerationEnding(
            runtime=self.snapshot,
            reason=reason,
            world_state=world_state,
            observation=observation,
            cause=cause,
        )
        participants = tuple(reversed(self._generation_participants))
        self._generation_participants.clear()
        errors: list[BaseException] = []
        for spec in participants:
            try:
                self._invoke_participant(
                    spec,
                    "generation_ending",
                    lambda spec=spec: spec.participant.generation_ending(context),
                )
            except BaseException as error:
                errors.append(error)
            else:
                self._record_event(
                    RuntimeEventKind.PARTICIPANT_GENERATION_ENDED,
                    {
                        "participant_id": spec.participant_id,
                        "order": spec.order,
                        "reason": reason.value,
                    },
                )
        if errors:
            raise errors[0]

    def _close_authority_participants(
        self,
        reason: AuthorityCloseReason,
        *,
        cause: BaseException | None = None,
    ) -> None:
        context = AuthorityParticipantClose(runtime=self.snapshot, reason=reason, cause=cause)
        errors: list[BaseException] = []
        for spec in reversed(self._prepared_participants):
            if spec.participant_id in self._closed_participant_ids:
                continue
            # Mark before entry so a failing closer is never called twice by the
            # secondary runtime-failure cleanup path.
            self._closed_participant_ids.add(spec.participant_id)
            try:
                self._invoke_participant(
                    spec,
                    "close",
                    lambda spec=spec: spec.participant.close(context),
                )
            except BaseException as error:
                errors.append(error)
            else:
                self._record_event(
                    RuntimeEventKind.PARTICIPANT_CLOSED,
                    {
                        "participant_id": spec.participant_id,
                        "order": spec.order,
                        "reason": reason.value,
                    },
                )
        if errors:
            raise errors[0]

    def _before_physics_participants(self, context: AuthorityTickStart) -> None:
        for spec in self._generation_participants:
            self._invoke_participant(
                spec,
                "before_physics",
                lambda spec=spec: spec.participant.before_physics(context),
            )

    def _after_commit_participants(self, context: AuthorityTickCommit) -> tuple[str, ...]:
        pause_requests: list[str] = []
        for spec in self._generation_participants:

            def invoke(spec: AuthorityParticipantSpec = spec) -> AuthorityPostCommitDirective | None:
                directive = spec.participant.after_commit(context)
                if directive is not None and not isinstance(directive, AuthorityPostCommitDirective):
                    raise RuntimeInvariantError(
                        f"authority participant {spec.participant_id!r} returned an invalid post-commit directive"
                    )
                return directive

            directive = self._invoke_participant(spec, "after_commit", invoke)
            if directive is AuthorityPostCommitDirective.PAUSE:
                pause_requests.append(spec.participant_id)
        return tuple(pause_requests)

    def _latest_committed_snapshots(self) -> tuple[WorldStateSnapshot, ObservationSnapshot]:
        snapshots = self._committed_ticks.latest_snapshots
        if snapshots is None:
            raise RuntimeInvariantError("runtime has no fully committed snapshot pair")
        world_state, observation = snapshots
        if type(world_state) is not WorldStateSnapshot or type(observation) is not ObservationSnapshot:
            raise RuntimeInvariantError("committed snapshot source contains invalid snapshot types")
        return cast(tuple[WorldStateSnapshot, ObservationSnapshot], snapshots)

    def _do_prepare(self) -> RuntimeSnapshot:
        self._require_state("prepare", RuntimeState.NEW)
        self._set_state(RuntimeState.PREPARING)
        generation = 1
        generation_seed = derive_generation_seed(self._base_seed, generation)
        self._seed_hook(self._base_seed, generation)
        self._backend_prepared = True
        tick = normalize_backend_tick(
            self._backend.prepare(self._plan, seed=generation_seed),
            BackendTick(0, 0.0),
        )
        if tick.step_index != 0:
            raise RuntimeInvariantError("backend prepare must not advance physics tick")
        self.observations.prepare(generation=generation, seed=generation_seed)
        self._prepare_authority_participants()
        self._set_clock(tick, generation=generation)
        self.world_state.begin_generation(generation)
        self.observations.begin_generation(generation)
        world_state, observation = self._commit_snapshots()
        self._start_participant_generation(
            seed=generation_seed,
            reason=AuthorityGenerationStartReason.INITIAL,
            world_state=world_state,
            observation=observation,
        )
        self._set_state(RuntimeState.READY)
        self._emit(RuntimeEventKind.PREPARED, {"seed": generation_seed})
        return self.snapshot

    def _do_start(self) -> RuntimeSnapshot:
        self._require_state("start", RuntimeState.READY)
        self._set_state(RuntimeState.STARTING)
        start = getattr(self._backend, "start", None)
        if start is not None:
            start()
        if self._start_paused:
            self._set_state(RuntimeState.PAUSED)
            self._emit(RuntimeEventKind.STARTED, {"start_paused": True})
            self._emit(RuntimeEventKind.PAUSED, {"reason": "render_state_apply"})
        else:
            self._set_state(RuntimeState.RUNNING)
            self._emit(RuntimeEventKind.STARTED, {})
        return self.snapshot

    def _do_pause(self) -> RuntimeSnapshot:
        if self.state is RuntimeState.PAUSED:
            return self.snapshot
        self._require_state("pause", RuntimeState.RUNNING)
        self._set_state(RuntimeState.PAUSING)
        self._set_state(RuntimeState.PAUSED)
        self._emit(RuntimeEventKind.PAUSED, {})
        return self.snapshot

    def _do_resume(self) -> RuntimeSnapshot:
        self._require_state("resume", RuntimeState.PAUSED)
        self._set_state(RuntimeState.RESUMING)
        self._set_state(RuntimeState.RUNNING)
        self._emit(RuntimeEventKind.RESUMED, {})
        return self.snapshot

    def _do_single_step(self) -> RuntimeSnapshot:
        self._require_state("single_step", RuntimeState.PAUSED)
        if self._physics_holds:
            raise InvalidRuntimeStateError(
                operation="single_step.physics_hold", current_state=self.state.value, allowed_states=()
            )
        self._set_state(RuntimeState.SINGLE_STEPPING)
        self._do_step()
        self._set_state(RuntimeState.PAUSED)
        return self.snapshot

    def _do_reset(self) -> RuntimeSnapshot:
        self._require_state("reset", RuntimeState.READY, RuntimeState.RUNNING, RuntimeState.PAUSED)
        previous = self.state
        self._physics_holds.clear()
        self._set_state(RuntimeState.RESETTING)
        self._emit(RuntimeEventKind.BEFORE_RESET, {"previous_generation": self._generation})
        self._reject_pending_mutations_for_generation_change()
        self._end_participant_generation(AuthorityGenerationEndReason.RESET)
        next_generation = self._generation + 1
        generation_seed = derive_generation_seed(self._base_seed, next_generation)
        self._seed_hook(self._base_seed, next_generation)
        tick = normalize_backend_tick(
            self._backend.reset(seed=generation_seed),
            BackendTick(0, 0.0),
        )
        if tick.step_index != 0 or tick.sim_time_seconds != 0.0:
            raise RuntimeInvariantError("backend reset must return generation tick zero")
        self._set_clock(tick, generation=next_generation)
        self.world_state.begin_generation(next_generation)
        self.observations.begin_generation(next_generation)
        self.observations.reset(generation=next_generation, seed=generation_seed)
        world_state, observation = self._commit_snapshots()
        self._start_participant_generation(
            seed=generation_seed,
            reason=AuthorityGenerationStartReason.RESET,
            world_state=world_state,
            observation=observation,
        )
        self._emit(RuntimeEventKind.AFTER_RESET, {"generation": next_generation})
        self._emit(RuntimeEventKind.RESET, {"seed": generation_seed})
        self._set_state(previous)
        return self.snapshot

    def _do_step(self) -> RuntimeSnapshot:
        self.assert_authority_thread()
        self._emit(RuntimeEventKind.BEFORE_STEP, {})
        self._apply_pending_mutations()
        if self.state is RuntimeState.FAILED:
            raise RuntimeFailedError("runtime failed while applying tick mutations")
        step_mode = AuthorityStepMode.AUTOMATIC if self.state is RuntimeState.RUNNING else AuthorityStepMode.SINGLE_STEP
        world_state_before, observation_before = self._latest_committed_snapshots()
        tick_start = AuthorityTickStart(
            runtime=self.snapshot,
            next_tick=self._tick + 1,
            nominal_dt_seconds=self._physics_dt,
            mode=step_mode,
            world_state=world_state_before,
            observation=observation_before,
        )
        self._before_physics_participants(tick_start)
        previous_tick = self._tick
        previous_sim_time = self._sim_time
        tick = normalize_backend_tick(
            self._backend.step(),
            BackendTick(previous_tick + 1, previous_sim_time + self._physics_dt),
        )
        if tick.step_index != previous_tick + 1:
            raise RuntimeInvariantError(
                f"backend step index must advance exactly once: {previous_tick} -> {tick.step_index}"
            )
        if tick.sim_time_seconds <= previous_sim_time:
            raise RuntimeInvariantError("backend simulation time must increase on every step")
        self._set_clock(tick)
        world_state, observation = self._commit_snapshots()
        pause_requests = self._after_commit_participants(
            AuthorityTickCommit(
                start=tick_start,
                runtime=self.snapshot,
                world_state=world_state,
                observation=observation,
            )
        )
        self._emit(RuntimeEventKind.AFTER_STEP, {})
        self._emit(RuntimeEventKind.STEP_COMPLETED, {"observation_count": len(observation.values)})
        if pause_requests and self.state is RuntimeState.RUNNING:
            self._set_state(RuntimeState.PAUSING)
            self._set_state(RuntimeState.PAUSED)
            self._emit(
                RuntimeEventKind.PAUSED,
                {"reason": "authority_participant", "participant_ids": pause_requests},
            )
        return self.snapshot

    def _commit_render_frame(self, tick: BackendTick) -> RuntimeSnapshot:
        """Commit already-applied visual state on a replay clock, without physics."""

        self._require_state("render.state.apply", RuntimeState.PAUSED)
        self.assert_authority_thread()
        if tick.step_index <= self._tick:
            raise RuntimeInvariantError(f"render-frame tick must advance strictly: {self._tick} -> {tick.step_index}")
        if tick.sim_time_seconds <= self._sim_time:
            raise RuntimeInvariantError("render-frame simulation time must increase on every commit")
        world_state_before, observation_before = self._latest_committed_snapshots()
        tick_start = AuthorityTickStart(
            runtime=self.snapshot,
            next_tick=tick.step_index,
            nominal_dt_seconds=tick.sim_time_seconds - self._sim_time,
            mode=AuthorityStepMode.RENDER_FRAME,
            world_state=world_state_before,
            observation=observation_before,
        )
        self._set_clock(tick)
        world_state, observation = self._commit_snapshots(render_frame=True)
        self._after_commit_participants(
            AuthorityTickCommit(
                start=tick_start,
                runtime=self.snapshot,
                world_state=world_state,
                observation=observation,
            )
        )
        return self.snapshot

    def _commit_snapshots(
        self,
        *,
        render_frame: bool = False,
    ) -> tuple[WorldStateSnapshot, ObservationSnapshot]:
        """Commit WorldState then Observation with one captured tick envelope."""

        captured_ns = time.monotonic_ns()
        world_snapshot = self.world_state.commit(
            generation=self._generation,
            sim_tick=self._tick,
            sim_time_s=self._sim_time,
            values=self._read_world_state_values(),
            captured_monotonic_ns=captured_ns,
        )
        self._record_event(
            RuntimeEventKind.WORLD_STATE_COMMITTED,
            {"sequence": world_snapshot.sequence, "field_count": len(world_snapshot.values)},
        )
        collected = self.observations.collect(
            tick=self._tick,
            sim_time_seconds=self._sim_time,
            generation=self._generation,
            read=self._read_observation,
            captured_monotonic_ns=captured_ns,
        )
        required_failures = []
        for failure in collected.failures:
            self._emit(
                RuntimeEventKind.PROVIDER_FAILED,
                {
                    "provider_key": failure.key.value,
                    "required": failure.required,
                    "failure_policy": failure.failure_policy.value,
                    "code": failure.code,
                    "message": failure.message,
                },
            )
            if failure.failure_policy is ProviderFailurePolicy.FAIL_RUNTIME:
                required_failures.append(failure)
        if required_failures:
            names = ", ".join(failure.key.value for failure in required_failures)
            raise RequiredObservationError(f"required observation provider failed: {names}")
        committed = CommittedTickEnvelope(
            run_id=self._run_id,
            generation=self._generation,
            sim_tick=self._tick,
            sim_time_s=self._sim_time,
            observation_sequence=collected.snapshot.sequence,
            captured_monotonic_ns=captured_ns,
        )
        snapshots = world_snapshot, collected.snapshot
        self._committed_ticks.publish(committed, snapshots, allow_tick_gap=render_frame)
        self._record_event(
            RuntimeEventKind.OBSERVATION_COMMITTED,
            {"sequence": collected.snapshot.sequence, "field_count": len(collected.snapshot.values)},
        )
        return snapshots

    def _read_world_state_values(self) -> Mapping[str, WorldStateValue]:
        values: dict[str, WorldStateValue] = {
            "runtime.sim_tick": WorldStateValue(
                WorldStateFieldSchema(
                    path="runtime.sim_tick",
                    dtype="int64",
                    shape=(),
                    unit="dimensionless",
                    frame="none",
                    provider="fastsim.runtime",
                    provider_version="1",
                ),
                self._tick,
            ),
            "runtime.sim_time_s": WorldStateValue(
                WorldStateFieldSchema(
                    path="runtime.sim_time_s",
                    dtype="float64",
                    shape=(),
                    unit="s",
                    frame="none",
                    provider="fastsim.runtime",
                    provider_version="1",
                ),
                float(self._sim_time),
            ),
        }
        read = getattr(self._backend, "read_world_state", None)
        if read is None:
            return values
        backend_values = read()
        if not isinstance(backend_values, Mapping):
            raise RuntimeInvariantError("backend read_world_state must return a mapping")
        for path, value in backend_values.items():
            if not isinstance(path, str) or not isinstance(value, WorldStateValue):
                raise RuntimeInvariantError(
                    "backend world-state mapping requires string paths and WorldStateValue values"
                )
            if path in values:
                raise RuntimeInvariantError(f"backend world-state path conflicts with runtime field: {path}")
            values[path] = value
        return values

    def _read_observation(self, entity_id: str, provider_key: str) -> object:
        self.assert_authority_thread()
        return self._backend.read_observation(entity_id, provider_key)

    def _do_stop(self, *, close: bool) -> RuntimeSnapshot:
        if self.state in {RuntimeState.CLOSED, RuntimeState.STOPPED}:
            return self.snapshot
        self._set_state(RuntimeState.STOPPING)
        self._physics_holds.clear()
        self._fail_pending_mutations(RuntimeFailedError("runtime stopped before mutation execution"))
        generation_reason = AuthorityGenerationEndReason.CLOSE if close else AuthorityGenerationEndReason.STOP
        close_reason = AuthorityCloseReason.CLOSE if close else AuthorityCloseReason.STOP
        self._close_resources_once(
            generation_reason=generation_reason,
            close_reason=close_reason,
        )
        terminal_state = RuntimeState.CLOSED if close else RuntimeState.STOPPED
        self._set_state(terminal_state)
        self._emit(RuntimeEventKind.CLOSED if close else RuntimeEventKind.STOPPED, {})
        return self.snapshot

    def _close_resources_once(
        self,
        *,
        generation_reason: AuthorityGenerationEndReason,
        close_reason: AuthorityCloseReason,
        cause: BaseException | None = None,
    ) -> None:
        self.assert_authority_thread()
        self._cleanup_sequence += 1
        self._cleanup_complete = False
        errors: list[BaseException] = []
        terminal_failures: list[tuple[str, BaseException]] = []
        try:
            self._end_participant_generation(generation_reason, cause=cause)
        except BaseException as error:
            errors.append(error)
            terminal_failures.append(("participant.generation_ending", error))
        close_cause = cause if cause is not None else (errors[0] if errors else None)
        try:
            self._close_authority_participants(close_reason, cause=close_cause)
        except BaseException as error:
            errors.append(error)
            terminal_failures.append(("participant.close", error))
        for stage, closer in (
            ("observations.close", self.observations.close),
            ("world_state.close", self.world_state.close),
        ):
            try:
                closer()
            except BaseException as error:
                errors.append(error)
                terminal_failures.append((stage, error))
        stop_error: BaseException | None = None
        if self._backend_prepared and not self._backend_stopped:
            stop = getattr(self._backend, "stop", None)
            if stop is None:
                self._backend_stopped = True
            else:
                try:
                    stop()
                except BaseException as error:
                    errors.append(error)
                    stop_error = error
                else:
                    self._backend_stopped = True
        try:
            self._close_backend_once()
        except BaseException as error:
            errors.append(error)
        if stop_error is not None and self._backend_closed:
            terminal_failures.append(("backend.stop", stop_error))
        for stage, terminal_error in terminal_failures:
            self._latch_terminal_cleanup_failure(stage, terminal_error)
        if not errors and self._cleanup_terminal_failure is None:
            self._cleanup_complete = True
            return
        if not errors and self._cleanup_terminal_failure is not None:
            errors.append(self._cleanup_terminal_failure)
        if errors:
            # Preserve typed participant failures for callers.  Untyped backend
            # and provider cleanup errors are still wrapped by RuntimeTicket at
            # the public request boundary.
            first = errors[0]
            if isinstance(first, AuthorityParticipantExecutionError):
                raise first
            raise RuntimeError(f"runtime cleanup failed: {_bounded_exception_text(first)}") from first

    def _latch_terminal_cleanup_failure(self, stage: str, error: BaseException) -> None:
        """Remember an at-most-once cleanup failure that cannot be retried safely."""

        if self._cleanup_terminal_failure is None:
            self._cleanup_terminal_failure = error
        elif self._cleanup_terminal_failure is not error:
            note = (
                f"additional terminal cleanup failure at {stage}: "
                f"{bounded_type_name(error, fallback='UnknownError')}: {_bounded_exception_text(error)}"
            )
            with suppress(BaseException):
                self._cleanup_terminal_failure.add_note(note)
        self._record_event(
            RuntimeEventKind.FAILED,
            {
                "operation": "cleanup.non_retryable",
                "stage": stage,
                "error_type": bounded_type_name(error, fallback="UnknownError"),
                "message": _bounded_exception_text(error),
            },
        )

    def _close_backend_once(self) -> None:
        if self._backend_closed:
            return
        if self._backend_prepared:
            self._backend.close()
        self._backend_closed = True

    def _fail(
        self,
        error: BaseException,
        operation: str,
        *,
        close_event_subscriptions: bool = True,
        cleanup_already_attempted: bool = False,
    ) -> None:
        newly_failed = False
        with self._state_lock:
            if self._state is RuntimeState.CLOSED:
                self._exit_requested = True
                return
            if self._state is not RuntimeState.FAILED:
                previous = self._state
                self._state = RuntimeState.FAILED
                self._failure = error
                self._failure_operation = operation
                newly_failed = True
        if newly_failed:
            self._record_event(
                RuntimeEventKind.STATE_CHANGED,
                {"previous": previous.value, "current": RuntimeState.FAILED.value},
            )
        self._record_event(
            RuntimeEventKind.FAILED,
            {
                "operation": operation,
                "error_type": bounded_type_name(error, fallback="UnknownError"),
                "message": _bounded_exception_text(error),
            },
        )
        self._fail_pending()
        if not cleanup_already_attempted:
            try:
                self._close_resources_once(
                    generation_reason=AuthorityGenerationEndReason.FAILURE,
                    close_reason=AuthorityCloseReason.FAILURE,
                    cause=self.failure,
                )
            except BaseException as close_error:
                self._record_event(
                    RuntimeEventKind.FAILED,
                    {
                        "operation": "backend.close",
                        "error_type": bounded_type_name(close_error, fallback="UnknownError"),
                        "message": _bounded_exception_text(close_error),
                    },
                )
        self._settle_pending_terminal_after_failure()
        if close_event_subscriptions:
            self._close_event_subscriptions()
        if self._backend_closed:
            self._cleanup_retry_ready.clear()
            self._exit_requested = True
        else:
            self._exit_requested = False
            self._cleanup_retry_ready.set()

    def _fail_pending(self) -> None:
        error = RuntimeFailedError(f"runtime terminated in state {self.state.value}")
        self._fail_pending_mutations(error)
        with self._pause_lock:
            if self._pause_barrier is not None and not self._pause_barrier.ticket.done:
                self._pause_barrier.ticket._fail(error)
        while self._deferred_mailbox:
            self._deferred_mailbox.popleft().ticket._fail(error)
        # A BLOCK_WITH_TIMEOUT producer may hold admission while waiting for a
        # mailbox slot. Free that slot before taking admission, then drain once
        # more under the lock to include its in-flight publication.
        self._drain_failed_mailbox(error)
        with self._submission_lock:
            self._drain_failed_mailbox(error)

    def _drain_failed_mailbox(self, error: BaseException) -> None:
        while True:
            try:
                envelope = self._mailbox.get_nowait()
            except queue.Empty:
                break
            envelope.accepted.wait()
            envelope.ticket._fail(error)

    def _apply_pending_mutations(self) -> None:
        applied = 0
        while self._pending_mutations and applied < self._options.mailbox_batch_limit:
            envelope = self._pending_mutations.popleft()
            self._execute_envelope(envelope, terminal=False)
            applied += 1
            if self.state is RuntimeState.FAILED:
                return

    def _reject_pending_mutations_for_generation_change(self) -> None:
        while self._pending_mutations:
            envelope = self._pending_mutations.popleft()
            envelope.ticket._fail(
                RuntimeGenerationChangedError(
                    f"mutation {envelope.operation!r} did not execute before reset generation barrier"
                )
            )

    def _fail_pending_mutations(self, error: BaseException) -> None:
        while self._pending_mutations:
            self._pending_mutations.popleft().ticket._fail(error)

    def _require_state(self, operation: str, *allowed: RuntimeState) -> None:
        state = self.state
        if state not in allowed:
            raise InvalidRuntimeStateError(
                operation=operation,
                current_state=state.value,
                allowed_states=tuple(item.value for item in allowed),
            )

    def _set_clock(self, tick: BackendTick, *, generation: int | None = None) -> None:
        with self._state_lock:
            if generation is not None:
                self._generation = generation
            self._tick = tick.step_index
            self._sim_time = tick.sim_time_seconds
            self._publication_clock = RuntimePublicationClock(self._generation, self._tick, self._sim_time)

    def _set_state(self, state: RuntimeState) -> None:
        with self._state_lock:
            previous = self._state
            self._state = state
        self._emit(
            RuntimeEventKind.STATE_CHANGED,
            {"previous": previous.value, "current": state.value},
        )

    def _emit(self, kind: RuntimeEventKind, details: Mapping[str, Any]) -> RuntimeEvent:
        event = self._record_event(kind, details)
        with self._event_lock:
            callbacks = tuple(
                callback for callback in self._callbacks if callback.event_kind is None or callback.event_kind is kind
            )
        for registered in callbacks:
            started = time.monotonic()
            try:
                registered.callback(event)
            except BaseException as error:
                self._record_event(
                    RuntimeEventKind.CALLBACK_FAILED,
                    {
                        "callback": registered.name,
                        "event": kind.value,
                        "policy": registered.failure_policy.value,
                        "error_type": bounded_type_name(error, fallback="UnknownError"),
                        "message": _bounded_exception_text(error),
                    },
                )
                if registered.failure_policy is CallbackFailurePolicy.FAIL_RUNTIME:
                    raise CallbackExecutionError(registered.name, error) from error
            finally:
                duration = time.monotonic() - started
                budget = self._options.callback_budget_seconds
                if budget is not None and duration > budget:
                    self._record_event(
                        RuntimeEventKind.CALLBACK_SLOW,
                        {
                            "callback": registered.name,
                            "event": kind.value,
                            "duration_seconds": duration,
                            "budget_seconds": budget,
                        },
                    )
        return event

    def _record_event(self, kind: RuntimeEventKind, details: Mapping[str, Any]) -> RuntimeEvent:
        with self._event_lock:
            self._event_sequence += 1
            snapshot = self.snapshot
            live_subscriptions = {subscription for subscription in self._event_subscriptions if not subscription.closed}
            self._event_subscriptions = live_subscriptions
            event = RuntimeEvent(
                sequence=self._event_sequence,
                run_id=self._run_id,
                kind=kind,
                state=snapshot.state,
                tick=snapshot.tick,
                sim_time_seconds=snapshot.sim_time_seconds,
                wall_time_seconds=snapshot.wall_time_seconds,
                generation=snapshot.generation,
                details=details,
                committed=self._committed_ticks.latest,
                published_monotonic_ns=time.monotonic_ns(),
                record_sequence=(
                    None if self._record_sequence_allocator is None else self._record_sequence_allocator()
                ),
            )
            if len(self._events) == self._events.maxlen:
                evicted = self._events[0]
                self._event_history_evicted = True
                if evicted.record_sequence is not None:
                    self._event_history_evicted_record_sequence = max(
                        self._event_history_evicted_record_sequence,
                        evicted.record_sequence,
                    )
            self._events.append(event)
            # Allocation, history and live delivery are one ordered boundary.
            # The subscription only acquires its own condition here; it never
            # calls a user callback or re-enters the kernel while holding it.
            for subscription in live_subscriptions:
                subscription._publish(event)
        return event

    def _record_command_event(
        self,
        kind: RuntimeEventKind,
        ticket: RuntimeTicket[Any],
    ) -> RuntimeEvent:
        return self._record_event(
            kind,
            {
                "ticket_id": ticket.ticket_id,
                "operation": ticket.operation,
                "generation": ticket.generation,
                "submission_sequence": ticket.submission_sequence,
                "execution_sequence": ticket.execution_sequence,
                "state": ticket.state.value,
            },
        )

    def _on_ticket_terminal(self, ticket: RuntimeTicket[Any]) -> None:
        self._record_command_event(RuntimeEventKind.COMMAND_TERMINATED, ticket)

    def _close_after_terminal(self) -> None:
        self._require_cleanup_complete_before_close()
        with self._state_lock:
            previous = self._state
            if previous is RuntimeState.CLOSED:
                return
            self._state = RuntimeState.CLOSED
        self._record_event(
            RuntimeEventKind.STATE_CHANGED,
            {"previous": previous.value, "current": RuntimeState.CLOSED.value},
        )
        self._record_event(RuntimeEventKind.CLOSED, {})
        self.observations.close()
        self.world_state.close()
        self._close_event_subscriptions()

    def _close_event_subscriptions(self) -> None:
        with self._event_lock:
            self._event_stream_closed = True
            subscriptions = tuple(self._event_subscriptions)
            self._event_subscriptions.clear()
        for subscription in subscriptions:
            subscription.close()

    def __enter__(self) -> RuntimeKernel:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
