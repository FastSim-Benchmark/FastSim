"""Bounded, source-neutral ControlChunk execution state machine.

``ControlChunkExecutor`` coordinates public service requests on its own thread, but all
session, chunk, lease, and liveness mutations are linearized by private Runtime
authority commands.  Physics-time work is driven by ``ControlAuthorityDriver``
from :mod:`fastsim.control.authority`.
"""

from __future__ import annotations

import math
import queue
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Future, InvalidStateError
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from itertools import pairwise
from types import MappingProxyType
from typing import Protocol, TypeVar, cast

from fastsim.runtime import (
    AuthorityCommand,
    AuthorityGenerationEnding,
    AuthorityGenerationEndReason,
    AuthorityGenerationStarted,
    AuthorityParticipantClose,
    AuthorityPrepareContext,
    AuthorityTickCommit,
    AuthorityTickStart,
    InvalidRuntimeStateError,
    MailboxFullError,
    ObservationSnapshot,
    RuntimeBackend,
    RuntimeFailedError,
    RuntimePublicationClock,
    RuntimeSnapshot,
    RuntimeState,
    RuntimeTicket,
    WorldStateSnapshot,
)

from .audit import ControlAuditHub
from .codec import validate_chunk_limits
from .contracts import (
    ActuatorResource,
    AppliedControlFrame,
    AppliedTrackCommand,
    AuthorityActuationPort,
    ChunkResult,
    ChunkStartMode,
    ChunkStatus,
    CompletionPolicy,
    ControlCapabilityProvider,
    ControlChunk,
    ControlCompletionBoundaryReceipt,
    ControlContext,
    ControlEvent,
    ControlEventKind,
    ControlLease,
    ControlLimits,
    ControlObservationRef,
    IdlePolicyKind,
    InterpolationMode,
    LatePolicy,
    LeaseStatus,
    PreemptionPolicy,
    ResourceSet,
    SessionPolicy,
    TerminalPolicy,
    TrackResult,
    WorldChangePolicy,
    WorldDependencyProvider,
)
from .controllers import (
    ControllerOwnershipContext,
    ControllerRegistry,
    ControllerReleaseContext,
    ControllerResetContext,
    ControllerResetReason,
)
from .errors import (
    ChunkExpiredError,
    ControlAuditOverflowError,
    ControlBackendError,
    ControlError,
    ControlGenerationError,
    ControlLeaseError,
    ControllerLifecycleError,
    ControlQueueFullError,
    ControlRunCompletingError,
    ControlRuntimeClosedError,
    ControlSessionError,
    ControlValidationError,
    UnsupportedControlError,
    WorldDependencyError,
    _bounded_exception_text,
    _bounded_exception_type_name,
    _portable_control_error,
)
from .scheduling import BoundChunkSchedule, CompiledChunkSchedule, ScheduleRatePolicy, compile_chunk_schedule
from .service import ChunkAdmission, ExecutorSessionHandle
from .targets import (
    ControlTargetCapability,
    ControlTargetCatalogProvider,
    describe_control_target,
    normalize_control_target_track,
)
from .tickets import ChunkCompletionSink, ChunkTicket, ControlOperationTicket, ControlRequest

T = TypeVar("T")

_EXPECTED_CONTROL_REJECTIONS = (
    ControlValidationError,
    ControlQueueFullError,
    ControlSessionError,
    ControlGenerationError,
    ControlLeaseError,
    WorldDependencyError,
    ChunkExpiredError,
    ControlRuntimeClosedError,
    ControlRunCompletingError,
)

_RUN_COMPLETING = "RUN_COMPLETING"
_COMPLETION_REASON = "control.run_completing"


class _ExpectedControlRejection(Exception):
    """Marks a pre-mutation public rejection safe to contain inside Runtime."""

    def __init__(self, error: BaseException) -> None:
        super().__init__(_bounded_exception_text(error)[0])
        self.error = error


@dataclass(frozen=True, slots=True)
class ArbitrationWaiterSnapshot:
    """Immutable evidence for one accepted chunk waiting on arbitration."""

    chunk_id: str
    session_id: str
    accepted_sequence: int
    accepted_tick: int
    wait_ticks: int
    waiting_reason: str
    resources: tuple[str, ...]
    precedence_tier: int
    priority: int


@dataclass(frozen=True, slots=True)
class ArbitrationSnapshot:
    """Read-only bounded-queue and starvation evidence at one authority tick."""

    sim_tick: int
    queue_capacity: int
    queued_count: int
    active_count: int
    remaining_capacity: int
    starvation_threshold_ticks: int
    starvation_count: int
    waiters: tuple[ArbitrationWaiterSnapshot, ...]


class AuthoritySubmitter(Protocol):
    """Composition-root-only adapter for ``RuntimeKernel.submit_authority``."""

    def __call__(
        self,
        command: AuthorityCommand,
        *,
        submit_timeout: float | None = None,
        execute_deadline_seconds: float | None = None,
    ) -> RuntimeTicket[object]: ...


@dataclass(frozen=True, slots=True)
class ControlChunkExecutorOptions:
    ingress_capacity: int = 256
    chunk_capacity: int = 256
    session_capacity: int = 64
    retained_ticket_capacity: int = 1024
    lease_history_capacity: int = 1024
    event_history_capacity: int = 4096
    completion_capacity: int = 1024
    observation_history_capacity: int = 4096
    liveness_poll_seconds: float = 0.01
    controller_done_max_settle_ticks: int = 120
    rate_policy: ScheduleRatePolicy = ScheduleRatePolicy.ACCUMULATE

    def __post_init__(self) -> None:
        counts = (
            self.ingress_capacity,
            self.chunk_capacity,
            self.session_capacity,
            self.retained_ticket_capacity,
            self.lease_history_capacity,
            self.event_history_capacity,
            self.completion_capacity,
            self.observation_history_capacity,
            self.controller_done_max_settle_ticks,
        )
        if any(not isinstance(value, int) or isinstance(value, bool) or value <= 0 for value in counts):
            raise ControlValidationError("ControlChunkExecutor capacities must be positive integers")
        if (
            not isinstance(self.liveness_poll_seconds, (int, float))
            or isinstance(self.liveness_poll_seconds, bool)
            or not math.isfinite(float(self.liveness_poll_seconds))
            or float(self.liveness_poll_seconds) <= 0.0
        ):
            raise ControlValidationError("liveness_poll_seconds must be finite and positive")
        try:
            policy = (
                self.rate_policy
                if isinstance(self.rate_policy, ScheduleRatePolicy)
                else ScheduleRatePolicy(self.rate_policy)
            )
        except (TypeError, ValueError) as error:
            raise ControlValidationError("ControlChunkExecutor rate_policy is invalid") from error
        object.__setattr__(self, "rate_policy", policy)
        object.__setattr__(self, "liveness_poll_seconds", float(self.liveness_poll_seconds))


@dataclass(slots=True)
class _CoordinationEnvelope:
    operation: str
    execute: Callable[[], object]
    future: Future[object]
    abandon: Callable[[BaseException], None] | None = None


@dataclass(slots=True)
class _SessionCapability:
    issuer: object
    identity: tuple[str, str, int, str]
    outcome: ControlOperationTicket[None] | None = None
    failure: ControlError | None = None
    completed: bool = False
    outcome_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


@dataclass(slots=True)
class _SessionState:
    handle: ExecutorSessionHandle
    policy: SessionPolicy
    opened_monotonic_ns: int
    heartbeat_monotonic_ns: int
    closed: bool = False


@dataclass(slots=True)
class _ChunkState:
    chunk: ControlChunk
    ticket: ChunkTicket
    schedule: CompiledChunkSchedule
    accepted_sequence: int
    accepted_tick: int
    session: _SessionState
    command_rate_hz: Mapping[ActuatorResource, float] = field(default_factory=dict)
    planning_submission_authorized: bool = False
    motion_contract: str | None = None
    bound: BoundChunkSchedule | None = None
    start_sim_time_s: float | None = None
    lease: ControlLease | None = None
    started_tick: int | None = None
    applied_batches: int = 0
    applied_frames: int = 0
    per_track_frames: dict[str, int] = field(default_factory=dict)
    per_track_batches: dict[str, int] = field(default_factory=dict)
    per_track_final_index: dict[str, int | None] = field(default_factory=dict)
    last_commands: dict[str, AppliedTrackCommand] = field(default_factory=dict)
    continue_until_sim_time_s: float | None = None
    controller_settle_deadline_tick: int | None = None
    controllers_acquired: bool = False
    termination: tuple[ChunkStatus, str, Mapping[str, object]] | None = None

    def __post_init__(self) -> None:
        for track in self.chunk.tracks:
            self.per_track_frames[track.track_id] = 0
            self.per_track_batches[track.track_id] = 0
            self.per_track_final_index[track.track_id] = None


@dataclass(frozen=True, slots=True)
class _PendingApplication:
    state: _ChunkState
    applied_track_ids: tuple[str, ...]
    new_frame_indices: tuple[tuple[str, int], ...]
    elapsed_s: float


@dataclass(frozen=True, slots=True)
class _PendingTerminal:
    state: _ChunkState
    status: ChunkStatus
    reason_code: str
    diagnostics: Mapping[str, object]


@dataclass(slots=True)
class _AuthorityWatch:
    runtime_ticket: RuntimeTicket[object]
    outcome: ControlOperationTicket[object]
    chunk: ControlChunk | None = None
    ticket: ChunkTicket | None = None
    closing_session: ExecutorSessionHandle | None = None


@dataclass(slots=True)
class _AbandonedSessionReclaim:
    handle: ExecutorSessionHandle
    runtime_ticket: RuntimeTicket[object] | None = None


class ControlChunkExecutor(ChunkCompletionSink):
    """One instance-scoped scheduler shared by every control-source shape."""

    def __init__(
        self,
        run_id: str,
        *,
        controller_registry: ControllerRegistry,
        dependency_provider: WorldDependencyProvider,
        plan_digest: str | None = None,
        capability_provider: ControlCapabilityProvider | None = None,
        authority_submitter: AuthoritySubmitter | None = None,
        audit_hub: ControlAuditHub | None = None,
        limits: ControlLimits | None = None,
        options: ControlChunkExecutorOptions | None = None,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        if not isinstance(run_id, str) or not run_id:
            raise ControlValidationError("ControlChunkExecutor requires a non-empty run_id")
        if not isinstance(controller_registry, ControllerRegistry):
            raise TypeError("ControlChunkExecutor requires ControllerRegistry")
        if not isinstance(dependency_provider, WorldDependencyProvider):
            raise TypeError("ControlChunkExecutor requires WorldDependencyProvider")
        if plan_digest is not None and (
            type(plan_digest) is not str or re.fullmatch(r"[0-9a-f]{64}", plan_digest) is None
        ):
            raise ControlValidationError("ControlChunkExecutor plan_digest must be a lowercase SHA-256 string")
        if capability_provider is not None and not isinstance(capability_provider, ControlCapabilityProvider):
            raise TypeError("capability_provider does not implement ControlCapabilityProvider")
        if audit_hub is not None and not isinstance(audit_hub, ControlAuditHub):
            raise TypeError("audit_hub must be ControlAuditHub or None")
        if not callable(monotonic_ns):
            raise TypeError("monotonic_ns must be callable")
        self._run_id = run_id
        self._plan_digest = plan_digest
        self._controllers = controller_registry
        self._dependency_provider = dependency_provider
        self._capability_provider = capability_provider
        self._limits = limits or ControlLimits()
        self._options = options or ControlChunkExecutorOptions()
        self._monotonic_ns = monotonic_ns
        self._submitter = authority_submitter
        self._audit_hub = audit_hub
        self._audit_clock_provider: Callable[[], RuntimePublicationClock] | None = None

        self._ingress: queue.Queue[_CoordinationEnvelope] = queue.Queue(self._options.ingress_capacity)
        self._completions: queue.Queue[ChunkTicket] = queue.Queue(self._options.completion_capacity)
        self._completion_overflow: dict[int, ChunkTicket] = {}
        self._completion_lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._started = False
        self._closed = False
        self._close_failure: BaseException | None = None
        self._close_succeeded = False
        self._ingress_closed = False
        self._lifecycle_lock = threading.Lock()
        self._completion_gate_lock = threading.Lock()
        self._completion_requested = threading.Event()
        self._completion_request: ControlRequest[
            ControlOperationTicket[ControlCompletionBoundaryReceipt]
        ] | None = None
        self._completion_operation: ControlOperationTicket[ControlCompletionBoundaryReceipt] | None = None
        self._completion_receipt: ControlCompletionBoundaryReceipt | None = None
        self._completion_failure: ControlError | None = None
        self._completion_boundary_attempted = False
        self._coordination_thread: threading.Thread | None = None
        self._authority_watches: list[_AuthorityWatch] = []
        self._abandoned_session_reclaims: dict[str, _AbandonedSessionReclaim] = {}
        self._liveness_ticket: RuntimeTicket[object] | None = None

        self._state_lock = threading.RLock()
        self._authority_thread_id: int | None = None
        self._physics_dt_seconds: float | None = None
        self._actuation: AuthorityActuationPort | None = None
        self._latest_context: ControlContext | None = None
        self._runtime_snapshot: RuntimeSnapshot | None = None
        self._authority_terminated = False
        self._sessions: dict[str, _SessionState] = {}
        self._session_issuer = object()
        self._session_cleanup_depth = 0
        self._terminal_session_cleanup_pending = False
        self._session_cleanup_publications: list[tuple[ControlOperationTicket[None], ControlError | None]] = []
        self._tickets: dict[tuple[str, str], ChunkTicket] = {}
        self._ticket_order: deque[tuple[str, str]] = deque()
        self._queued: list[_ChunkState] = []
        self._native_pause_selected: tuple[str, str] | None = None
        self._active: dict[tuple[str, str], _ChunkState] = {}
        self._resource_owners: dict[object, tuple[str, str]] = {}
        self._leases: dict[str, ControlLease] = {}
        self._lease_order: deque[str] = deque()
        self._pending_applications: list[_PendingApplication] = []
        self._pending_terminals: list[_PendingTerminal] = []
        # Producer-rate gate timestamps; synthesized interpolation/hold batches do not advance them.
        self._last_command_sim_time_s: dict[ActuatorResource, float] = {}
        self._session_close_waiters: dict[str, list[ControlOperationTicket[None]]] = {}
        self._observation_refs: dict[str, ControlObservationRef] = {}
        self._observation_ref_order: deque[str] = deque()
        self._event_history: deque[ControlEvent] = deque(maxlen=self._options.event_history_capacity)
        self._session_sequence = 0
        self._acceptance_sequence = 0
        self._lease_sequence = 0
        self._lease_event_sequence = 0
        self._event_sequence = 0
        self._controllers_closed = False

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def completion_sink(self) -> ChunkCompletionSink:
        return self

    @property
    def audit_hub(self) -> ControlAuditHub:
        """Return the lazy history-free audit publisher used by scoped services."""

        with self._lifecycle_lock:
            if self._audit_hub is None:
                self._audit_hub = ControlAuditHub(
                    monotonic_ns=self._monotonic_ns, publication_clock_provider=self._audit_clock_provider
                )
                if self._closed:
                    self._audit_hub.close()
            return self._audit_hub

    def bind_audit_clock_provider(self, provider: Callable[[], RuntimePublicationClock]) -> None:
        """Wire the authority's lock-free publication clock before startup."""
        with self._lifecycle_lock:
            if self._audit_clock_provider is not None:
                raise ControlValidationError("audit clock provider already bound")
            if self._audit_hub is not None:
                self._audit_hub.bind_publication_clock_provider(provider)
            self._audit_clock_provider = provider

    def describe_control_target(self, resource: ActuatorResource) -> ControlTargetCapability:
        """Describe one admission capability without exposing executor authority."""

        if not isinstance(resource, ActuatorResource):
            raise TypeError("control target lookup requires ActuatorResource")
        provider = self._capability_provider
        if provider is None:
            raise UnsupportedControlError("control target discovery is unavailable without a capability provider")
        capability = provider.resolve(resource)
        if capability.resource != resource:
            raise UnsupportedControlError("capability provider returned a mismatched control resource")
        return describe_control_target(capability, self._controllers)

    @property
    def resources(self) -> tuple[ActuatorResource, ...]:
        """Return the immutable resource catalog without exposing its provider."""

        provider = self._capability_provider
        if provider is None or not isinstance(provider, ControlTargetCatalogProvider):
            raise UnsupportedControlError("control target enumeration is unavailable")
        resources = provider.resources
        if (
            type(resources) is not tuple
            or any(not isinstance(resource, ActuatorResource) for resource in resources)
            or len(set(resources)) != len(resources)
        ):
            raise UnsupportedControlError("control target provider returned an invalid resource catalog")
        canonical = tuple(sorted(resources))
        if resources != canonical:
            raise UnsupportedControlError("control target provider resource catalog is not canonical")
        return resources

    @property
    def coordination_thread_id(self) -> int | None:
        thread = self._coordination_thread
        return None if thread is None else thread.ident

    @property
    def closed(self) -> bool:
        with self._lifecycle_lock:
            return self._closed

    @property
    def events(self) -> tuple[ControlEvent, ...]:
        with self._state_lock:
            return tuple(self._event_history)

    @property
    def active_chunk_count(self) -> int:
        with self._state_lock:
            return len(self._active)

    @property
    def live_session_count(self) -> int:
        with self._state_lock:
            return sum(not session.closed for session in self._sessions.values())

    @property
    def pending_abandoned_session_count(self) -> int:
        with self._state_lock:
            return len(self._abandoned_session_reclaims)

    @property
    def queued_chunk_count(self) -> int:
        with self._state_lock:
            return len(self._queued)

    @property
    def lease_count(self) -> int:
        with self._state_lock:
            return len({state.lease.lease_id for state in self._active.values() if state.lease is not None})

    @property
    def leases(self) -> tuple[ControlLease, ...]:
        with self._state_lock:
            return tuple(sorted(self._leases.values(), key=lambda lease: lease.event_sequence))

    @property
    def arbitration_snapshot(self) -> ArbitrationSnapshot:
        """Return immutable queue diagnostics without exposing scheduler state."""

        starvation_threshold_ticks = 1_000
        with self._state_lock:
            runtime = self._runtime_snapshot
            sim_tick = 0 if runtime is None else runtime.tick
            waiters = tuple(
                ArbitrationWaiterSnapshot(
                    chunk_id=state.chunk.chunk_id,
                    session_id=state.chunk.session_id,
                    accepted_sequence=state.accepted_sequence,
                    accepted_tick=state.accepted_tick,
                    wait_ticks=max(0, sim_tick - state.accepted_tick),
                    waiting_reason=self._waiting_reason_locked(state),
                    resources=tuple(str(resource) for resource in state.chunk.resources),
                    precedence_tier=state.session.policy.precedence_tier,
                    priority=state.session.policy.priority,
                )
                for state in sorted(self._queued, key=lambda item: item.accepted_sequence)
            )
            return ArbitrationSnapshot(
                sim_tick=sim_tick,
                queue_capacity=self._options.chunk_capacity,
                queued_count=len(self._queued),
                active_count=len(self._active),
                remaining_capacity=self._options.chunk_capacity - len(self._queued) - len(self._active),
                starvation_threshold_ticks=starvation_threshold_ticks,
                starvation_count=sum(waiter.wait_ticks >= starvation_threshold_ticks for waiter in waiters),
                waiters=waiters,
            )

    def bind_authority_submitter(self, submitter: AuthoritySubmitter) -> None:
        if not callable(submitter):
            raise TypeError("authority submitter must be callable")
        with self._lifecycle_lock:
            if self._started:
                raise RuntimeError("authority submitter must be bound before ControlChunkExecutor starts")
            if self._submitter is not None:
                raise RuntimeError("authority submitter is already bound")
            self._submitter = submitter

    def request_start(self) -> ControlRequest[None]:
        try:
            self._ensure_coordination_started()
        except BaseException as error:
            return _failed_request(error)
        return self._enqueue("executor.start", lambda: None)

    def request_open_session(
        self,
        policy: SessionPolicy,
    ) -> ControlRequest[ControlOperationTicket[ExecutorSessionHandle]]:
        if not isinstance(policy, SessionPolicy):
            return _failed_request(TypeError("session policy must be SessionPolicy"))
        if self._completion_requested.is_set():
            return _failed_request(ControlRunCompletingError(_RUN_COMPLETING))
        return self._enqueue_control_operation(
            "control.open_session",
            lambda outcome: _OpenSessionCommand(self, policy, outcome),
        )

    def reclaim_abandoned_session(self, handle: ExecutorSessionHandle) -> None:
        """Retain caller-abandoned session ownership until authority closes it."""

        if not isinstance(handle, ExecutorSessionHandle) or handle.run_id != self._run_id:
            return
        with self._lifecycle_lock:
            if self._closed:
                return
        with self._state_lock:
            self._abandoned_session_reclaims.setdefault(
                handle.session_id,
                _AbandonedSessionReclaim(handle),
            )
        self._wake.set()

    def request_submit(
        self,
        handle: ExecutorSessionHandle,
        chunk: ControlChunk,
        ticket: ChunkTicket,
        planning_submission: object | None = None,
    ) -> ControlRequest[ControlOperationTicket[ChunkAdmission]]:
        if not isinstance(handle, ExecutorSessionHandle):
            return _failed_request(TypeError("executor session handle is invalid"))
        if not isinstance(chunk, ControlChunk) or not isinstance(ticket, ChunkTicket):
            return _failed_request(TypeError("submit requires ControlChunk and ChunkTicket"))

        audit = self._audit_hub
        if audit is not None and audit.has_subscribers:
            audit.publish_submission(chunk)

        if self._completion_requested.is_set():
            error = ControlRunCompletingError(_RUN_COMPLETING)
            self._finish_unadmitted(chunk, ticket, _RUN_COMPLETING, error)
            return _failed_request(error)

        return self._enqueue_control_operation(
            "control.submit",
            lambda outcome: _SubmitChunkCommand(
                self,
                handle,
                chunk,
                ticket,
                outcome,
                planning_submission,
            ),
            chunk=chunk,
            ticket=ticket,
        )

    def request_completion_boundary(
        self,
    ) -> ControlRequest[ControlOperationTicket[ControlCompletionBoundaryReceipt]]:
        """Close admission and request the fixed committed-boundary terminal cut.

        The gate transition is synchronous and one-way.  The outer request
        resolves once the private authority command has been submitted; the
        returned operation resolves only after HOLD, terminal results, and
        audit publication have linearized on Runtime authority.
        """

        with self._completion_gate_lock:
            existing = self._completion_request
            if existing is not None:
                return existing
            outcome: ControlOperationTicket[ControlCompletionBoundaryReceipt] = ControlOperationTicket(
                "control.completion_boundary"
            )
            # Publish the operation before making the one-way gate observable.
            # Authority may see the gate at after_commit immediately, including
            # before the coordination command is enqueued.  In that race it
            # must always have an operation to settle with the receipt or the
            # portable HOLD failure.
            self._completion_operation = outcome
            self._completion_requested.set()

            def submit() -> ControlOperationTicket[ControlCompletionBoundaryReceipt]:
                if outcome.done:
                    return outcome
                try:
                    runtime_ticket = self._submit_authority(_CompletionBoundaryCommand(self, outcome))
                except BaseException as error:
                    outcome._fail(error)
                else:
                    self._authority_watches.append(
                        _AuthorityWatch(
                            runtime_ticket,
                            cast(ControlOperationTicket[object], outcome),
                        )
                    )
                return outcome

            def abandon(error: BaseException) -> None:
                outcome._fail(error)

            request = self._enqueue("control.completion_boundary", submit, abandon=abandon)
            self._completion_request = request
            return request

    def request_cancel(
        self,
        handle: ExecutorSessionHandle,
        chunk_id: str,
    ) -> ControlRequest[ControlOperationTicket[bool]]:
        if not isinstance(chunk_id, str) or not chunk_id:
            return _failed_request(ControlValidationError("chunk_id must be non-empty"))
        return self._enqueue_control_operation(
            "control.cancel",
            lambda outcome: _CancelChunkCommand(self, handle, chunk_id, outcome),
        )

    def request_heartbeat(
        self,
        handle: ExecutorSessionHandle,
    ) -> ControlRequest[ControlOperationTicket[None]]:
        return self._enqueue_control_operation(
            "control.heartbeat",
            lambda outcome: _HeartbeatCommand(self, handle, outcome),
        )

    def request_close_session(
        self,
        handle: ExecutorSessionHandle,
    ) -> ControlRequest[ControlOperationTicket[None]]:
        try:
            capability = self._session_capability(handle)
            # The authority state lock can be held by a slow controller closer.
            # This tiny publication lock never surrounds controller/callback work.
            with capability.outcome_lock:
                completed_or_pending = capability.outcome
        except ControlSessionError as error:
            return _failed_request(error)
        if completed_or_pending is not None:
            return _completed_request(completed_or_pending)
        return self._enqueue_control_operation(
            "control.close_session",
            lambda outcome: _CloseSessionCommand(self, handle, outcome),
            closing_session=handle,
        )

    def request_context(
        self,
        handle: ExecutorSessionHandle,
    ) -> ControlRequest[ControlContext]:
        return self._enqueue("control.context", lambda: self._context_for(handle))

    def request_query(
        self,
        handle: ExecutorSessionHandle,
        chunk_id: str,
    ) -> ControlRequest[ChunkTicket]:
        return self._enqueue("control.query", lambda: self._query_for(handle, chunk_id))

    def request_close(self) -> ControlRequest[None]:
        with self._lifecycle_lock:
            if self._closed:
                return _completed_request(None)
            if not self._started:
                self._closed = True
                self._close_audit_hub()
                return _completed_request(None)
        return self._enqueue("executor.close", self._coordinate_close)

    def publish(self, ticket: ChunkTicket) -> None:
        """Non-blocking terminal callback handoff called from authority."""

        try:
            self._completions.put_nowait(ticket)
        except queue.Full:
            # A terminal result must never pierce simulation authority merely
            # because callback delivery is momentarily saturated.  One ticket
            # has at most one scheduled dispatch; admitted tickets and pending
            # authority operations are independently bounded, so this retry
            # set is bounded by retained_ticket_capacity + ingress_capacity.
            with self._completion_lock:
                self._completion_overflow.setdefault(id(ticket), ticket)
        self._wake.set()

    def _ensure_coordination_started(self) -> None:
        with self._lifecycle_lock:
            if self._closed:
                raise ControlRuntimeClosedError("ControlChunkExecutor is closed")
            if self._started:
                return
            if self._submitter is None:
                raise RuntimeError("ControlChunkExecutor has no bound authority submitter")
            self._started = True
            self._coordination_thread = threading.Thread(
                target=self._coordination_loop,
                name=f"fastsim-control-{id(self):x}",
                daemon=False,
            )
            self._coordination_thread.start()

    def _enqueue(
        self,
        operation: str,
        execute: Callable[[], T],
        *,
        abandon: Callable[[BaseException], None] | None = None,
    ) -> ControlRequest[T]:
        try:
            self._ensure_coordination_started()
        except BaseException as error:
            # request_close may have observed an open executor immediately
            # before the coordination loop finished. Closing an already
            # stopped executor is the same idempotent operation in that race.
            if (
                operation == "executor.close"
                and isinstance(error, ControlRuntimeClosedError)
                and self._close_succeeded
                and self._close_failure is None
            ):
                return _completed_request(cast(T, None))
            if abandon is not None:
                abandon(error)
            return _failed_request(error)
        request, future = ControlRequest[T].pending(operation)
        envelope = _CoordinationEnvelope(
            operation,
            cast(Callable[[], object], execute),
            cast(Future[object], future),
            abandon,
        )
        admission_error: BaseException | None = None
        # Publication and the final drain share one admission boundary. Never
        # wait for Runtime or invoke abandonment callbacks while holding it.
        with self._lifecycle_lock:
            if self._closed or self._ingress_closed:
                admission_error = ControlRuntimeClosedError("ControlChunkExecutor is closed")
            else:
                try:
                    self._ingress.put_nowait(envelope)
                except queue.Full:
                    admission_error = ControlQueueFullError(f"control ingress is full for {operation!r}")
        if admission_error is not None:
            if (
                operation == "executor.close"
                and isinstance(admission_error, ControlRuntimeClosedError)
                and self._close_succeeded
                and self._close_failure is None
            ):
                _settle_coordination_result(future, cast(T, None))
            else:
                if abandon is not None:
                    abandon(admission_error)
                _settle_coordination_failure(future, admission_error, operation=operation)
        else:
            self._wake.set()
        return request

    def _enqueue_control_operation(
        self,
        operation: str,
        command: Callable[[ControlOperationTicket[T]], AuthorityCommand],
        *,
        chunk: ControlChunk | None = None,
        ticket: ChunkTicket | None = None,
        closing_session: ExecutorSessionHandle | None = None,
    ) -> ControlRequest[ControlOperationTicket[T]]:
        def submit() -> ControlOperationTicket[T]:
            outcome: ControlOperationTicket[T] = ControlOperationTicket(operation)
            if len(self._authority_watches) >= self._options.ingress_capacity:
                error = ControlQueueFullError("control authority-operation capacity is full")
                outcome._fail(error)
                if chunk is not None and ticket is not None:
                    self._finish_unadmitted(chunk, ticket, "control.queue_full", error)
                return outcome
            try:
                runtime_ticket = self._submit_authority(command(outcome))
            except BaseException as error:
                if closing_session is None or not self._join_session_cleanup(closing_session, outcome):
                    outcome._fail(error)
                if chunk is not None and ticket is not None:
                    self._finish_unadmitted(chunk, ticket, "control.authority_submission_failed", error)
            else:
                self._authority_watches.append(
                    _AuthorityWatch(
                        runtime_ticket,
                        cast(ControlOperationTicket[object], outcome),
                        chunk,
                        ticket,
                        closing_session,
                    )
                )
            return outcome

        abandon = None
        if chunk is not None and ticket is not None:

            def abandon(error: BaseException) -> None:
                self._finish_unadmitted(
                    chunk,
                    ticket,
                    "control.coordination_abandoned",
                    error,
                )

        return self._enqueue(operation, submit, abandon=abandon)

    def _submit_authority(self, command: AuthorityCommand) -> RuntimeTicket[object]:
        submitter = self._submitter
        if submitter is None:
            raise RuntimeError("ControlChunkExecutor has no authority submitter")
        return submitter(command)

    def _coordination_loop(self) -> None:
        next_liveness = time.monotonic() + self._options.liveness_poll_seconds
        try:
            while True:
                self._drain_completions()
                self._poll_authority_watches()
                self._poll_abandoned_session_reclaims()
                if self._stop.is_set():
                    closed_error = ControlRuntimeClosedError("ControlChunkExecutor authority stopped")
                    self._fail_coordination_queue(closed_error)
                    self._fail_authority_watches(closed_error)
                    self._fail_session_close_waiters(closed_error)
                    self._drain_completions()
                    if self._ingress.empty() and self._completions.empty() and self._completion_overflow_empty():
                        break
                    continue
                now = time.monotonic()
                if now >= next_liveness:
                    self._submit_liveness_scan()
                    next_liveness = now + self._options.liveness_poll_seconds
                timeout = max(0.0, min(self._options.liveness_poll_seconds, next_liveness - time.monotonic()))
                try:
                    envelope = self._ingress.get(timeout=timeout)
                except queue.Empty:
                    continue
                try:
                    result = envelope.execute()
                except BaseException as error:
                    _settle_coordination_failure(envelope.future, error, operation=envelope.operation)
                else:
                    _settle_coordination_result(envelope.future, result)
        finally:
            with self._lifecycle_lock:
                self._ingress_closed = True
            self._drain_completions()
            closed_error = ControlRuntimeClosedError("ControlChunkExecutor coordination loop stopped")
            self._fail_coordination_queue(closed_error)
            self._fail_authority_watches(closed_error)
            self._fail_session_close_waiters(closed_error)
            self._drain_completions()
            with self._lifecycle_lock:
                self._closed = True
            with self._state_lock:
                self._abandoned_session_reclaims.clear()
            self._close_audit_hub()

    def _drain_completions(self) -> None:
        while True:
            try:
                ticket = self._completions.get_nowait()
            except queue.Empty:
                with self._completion_lock:
                    if not self._completion_overflow:
                        return
                    overflow = tuple(self._completion_overflow.values())
                    self._completion_overflow.clear()
                for overflow_ticket in overflow:
                    overflow_ticket._dispatch_callbacks()
                continue
            ticket._dispatch_callbacks()

    def _completion_overflow_empty(self) -> bool:
        with self._completion_lock:
            return not self._completion_overflow

    def _poll_authority_watches(self) -> None:
        retained: list[_AuthorityWatch] = []
        for watch in self._authority_watches:
            if not watch.runtime_ticket.done:
                retained.append(watch)
                continue
            try:
                watch.runtime_ticket.result(0.0)
            except BaseException as error:
                if watch.closing_session is None or not self._join_session_cleanup(
                    watch.closing_session, watch.outcome,
                ):
                    watch.outcome._fail(error)
                if watch.ticket is not None and watch.chunk is not None and not watch.ticket.done:
                    self._finish_abandoned_chunk(watch.chunk, watch.ticket, error)
        self._authority_watches = retained

    def _poll_abandoned_session_reclaims(self) -> None:
        with self._state_lock:
            reclaims = tuple(self._abandoned_session_reclaims.values())
        for reclaim in reclaims:
            runtime_ticket = reclaim.runtime_ticket
            if runtime_ticket is not None:
                if not runtime_ticket.done:
                    continue
                try:
                    runtime_ticket.result(0.0)
                except BaseException:
                    with self._state_lock:
                        retained = self._abandoned_session_reclaims.get(reclaim.handle.session_id)
                        if retained is reclaim:
                            retained.runtime_ticket = None
                    continue
                with self._state_lock:
                    if self._abandoned_session_reclaims.get(reclaim.handle.session_id) is reclaim:
                        self._abandoned_session_reclaims.pop(reclaim.handle.session_id, None)
                continue
            try:
                submitted = self._submit_authority(_ReclaimAbandonedSessionCommand(self, reclaim.handle))
            except BaseException:
                # Runtime mailbox pressure or a transient authority boundary
                # leaves ownership retained for the next coordination poll.
                continue
            with self._state_lock:
                retained = self._abandoned_session_reclaims.get(reclaim.handle.session_id)
                if retained is reclaim and retained.runtime_ticket is None:
                    retained.runtime_ticket = submitted

    def _fail_authority_watches(self, error: BaseException) -> None:
        watches, self._authority_watches = self._authority_watches, []
        for watch in watches:
            if watch.closing_session is not None and self._join_session_cleanup(
                watch.closing_session, watch.outcome,
            ):
                continue
            if watch.runtime_ticket.done:
                try:
                    watch.runtime_ticket.result(0.0)
                except BaseException as runtime_error:
                    watch.outcome._fail(runtime_error)
                    if watch.ticket is not None and watch.chunk is not None and not watch.ticket.done:
                        self._finish_abandoned_chunk(watch.chunk, watch.ticket, runtime_error)
                else:
                    watch.outcome._fail(error)
                continue
            watch.outcome._fail(error)
            if watch.ticket is not None and watch.chunk is not None and not watch.ticket.done:
                self._finish_abandoned_chunk(watch.chunk, watch.ticket, error)

    def _fail_session_close_waiters(self, error: BaseException) -> None:
        with self._state_lock:
            # Authority-admitted cleanup owns its result independently of the
            # coordination transport. A stopped queue is not that result.
            orphaned = tuple(
                session_id for session_id in self._session_close_waiters if session_id not in self._sessions
            )
            waiters = tuple(waiter for key in orphaned for waiter in self._session_close_waiters.pop(key))
        for waiter in waiters:
            waiter._fail(error)

    def _submit_liveness_scan(self) -> None:
        previous = self._liveness_ticket
        if previous is not None and not previous.done:
            return
        if self._stop.is_set():
            return
        # The coordination poll also drains tickets and abandoned sessions. Its
        # wall-clock cadence must not create authority commands (and three
        # lifecycle records per command) when there is no expiry work to do.
        # Read under the same lock as heartbeat renewal and lease acquisition;
        # authority rechecks deadlines when the submitted command executes.
        with self._state_lock:
            now = self._monotonic_ns()
            heartbeat_due = any(
                not session.closed
                and session.policy.heartbeat_timeout_wall_s is not None
                and now >= session.heartbeat_monotonic_ns + int(session.policy.heartbeat_timeout_wall_s * 1_000_000_000)
                for session in self._sessions.values()
            )
            control_due = any(
                state.termination is not None
                or (
                    state.lease is not None
                    and state.lease.expires_monotonic_ns is not None
                    and now >= state.lease.expires_monotonic_ns
                )
                for state in self._active.values()
            )
            if not heartbeat_due and not control_due:
                return
        try:
            self._liveness_ticket = self._submit_authority(_ExpireLivenessCommand(self))
        except MailboxFullError:
            # The bounded Runtime mailbox is temporarily saturated.  No
            # liveness state was mutated; the next bounded poll retries.
            self._liveness_ticket = None
        except (InvalidRuntimeStateError, RuntimeFailedError) as error:
            self._liveness_ticket = None
            if isinstance(error, InvalidRuntimeStateError) and error.current_state == RuntimeState.NEW.value:
                # Application starts control before Runtime.prepare. A poll
                # in that legal startup gap must retry at the normal cadence;
                # Runtime still rejects every pre-prepare authority command.
                return
            # Runtime terminal transition won the race.  Participant close is
            # authoritative; stopping coordination here prevents orphan polls.
            self._stop.set()
            self._wake.set()

    def _coordinate_close(self) -> None:
        with self._state_lock:
            has_authority_context = self._latest_context is not None and not self._authority_terminated
        if has_authority_context:
            try:
                self._submit_authority(_CloseExecutorCommand(self)).result()
            except BaseException as error:
                self._close_failure = _portable_control_error(error, operation="executor.close")
                self._stop.set()
                self._wake.set()
                raise
        else:
            self._stop.set()
        self._close_succeeded = True
        self._wake.set()

    def _fail_coordination_queue(self, error: BaseException) -> None:
        while True:
            try:
                envelope = self._ingress.get_nowait()
            except queue.Empty:
                return
            if envelope.operation == "executor.close" and self._close_succeeded and self._close_failure is None:
                # Runtime/another close already stopped coordination. The
                # requested terminal state has been reached; only ordinary
                # control operations are rejected by this terminal drain.
                _settle_coordination_result(envelope.future, None)
                continue
            if envelope.operation == "executor.close" and self._close_failure is not None:
                _settle_coordination_failure(envelope.future, self._close_failure, operation=envelope.operation)
                continue
            if envelope.abandon is not None:
                envelope.abandon(error)
            _settle_coordination_failure(envelope.future, error, operation=envelope.operation)

    def _finish_unadmitted(
        self,
        chunk: ControlChunk,
        ticket: ChunkTicket,
        reason: str,
        error: BaseException,
        *,
        status: ChunkStatus = ChunkStatus.REJECTED,
    ) -> None:
        result = ChunkResult(
            chunk_id=chunk.chunk_id,
            session_id=chunk.session_id,
            status=status,
            accepted_sequence=None,
            accepted_tick=None,
            started_tick=None,
            finished_tick=None,
            planned_frames=chunk.planned_frame_count,
            applied_batches=0,
            applied_frames=0,
            track_results=_empty_track_results(chunk),
            final_observation=None,
            reason_code=reason,
            diagnostics={
                "error_type": _bounded_exception_type_name(error)[0],
                "message": _bounded_exception_text(error)[0],
            },
        )
        if ticket._finish(result):
            audit = self._audit_hub
            if audit is not None and audit.has_subscribers:
                if status is ChunkStatus.REJECTED:
                    audit.publish_rejection(chunk, result)
                audit.publish_result(result, chunk=chunk)

    def _finish_abandoned_chunk(
        self,
        chunk: ControlChunk,
        ticket: ChunkTicket,
        error: BaseException,
    ) -> None:
        """Close a ticket after Runtime authority can no longer make progress."""

        reason = "control.runtime_closed"
        with self._state_lock:
            state = next(
                (candidate for candidate in (*self._queued, *self._active.values()) if candidate.ticket is ticket),
                None,
            )
            if state is None:
                self._finish_unadmitted(
                    chunk,
                    ticket,
                    reason,
                    error,
                    status=ChunkStatus.FAILED,
                )
                return
            self._queued = [candidate for candidate in self._queued if candidate is not state]
            self._active.pop(_state_key(state), None)
            for resource in state.chunk.resources:
                if self._resource_owners.get(resource) == _state_key(state):
                    self._resource_owners.pop(resource, None)
            if state.lease is not None:
                self._lease_event_sequence += 1
                self._leases[state.lease.lease_id] = replace(
                    state.lease,
                    status=LeaseStatus.RECLAIMED,
                    event_sequence=self._lease_event_sequence,
                    ended_tick=max(state.lease.acquired_tick or 0, state.accepted_tick),
                )
                state.lease = None
            state.controllers_acquired = False
            self._finish_state_locked(
                state,
                ChunkStatus.FAILED,
                reason,
                final_observation=None,
                finished_tick=max(state.started_tick or state.accepted_tick, state.accepted_tick),
                diagnostics={
                    "error_type": _bounded_exception_type_name(error)[0],
                    "message": _bounded_exception_text(error)[0],
                },
                emit_event=False,
            )

    def _context_for(self, handle: ExecutorSessionHandle) -> ControlContext:
        with self._state_lock:
            session = self._require_session_locked(handle)
            context = self._latest_context
            if context is None:
                raise ControlRuntimeClosedError("control context is not available before Runtime prepare")
            channels = frozenset(session.policy.observation_channels)
            observation = replace(
                context.observation,
                values={key: value for key, value in context.observation.values.items() if key in channels},
            )
            world_state = replace(
                context.world_state,
                values={key: value for key, value in context.world_state.values.items() if key in channels},
            )
            return ControlContext(
                run_id=context.run_id,
                generation=context.generation,
                world_state=world_state,
                observation=observation,
                dependency=context.dependency,
                allowed_channels=tuple(sorted(channels)),
            )

    def _query_for(self, handle: ExecutorSessionHandle, chunk_id: str) -> ChunkTicket:
        if not isinstance(chunk_id, str) or not chunk_id:
            raise ControlValidationError("chunk_id must be non-empty")
        with self._state_lock:
            session = self._require_session_locked(handle)
            try:
                return self._tickets[(session.handle.session_id, chunk_id)]
            except KeyError as error:
                raise ControlSessionError(f"unknown chunk {chunk_id!r} for session") from error

    # Authority lifecycle -------------------------------------------------

    def _bind_actuation_port(self, port: AuthorityActuationPort) -> None:
        if not isinstance(port, AuthorityActuationPort):
            raise TypeError("control authority driver requires AuthorityActuationPort")
        with self._state_lock:
            if self._actuation is not None and self._actuation is not port:
                raise RuntimeError("ControlChunkExecutor actuation port is already bound")
            self._actuation = port

    def _authority_prepare(self, context: AuthorityPrepareContext) -> None:
        with self._state_lock:
            current_thread = threading.get_ident()
            if self._authority_thread_id is not None and self._authority_thread_id != current_thread:
                raise RuntimeError("ControlChunkExecutor authority thread changed")
            self._authority_thread_id = current_thread
            self._physics_dt_seconds = context.physics_dt_seconds
            self._controllers.seal()

    def _authority_generation_started(self, context: AuthorityGenerationStarted) -> None:
        self._assert_authority()
        with self._state_lock:
            self._runtime_snapshot = context.runtime
            self._controllers.reset(
                ControllerResetContext(context.runtime.generation, ControllerResetReason.GENERATION_STARTED)
            )
            self._latest_context = self._make_context(context.world_state, context.observation)
            self._observation_refs.clear()
            self._observation_ref_order.clear()
            self._remember_observation_locked(context.observation)
            self._pending_applications.clear()
            self._pending_terminals.clear()
            self._last_command_sim_time_s.clear()

    def _authority_generation_ending(self, context: AuthorityGenerationEnding) -> None:
        self._assert_authority()
        with self._session_cleanup_boundary(global_cleanup=True), self._state_lock:
            self._runtime_snapshot = context.runtime
            if context.reason is not AuthorityGenerationEndReason.RESET:
                # Runtime still has a participant.close phase to perform.
                self._terminal_session_cleanup_pending = True
                for session in self._sessions.values():
                    self._begin_session_cleanup_locked(session)
            if self._completion_requested.is_set() and not self._completion_boundary_attempted:
                self._complete_at_committed_boundary_locked(context.runtime)
            if context.reason is AuthorityGenerationEndReason.RESET:
                status = ChunkStatus.GENERATION_CHANGED
                reason = "control.generation_changed"
            elif context.reason is AuthorityGenerationEndReason.FAILURE:
                status = ChunkStatus.FAILED
                reason = "control.runtime_failed"
            else:
                status = ChunkStatus.CANCELLED
                reason = "control.runtime_stopped"
            final_observation = ControlObservationRef.from_snapshot(context.observation)
            self._terminate_all_locked(status, reason, final_observation=final_observation)
            self._pending_applications.clear()
            self._pending_terminals.clear()
            self._last_command_sim_time_s.clear()
            self._observation_refs.clear()
            self._observation_ref_order.clear()
            self._event(
                ControlEventKind.GENERATION_INVALIDATED,
                context.runtime,
                details={"reason": context.reason.value},
            )
            self._controllers.reset(
                ControllerResetContext(context.runtime.generation, ControllerResetReason.GENERATION_ENDED)
            )
            self._complete_session_close_waiters_locked()

    def _authority_close(self, context: AuthorityParticipantClose) -> None:
        self._assert_authority()
        try:
            with self._session_cleanup_boundary(global_cleanup=True), self._state_lock:
                self._runtime_snapshot = context.runtime
                self._authority_terminated = True
                for session in self._sessions.values():
                    self._begin_session_cleanup_locked(session)
                final = self._latest_context.observation_ref if self._latest_context is not None else None
                try:
                    self._terminate_all_locked(
                        ChunkStatus.FAILED if context.reason.value == "failure" else ChunkStatus.CANCELLED,
                        "control.executor_closed",
                        final_observation=final,
                    )
                    self._last_command_sim_time_s.clear()
                    if not self._controllers_closed:
                        try:
                            self._controllers.reset(ControllerResetContext(None, ControllerResetReason.EXECUTOR_CLOSED))
                        finally:
                            self._controllers.close()
                            self._controllers_closed = True
                    self._event(
                        ControlEventKind.EXECUTOR_CLOSED, context.runtime, details={"reason": context.reason.value},
                    )
                    self._close_succeeded = True
                finally:
                    self._terminal_session_cleanup_pending = False
        finally:
            self._close_audit_hub()
            self._stop.set()
            self._wake.set()

    def _authority_before_physics(self, context: AuthorityTickStart) -> None:
        self._assert_authority()
        self._raise_latched_audit_failure()
        with self._session_cleanup_boundary(), self._state_lock:
            self._runtime_snapshot = context.runtime
            self._pending_applications.clear()
            self._pending_terminals.clear()
            self._expire_liveness_locked(context.runtime)
            self._invalidate_active_dependencies_locked(context.runtime)
            self._flush_requested_terminations_locked(context)
            self._schedule_waiters_locked(context)
            self._apply_active_locked(context)

    def _authority_after_commit(self, context: AuthorityTickCommit) -> bool:
        self._assert_authority()
        pause_requested = False
        with self._session_cleanup_boundary(), self._state_lock:
            self._runtime_snapshot = context.runtime
            self._latest_context = self._make_context(context.world_state, context.observation)
            self._remember_observation_locked(context.observation)
            observation = ControlObservationRef.from_snapshot(context.observation)

            for pending in tuple(self._pending_applications):
                state = pending.state
                if _state_key(state) not in self._active:
                    continue
                newly_applied = len(pending.new_frame_indices)
                state.applied_batches += 1
                state.applied_frames += newly_applied
                for track_id in pending.applied_track_ids:
                    state.per_track_batches[track_id] += 1
                for track_id, frame_index in pending.new_frame_indices:
                    state.per_track_frames[track_id] += 1
                    state.per_track_final_index[track_id] = frame_index
                state.ticket._record_applied(
                    tick=context.runtime.tick,
                    newly_applied_frames=newly_applied,
                )
                self._event(
                    ControlEventKind.FRAME_APPLIED,
                    context.runtime,
                    session_id=state.chunk.session_id,
                    chunk_id=state.chunk.chunk_id,
                    details={
                        "elapsed_s": pending.elapsed_s,
                        "tracks": pending.applied_track_ids,
                        "new_frames": pending.new_frame_indices,
                    },
                )

            for pending_terminal in tuple(self._pending_terminals):
                self._finish_state_locked(
                    pending_terminal.state,
                    pending_terminal.status,
                    pending_terminal.reason_code,
                    final_observation=observation,
                    finished_tick=context.runtime.tick,
                    diagnostics=pending_terminal.diagnostics,
                )

            self._pending_applications.clear()
            self._pending_terminals.clear()

            if self._completion_requested.is_set():
                self._complete_at_committed_boundary_locked(context.runtime)
                self._complete_session_close_waiters_locked()
                return True

            for state in tuple(sorted(self._active.values(), key=lambda item: item.accepted_sequence)):
                completion = self._completion_after_commit_locked(state, context)
                if completion is None:
                    continue
                status, reason, diagnostics = completion
                state.termination = (status, reason, diagnostics)
                if not self._apply_terminal_locked(state, status, diagnostics):
                    status = ChunkStatus.FAILED
                    reason = "control.terminal_application_failed"
                    state.termination = (status, reason, diagnostics)
                self._release_lease_locked(state, context.runtime)
                status, reason, diagnostics = state.termination
                self._active.pop(_state_key(state), None)
                self._finish_state_locked(
                    state,
                    status,
                    reason,
                    final_observation=observation,
                    finished_tick=context.runtime.tick,
                    diagnostics=diagnostics,
                )
                if state.chunk.execution.idle.kind is IdlePolicyKind.PAUSE_AT_BOUNDARY:
                    pause_requested = True
                    self._event(
                        ControlEventKind.IDLE_POLICY_APPLIED,
                        context.runtime,
                        session_id=state.chunk.session_id,
                        chunk_id=state.chunk.chunk_id,
                        details={"policy": IdlePolicyKind.PAUSE_AT_BOUNDARY.value},
                    )
            self._complete_session_close_waiters_locked()
        return pause_requested

    def _native_pause_execution_ticket(self, session_id: str, chunk_id: str) -> ChunkTicket:
        """Trusted read while Runtime is paused; never opens an execution gate."""

        with self._state_lock:
            pending = (*self._queued, *self._active.values())
            if len(pending) != 1:
                raise ControlValidationError("native inference pause requires exactly one admitted chunk")
            state = pending[0]
            if state.chunk.session_id != session_id or state.chunk.chunk_id != chunk_id:
                raise ControlValidationError("native inference pause cannot execute another session's chunk")
            if state.chunk.execution.idle.kind is not IdlePolicyKind.PAUSE_AT_BOUNDARY:
                raise ControlValidationError("native inference pause requires idle.pause_at_boundary")
            if state.ticket.done:
                raise ControlValidationError("native inference pause cannot execute a terminal chunk")
            if self._native_pause_selected is not None:
                raise ControlValidationError("a native inference execution is already in progress")
            self._native_pause_selected = (session_id, chunk_id)
            return state.ticket

    def _native_pause_execution_finish(self, session_id: str, chunk_id: str) -> None:
        with self._state_lock:
            if self._native_pause_selected == (session_id, chunk_id):
                self._native_pause_selected = None

    def _native_pause_has_work(self) -> bool:
        with self._state_lock:
            return bool(self._queued or self._active or self._native_pause_selected)

    def _native_pause_pending_chunks(self) -> tuple[tuple[str, str], ...]:
        with self._state_lock:
            return tuple(
                (state.chunk.session_id, state.chunk.chunk_id)
                for state in (*self._queued, *self._active.values())
            )

    def _native_pause_cancel(self, session_id: str, chunk_id: str):
        with self._state_lock:
            session = self._sessions.get(session_id)
            if session is None or session.closed:
                return None
            handle = session.handle
        return self.request_cancel(handle, chunk_id)

    # Authority commands --------------------------------------------------

    def _open_session_authority(self, policy: SessionPolicy, runtime: RuntimeSnapshot) -> ExecutorSessionHandle:
        self._assert_authority()
        with self._state_lock:
            if self._completion_requested.is_set():
                raise _ExpectedControlRejection(ControlRunCompletingError(_RUN_COMPLETING))
            # Closed-session metadata is not part of capacity accounting, but
            # it must still be reclaimed on every open.  Waiting until live
            # capacity is full leaks one closed entry per open/close cycle when
            # another long-lived session keeps the live count below capacity.
            self._prune_closed_sessions_locked()
            live_session_count = sum(not session.closed for session in self._sessions.values())
            if live_session_count >= self._options.session_capacity:
                raise _ExpectedControlRejection(ControlQueueFullError("control session capacity is full"))
            self._session_sequence += 1
            handle = ExecutorSessionHandle(
                session_id=f"session-{self._session_sequence:08d}",
                run_id=self._run_id,
                opened_generation=runtime.generation,
                source_id=policy.source_id,
                _capability=_SessionCapability(
                    self._session_issuer,
                    (f"session-{self._session_sequence:08d}", self._run_id, runtime.generation, policy.source_id),
                ),
            )
            now = self._monotonic_ns()
            self._sessions[handle.session_id] = _SessionState(handle, policy, now, now)
            self._event(
                ControlEventKind.SESSION_OPENED,
                runtime,
                session_id=handle.session_id,
                details={"source_id": policy.source_id, "principal_id": policy.principal_id},
            )
            return handle

    def _submit_chunk_authority(
        self,
        handle: ExecutorSessionHandle,
        chunk: ControlChunk,
        ticket: ChunkTicket,
        runtime: RuntimeSnapshot,
        planning_submission: object | None = None,
    ) -> ChunkAdmission:
        self._assert_authority()
        self._raise_latched_audit_failure()
        with self._state_lock:
            try:
                if self._completion_requested.is_set():
                    raise ControlRunCompletingError(_RUN_COMPLETING)
                if self._native_pause_selected is not None:
                    raise ControlValidationError("another chunk cannot enter a native inference execution boundary")
                validate_chunk_limits(chunk, self._limits)
                session = self._require_session_locked(handle)
                planning_observation_authorized = False
                motion_contract = None
                if planning_submission is not None:
                    # Lazy import keeps the legacy/no-planning process graph
                    # unchanged and pays for the registry only on demand.
                    from ._planning_submission import consume_planning_submission

                    if self._plan_digest is None:
                        raise ControlValidationError(
                            "planning submission is unavailable without a bound ExecutionPlan digest"
                        )
                    motion_contract = consume_planning_submission(  # type: ignore[arg-type]
                        planning_submission,
                        chunk,
                        plan_digest=self._plan_digest,
                    )
                    planning_observation_authorized = True
                chunk, command_rate_hz = self._validate_chunk_locked(
                    session,
                    chunk,
                    ticket,
                    runtime,
                    planning_observation_authorized=planning_observation_authorized,
                )
                validate_chunk_limits(chunk, self._limits)
                if len(self._queued) + len(self._active) >= self._options.chunk_capacity:
                    raise ControlQueueFullError("control chunk capacity is full")
                schedule = compile_chunk_schedule(
                    chunk,
                    physics_dt_seconds=self._required_physics_dt_locked(),
                    rate_policy=self._options.rate_policy,
                )
            except _EXPECTED_CONTROL_REJECTIONS as error:
                raise _ExpectedControlRejection(error) from error
            received_monotonic_ns = self._monotonic_ns()
            self._acceptance_sequence += 1
            accepted_sequence = self._acceptance_sequence
            admission = ChunkAdmission(
                chunk_id=chunk.chunk_id,
                session_id=chunk.session_id,
                accepted_sequence=accepted_sequence,
                accepted_tick=runtime.tick,
                generation=runtime.generation,
                received_monotonic_ns=received_monotonic_ns,
            )
            ticket._mark_queued(accepted_sequence=accepted_sequence, accepted_tick=runtime.tick)
            state = _ChunkState(
                chunk,
                ticket,
                schedule,
                accepted_sequence,
                runtime.tick,
                session,
                command_rate_hz=command_rate_hz,
                planning_submission_authorized=planning_observation_authorized,
                motion_contract=motion_contract,
            )
            self._retain_ticket_locked(session.handle.session_id, chunk.chunk_id, ticket)
            self._queued.append(state)
            audit = self._audit_hub
            if audit is not None and audit.has_subscribers:
                audit.publish_accepted(
                    chunk,
                    sim_tick=runtime.tick,
                    sim_time_s=runtime.sim_time_seconds,
                )
            self._event(
                ControlEventKind.CHUNK_ACCEPTED,
                runtime,
                session_id=chunk.session_id,
                chunk_id=chunk.chunk_id,
                details={
                    "accepted_sequence": accepted_sequence,
                    "received_monotonic_ns": received_monotonic_ns,
                    **({"motion_contract": motion_contract} if motion_contract is not None else {}),
                },
            )
            self._event(
                ControlEventKind.CHUNK_QUEUED,
                runtime,
                session_id=chunk.session_id,
                chunk_id=chunk.chunk_id,
                details={"accepted_sequence": accepted_sequence},
            )
            return admission

    def _cancel_chunk_authority(
        self,
        handle: ExecutorSessionHandle,
        chunk_id: str,
        runtime: RuntimeSnapshot,
    ) -> bool:
        self._assert_authority()
        with self._state_lock:
            try:
                session = self._require_session_locked(handle)
            except _EXPECTED_CONTROL_REJECTIONS as error:
                raise _ExpectedControlRejection(error) from error
            ticket = self._tickets.get((session.handle.session_id, chunk_id))
            if ticket is None or ticket.done:
                return False
            for index, state in enumerate(self._queued):
                if state.chunk.chunk_id == chunk_id and state.chunk.session_id == session.handle.session_id:
                    self._queued.pop(index)
                    self._finish_state_locked(
                        state,
                        ChunkStatus.CANCELLED,
                        "control.cancelled",
                        final_observation=None,
                        finished_tick=runtime.tick,
                    )
                    self._event(
                        ControlEventKind.CHUNK_CANCELLED,
                        runtime,
                        session_id=state.chunk.session_id,
                        chunk_id=state.chunk.chunk_id,
                    )
                    return True
            state = self._active.get((session.handle.session_id, chunk_id))
            if state is None or state.chunk.session_id != session.handle.session_id:
                return False
            state.termination = (ChunkStatus.CANCELLED, "control.cancelled", MappingProxyType({}))
            if runtime.state in {RuntimeState.READY, RuntimeState.PAUSED}:
                self._terminate_active_immediately_locked(state, runtime)
            return True

    def _heartbeat_authority(self, handle: ExecutorSessionHandle, runtime: RuntimeSnapshot) -> None:
        self._assert_authority()
        with self._state_lock:
            try:
                session = self._require_session_locked(handle)
            except _EXPECTED_CONTROL_REJECTIONS as error:
                raise _ExpectedControlRejection(error) from error
            session.heartbeat_monotonic_ns = self._monotonic_ns()
            self._event(ControlEventKind.SESSION_HEARTBEAT, runtime, session_id=session.handle.session_id)

    def _close_session_authority(
        self,
        handle: ExecutorSessionHandle,
        runtime: RuntimeSnapshot,
        outcome: ControlOperationTicket[None],
    ) -> bool:
        self._assert_authority()
        with self._session_cleanup_boundary(), self._state_lock:
            try:
                capability = self._session_capability(handle)
            except _EXPECTED_CONTROL_REJECTIONS as error:
                raise _ExpectedControlRejection(error) from error
            if capability.outcome is not None:
                self._queue_session_cleanup_waiter_locked(handle, outcome)
                return False
            session = self._sessions[handle.session_id]
            self._begin_session_cleanup_locked(session, outcome)
            try:
                self._terminate_session_locked(session, runtime, "control.session_closed")
            except BaseException as error:
                self._record_session_cleanup_failure_locked(session, error)
                raise
            self._event(ControlEventKind.SESSION_CLOSED, runtime, session_id=session.handle.session_id)
            return False

    def _reclaim_abandoned_session_authority(
        self,
        handle: ExecutorSessionHandle,
        runtime: RuntimeSnapshot,
    ) -> None:
        self._assert_authority()
        with self._session_cleanup_boundary(), self._state_lock:
            session = self._sessions.get(handle.session_id)
            if (
                session is None
                or session.closed
                or session.handle._capability is not handle._capability
                or session.handle.run_id != handle.run_id
            ):
                return
            self._begin_session_cleanup_locked(session)
            try:
                self._terminate_session_locked(session, runtime, "control.session_open_abandoned")
            except BaseException as error:
                self._record_session_cleanup_failure_locked(session, error)
                raise
            self._event(ControlEventKind.SESSION_CLOSED, runtime, session_id=session.handle.session_id)
            self._complete_session_close_waiters_locked()

    def _expire_liveness_authority(self, runtime: RuntimeSnapshot) -> None:
        self._assert_authority()
        with self._session_cleanup_boundary(), self._state_lock:
            self._expire_liveness_locked(runtime)
            if runtime.state in {RuntimeState.READY, RuntimeState.PAUSED}:
                for state in tuple(self._active.values()):
                    if state.termination is not None:
                        self._terminate_active_immediately_locked(state, runtime)

    def _close_executor_authority(self, runtime: RuntimeSnapshot) -> None:
        self._assert_authority()
        try:
            with self._session_cleanup_boundary(global_cleanup=True), self._state_lock:
                self._authority_terminated = True
                for session in self._sessions.values():
                    self._begin_session_cleanup_locked(session)
                final = self._latest_context.observation_ref if self._latest_context is not None else None
                self._terminate_all_locked(ChunkStatus.CANCELLED, "control.executor_closed", final_observation=final)
                self._last_command_sim_time_s.clear()
                self._complete_session_close_waiters_locked()
                self._event(ControlEventKind.EXECUTOR_CLOSED, runtime)
        finally:
            self._close_audit_hub()
            self._stop.set()
            self._wake.set()

    # Scheduling and arbitration -----------------------------------------

    def _schedule_waiters_locked(self, context: AuthorityTickStart) -> None:
        upcoming_time = context.runtime.sim_time_seconds + context.nominal_dt_seconds
        eligible = [state for state in self._queued if self._eligible_to_start(state, upcoming_time)]
        eligible.sort(key=lambda state: (*state.session.policy.arbitration_key, state.accepted_sequence))
        for state in eligible:
            if state not in self._queued:
                continue
            conflicts = self._conflicting_states_locked(state.chunk.resources)
            if conflicts:
                if not self._can_preempt(state, conflicts):
                    continue
                for loser in sorted(conflicts, key=lambda item: item.accepted_sequence):
                    loser.termination = (
                        ChunkStatus.PREEMPTED,
                        "control.preempted",
                        MappingProxyType({"by_chunk_id": state.chunk.chunk_id}),
                    )
                    transferred = frozenset(
                        resource for resource in loser.chunk.resources if resource in state.chunk.resources
                    )
                    self._queue_active_termination_locked(
                        loser,
                        context,
                        terminal_exclusions=transferred,
                    )

            self._acquire_controllers_locked(state)
            state.bound = state.schedule.bind(context.next_tick)
            state.start_sim_time_s = upcoming_time
            state.started_tick = context.next_tick
            state.lease = self._new_lease_locked(state, context)
            self._queued.remove(state)
            state_key = _state_key(state)
            self._active[state_key] = state
            for resource in state.chunk.resources:
                self._resource_owners[resource] = state_key
            state.ticket._mark_scheduled(scheduled_tick=context.next_tick)
            state.ticket._mark_running(started_tick=context.next_tick)
            self._event(
                ControlEventKind.LEASE_ACQUIRED,
                context.runtime,
                session_id=state.chunk.session_id,
                chunk_id=state.chunk.chunk_id,
                details={"lease_id": state.lease.lease_id, "apply_tick": context.next_tick},
            )
            self._event(
                ControlEventKind.CHUNK_STARTED,
                context.runtime,
                session_id=state.chunk.session_id,
                chunk_id=state.chunk.chunk_id,
                details={"started_tick": context.next_tick},
            )

    def _apply_active_locked(self, context: AuthorityTickStart) -> None:
        upcoming_time = context.runtime.sim_time_seconds + context.nominal_dt_seconds
        for state in tuple(sorted(self._active.values(), key=_active_sort_key)):
            if state.termination is not None:
                continue
            if state.chunk.timing.valid_until_sim_time_s is not None and (
                upcoming_time > state.chunk.timing.valid_until_sim_time_s
            ):
                state.termination = (ChunkStatus.EXPIRED, "control.simulation_deadline_expired", MappingProxyType({}))
                self._queue_active_termination_locked(state, context)
                continue
            assert state.bound is not None and state.start_sim_time_s is not None
            scheduled_tick = state.bound.at_tick(context.next_tick)
            elapsed_s = max(0.0, upcoming_time - state.start_sim_time_s)
            commands: list[AppliedTrackCommand] = []
            applied_track_ids: list[str] = []
            new_frame_indices: list[tuple[str, int]] = []
            current_track = None
            try:
                due_by_track = (
                    {frame.track_id: frame for frame in scheduled_tick.frames} if scheduled_tick is not None else {}
                )
                relative_tick = context.next_tick - state.bound.start_tick
                for track_schedule in state.schedule.tracks:
                    track = track_schedule.track
                    current_track = track
                    due = due_by_track.get(track.track_id)
                    if due is not None:
                        # ACCUMULATE may map a knot to a slightly later physics
                        # boundary.  A due knot always applies its exact authored
                        # values; interpolation is only for intervening ticks.
                        command = self._controllers.resolve(track.controller).normalize(
                            track,
                            values=track.frames[due.frame_index].values,
                        )
                        commands.append(command)
                        applied_track_ids.append(track.track_id)
                        new_frame_indices.append((track.track_id, due.frame_index))
                        continue
                    if (
                        track.interpolation is InterpolationMode.LINEAR
                        and 0 < relative_tick < track_schedule.final_tick_offset
                    ):
                        command, _ = self._controllers.normalize(track, elapsed_s=elapsed_s)
                        commands.append(command)
                        applied_track_ids.append(track.track_id)
            except (AssertionError, TypeError, MemoryError, ControllerLifecycleError):
                raise
            except Exception as error:
                self._fail_active_before_step_locked(
                    state,
                    context,
                    "control.controller_error",
                    error,
                    diagnostics={
                        "track_id": None if current_track is None else current_track.track_id,
                        "resource": None if current_track is None else str(current_track.resource),
                        "controller": None if current_track is None else str(current_track.controller),
                    },
                )
                continue
            if not commands and self._should_continue_last_valid(state, upcoming_time):
                commands = [state.last_commands[key] for key in sorted(state.last_commands)]
                applied_track_ids = [command.track_id for command in commands]
            self._apply_commands_locked(
                state,
                tuple(commands),
                tuple(applied_track_ids),
                tuple(new_frame_indices),
                elapsed_s,
                context,
            )

    def _apply_commands_locked(
        self,
        state: _ChunkState,
        commands: tuple[AppliedTrackCommand, ...],
        applied_track_ids: tuple[str, ...],
        new_frame_indices: tuple[tuple[str, int], ...],
        elapsed_s: float,
        context: AuthorityTickStart,
    ) -> None:
        if not commands:
            return
        apply_sim_time_s = context.runtime.sim_time_seconds + context.nominal_dt_seconds
        authored_track_ids = {track_id for track_id, _ in new_frame_indices}
        authored_commands = tuple(command for command in commands if command.track_id in authored_track_ids)
        try:
            # Resource capabilities limit producer-authored knots, not the
            # executor's physics-rate interpolation/hold applications.
            self._enforce_command_rate_locked(state, authored_commands, apply_sim_time_s)
        except UnsupportedControlError as error:
            self._fail_active_before_step_locked(
                state,
                context,
                "control.command_rate_exceeded",
                error,
            )
            return
        port = self._required_actuation_locked()
        frame = AppliedControlFrame(
            chunk_id=state.chunk.chunk_id,
            session_id=state.chunk.session_id,
            generation=state.chunk.generation,
            apply_tick=context.next_tick,
            apply_sim_time_s=apply_sim_time_s,
            elapsed_s=elapsed_s,
            commands=commands,
        )
        try:
            port.apply_control(frame)
        except ControlBackendError as error:
            self._fail_active_before_step_locked(state, context, "control.backend_application_failed", error)
            return
        audit = self._audit_hub
        if audit is not None and audit.has_subscribers:
            audit.publish_applied_frame(frame)
        for resource in sorted({command.resource for command in authored_commands}, key=str):
            self._last_command_sim_time_s[resource] = apply_sim_time_s
        for command in commands:
            state.last_commands[command.track_id] = command
        self._pending_applications.append(_PendingApplication(state, applied_track_ids, new_frame_indices, elapsed_s))

    def _enforce_command_rate_locked(
        self,
        state: _ChunkState,
        commands: tuple[AppliedTrackCommand, ...],
        apply_sim_time_s: float,
    ) -> None:
        # One backend application is one simulation-time boundary.  Check a
        # resource once even if a future composite-command contract permits
        # multiple tracks for that resource in the same batch.
        for resource in sorted({command.resource for command in commands}, key=str):
            maximum_rate_hz = state.command_rate_hz.get(resource)
            if maximum_rate_hz is None:
                continue
            previous_sim_time_s = self._last_command_sim_time_s.get(resource)
            if previous_sim_time_s is None:
                continue
            minimum_period_s = 1.0 / maximum_rate_hz
            tolerance_s = max(1e-15, minimum_period_s * 1e-12)
            interval_s = apply_sim_time_s - previous_sim_time_s
            if interval_s < minimum_period_s - tolerance_s:
                raise UnsupportedControlError(
                    f"resource {resource} command interval {interval_s:g} s exceeds its "
                    f"{maximum_rate_hz:g} Hz maximum rate"
                )

    def _completion_after_commit_locked(
        self,
        state: _ChunkState,
        context: AuthorityTickCommit,
    ) -> tuple[ChunkStatus, str, Mapping[str, object]] | None:
        policy = state.chunk.execution
        if policy.completion is CompletionPolicy.DURATION:
            assert policy.duration_s is not None and state.start_sim_time_s is not None
            if context.runtime.sim_time_seconds + 1e-15 < state.start_sim_time_s + policy.duration_s:
                return None
            return ChunkStatus.SUCCEEDED, "control.completed_duration", MappingProxyType({})
        if state.applied_frames < state.chunk.planned_frame_count:
            return None
        if policy.idle.kind is IdlePolicyKind.CONTINUE_LAST_VALID:
            assert policy.idle.continue_valid_for_sim_s is not None
            if state.continue_until_sim_time_s is None:
                state.continue_until_sim_time_s = (
                    context.runtime.sim_time_seconds + policy.idle.continue_valid_for_sim_s
                )
                return None
            if context.runtime.sim_time_seconds + 1e-15 < state.continue_until_sim_time_s:
                return None
        if policy.completion is CompletionPolicy.CONTROLLER_DONE:
            port = self._required_actuation_locked()
            converged = all(
                self._controllers.supports_convergence(track.controller)
                and port.controller_converged(track.controller, track.resource)
                for track in state.chunk.tracks
            )
            if converged:
                return ChunkStatus.SUCCEEDED, "control.controller_converged", MappingProxyType({})
            if state.controller_settle_deadline_tick is None:
                state.controller_settle_deadline_tick = (
                    context.runtime.tick + self._options.controller_done_max_settle_ticks
                )
                return None
            if context.runtime.tick < state.controller_settle_deadline_tick:
                return None
            return (
                ChunkStatus.FAILED,
                "control.controller_settle_timeout",
                MappingProxyType({"max_settle_ticks": self._options.controller_done_max_settle_ticks}),
            )
        return ChunkStatus.SUCCEEDED, "control.completed", MappingProxyType({})

    def _should_continue_last_valid(self, state: _ChunkState, upcoming_time: float) -> bool:
        return (
            state.continue_until_sim_time_s is not None
            and upcoming_time <= state.continue_until_sim_time_s
            and bool(state.last_commands)
        )

    # Validation ----------------------------------------------------------

    def _validate_chunk_locked(
        self,
        session: _SessionState,
        chunk: ControlChunk,
        ticket: ChunkTicket,
        runtime: RuntimeSnapshot,
        *,
        planning_observation_authorized: bool = False,
    ) -> tuple[ControlChunk, Mapping[ActuatorResource, float]]:
        if (chunk.chunk_id, chunk.session_id, chunk.generation) != (
            ticket.chunk_id,
            ticket.session_id,
            ticket.generation,
        ):
            raise ControlValidationError("chunk and execution ticket identities differ")
        if ticket.status is not ChunkStatus.PENDING:
            raise ControlValidationError("chunk execution ticket was already submitted")
        if (session.handle.session_id, chunk.chunk_id) in self._tickets:
            raise ControlValidationError(f"duplicate chunk ID {chunk.chunk_id!r} in session")
        if chunk.run_id != self._run_id or chunk.session_id != session.handle.session_id:
            raise ControlSessionError("chunk run/session identity does not match the bound session")
        if chunk.generation != runtime.generation:
            raise ControlGenerationError("chunk generation is stale")
        latest_context = self._latest_context
        if latest_context is None:
            raise ControlRuntimeClosedError("authoritative observation context is unavailable")
        if planning_observation_authorized:
            # A collision-aware planning submission carries a one-shot handle
            # registered by the coherent planning-capture authority.  That
            # handle was consumed and exact-matched to this chunk before this
            # method was entered, so its observation belongs to the planning
            # publication plane rather than Runtime's ordinary observation
            # registry.  Run/generation/freshness remain authority-checked
            # below; ordinary submissions still require registry identity.
            if chunk.observation.run_id != self._run_id:
                raise ControlValidationError("planning observation run identity differs")
        else:
            authoritative = self._observation_refs.get(chunk.observation.observation_id)
            if authoritative != chunk.observation:
                raise ControlValidationError("chunk observation is not an authoritative committed snapshot")
        latest_observation = latest_context.observation_ref
        observation_age = latest_observation.sim_time_s - chunk.observation.sim_time_s
        if observation_age < -1e-15:
            raise ControlValidationError("chunk observation is from the future")
        max_age = session.policy.max_observation_age_sim_s
        if max_age is None:
            if planning_observation_authorized:
                exact_freshness = (
                    chunk.observation.sim_tick,
                    chunk.observation.sim_time_s,
                ) == (
                    latest_observation.sim_tick,
                    latest_observation.sim_time_s,
                )
            else:
                exact_freshness = chunk.observation == latest_observation
            if not exact_freshness:
                raise ControlValidationError("chunk observation is stale for an exact-freshness session")
        elif observation_age > max_age + 1e-15:
            raise ControlValidationError("chunk observation exceeds session freshness window")
        if not all(resource in session.policy.allowed_resources for resource in chunk.resources):
            raise ControlSessionError("chunk requests an actuator resource outside session scope")
        now_sim = runtime.sim_time_seconds
        if chunk.timing.valid_until_sim_time_s is not None and now_sim >= chunk.timing.valid_until_sim_time_s:
            raise ControlValidationError("chunk simulation validity window has expired")
        if chunk.timing.valid_from_sim_time_s is not None and (
            chunk.timing.valid_until_sim_time_s is not None
            and chunk.timing.valid_from_sim_time_s >= chunk.timing.valid_until_sim_time_s
        ):
            raise ControlValidationError("chunk simulation validity window is invalid")
        if not planning_observation_authorized:
            current_dependency = self._dependency_provider.current(
                generation=runtime.generation,
                scopes=chunk.dependency.scopes,
            )
            if current_dependency != chunk.dependency:
                if chunk.execution.world_change is WorldChangePolicy.REVALIDATE:
                    raise ControlValidationError("world dependency changed and no revalidator accepted it")
                raise ControlValidationError("world dependency changed")
        normalized_tracks = []
        command_rate_hz: dict[ActuatorResource, float] = {}
        for authored_track in chunk.tracks:
            track = authored_track
            capability = None
            if self._capability_provider is not None:
                capability = self._capability_provider.resolve(track.resource)
                track = normalize_control_target_track(capability, self._controllers, track)
            self._controllers.validate_track(track, terminal=chunk.execution.terminal)
            if (
                chunk.execution.completion is CompletionPolicy.CONTROLLER_DONE
                and not self._controllers.supports_convergence(track.controller)
            ):
                raise UnsupportedControlError(
                    f"controller {track.controller} does not support controller_done completion"
                )
            if capability is not None:
                command_rate_hz[track.resource] = capability.max_command_rate_hz
                minimum_period_s = 1.0 / capability.max_command_rate_hz
                tolerance_s = max(1e-15, minimum_period_s * 1e-12)
                for previous, current in pairwise(track.frames):
                    if current.time_from_start_s - previous.time_from_start_s < minimum_period_s - tolerance_s:
                        raise UnsupportedControlError(
                            f"resource {track.resource} command interval exceeds its "
                            f"{capability.max_command_rate_hz:g} Hz maximum rate"
                        )
            normalized_tracks.append(track)
        normalized_chunk = chunk
        if not all(
            authored is normalized for authored, normalized in zip(chunk.tracks, normalized_tracks, strict=True)
        ):
            normalized_chunk = replace(chunk, tracks=tuple(normalized_tracks))
        return normalized_chunk, MappingProxyType(command_rate_hz)

    def _invalidate_active_dependencies_locked(self, runtime: RuntimeSnapshot) -> None:
        for state in tuple(self._active.values()):
            if state.chunk.generation != runtime.generation:
                state.termination = (
                    ChunkStatus.GENERATION_CHANGED,
                    "control.generation_changed",
                    MappingProxyType({}),
                )
                continue
            if state.planning_submission_authorized:
                # Collision-aware submissions are admitted by their exact,
                # one-shot planning authority record.  The legacy dependency
                # provider belongs to the ordinary observation plane and may
                # use a different revision namespace.
                continue
            try:
                current = self._dependency_provider.current(
                    generation=runtime.generation,
                    scopes=state.chunk.dependency.scopes,
                )
            except WorldDependencyError as error:
                state.termination = (
                    ChunkStatus.WORLD_CHANGED,
                    "control.dependency_unavailable",
                    MappingProxyType(
                        {
                            "error_type": _bounded_exception_type_name(error)[0],
                            "message": _bounded_exception_text(error)[0],
                        }
                    ),
                )
                continue
            if current != state.chunk.dependency:
                state.termination = (
                    ChunkStatus.WORLD_CHANGED,
                    "control.world_changed",
                    MappingProxyType({}),
                )

    # Terminal, liveness, and bookkeeping --------------------------------

    def _completion_boundary_authority(
        self,
        runtime: RuntimeSnapshot,
    ) -> ControlCompletionBoundaryReceipt:
        self._assert_authority()
        with self._session_cleanup_boundary(), self._state_lock:
            self._runtime_snapshot = runtime
            return self._complete_at_committed_boundary_locked(runtime)

    def _complete_at_committed_boundary_locked(
        self,
        runtime: RuntimeSnapshot,
    ) -> ControlCompletionBoundaryReceipt:
        """Cancel every admitted chunk and apply one Core-owned HOLD.

        This method is authority-affine and idempotent.  It is called either by
        the explicit Runtime mutation at an already committed boundary or by
        ``after_commit`` when completion raced a physics tick in progress.
        """

        receipt = self._completion_receipt
        if receipt is not None:
            return receipt
        failure = self._completion_failure
        if failure is not None:
            raise failure
        if self._completion_boundary_attempted:
            raise ControlBackendError("completion boundary did not settle")
        self._completion_boundary_attempted = True

        queued = tuple(sorted(self._queued, key=lambda item: item.accepted_sequence))
        active = tuple(sorted(self._active.values(), key=lambda item: item.accepted_sequence))
        selected = tuple(sorted((*queued, *active), key=lambda item: item.accepted_sequence))
        active_ids = {id(state) for state in active}
        self._queued.clear()
        for state in active:
            self._active.pop(_state_key(state), None)
            state.termination = (
                ChunkStatus.CANCELLED,
                _COMPLETION_REASON,
                MappingProxyType(
                    {
                        "completion_policy": "cancel_at_committed_boundary",
                        "terminal_policy": TerminalPolicy.HOLD.value,
                    }
                ),
            )

        held_resources = tuple(
            sorted(
                {resource for state in active for resource in state.chunk.resources},
                key=str,
            )
        )
        errors: list[BaseException] = []
        if held_resources:
            try:
                self._required_actuation_locked().apply_terminal(
                    ResourceSet(held_resources),
                    TerminalPolicy.HOLD,
                )
            except BaseException as error:
                errors.append(error)

        final_observation = self._latest_context.observation_ref if self._latest_context is not None else None
        for state in selected:
            if id(state) in active_ids:
                try:
                    self._release_lease_locked(state, runtime)
                except BaseException as error:
                    errors.append(error)
            try:
                self._finish_state_locked(
                    state,
                    ChunkStatus.CANCELLED,
                    _COMPLETION_REASON,
                    final_observation=final_observation,
                    finished_tick=runtime.tick,
                    diagnostics={
                        "completion_policy": "cancel_at_committed_boundary",
                        "terminal_policy": TerminalPolicy.HOLD.value,
                    },
                )
            except BaseException as error:
                errors.append(error)

        self._complete_session_close_waiters_locked()
        try:
            self._raise_latched_audit_failure()
        except BaseException as error:
            errors.append(error)
        if errors:
            first = errors[0]
            portable = _portable_control_error(first, operation="control.completion_boundary")
            self._completion_failure = portable
            operation = self._completion_operation
            if operation is not None:
                operation._fail(portable)
            raise portable

        audit = self._audit_hub
        receipt = ControlCompletionBoundaryReceipt(
            run_id=self._run_id,
            generation=runtime.generation,
            sim_tick=runtime.tick,
            sim_time_s=runtime.sim_time_seconds,
            queued_cancelled=len(queued),
            active_cancelled=len(active),
            held_resource_count=len(held_resources),
            terminal_result_count=len(selected),
            last_audit_sequence=0 if audit is None else audit.last_sequence,
        )
        self._completion_receipt = receipt
        operation = self._completion_operation
        if operation is not None:
            operation._succeed(receipt)
        return receipt

    def _flush_requested_terminations_locked(self, context: AuthorityTickStart) -> None:
        for state in tuple(sorted(self._active.values(), key=lambda item: item.accepted_sequence)):
            if state.termination is not None:
                self._queue_active_termination_locked(state, context)

    def _queue_active_termination_locked(
        self,
        state: _ChunkState,
        context: AuthorityTickStart,
        *,
        terminal_exclusions: frozenset[object] = frozenset(),
    ) -> None:
        if _state_key(state) not in self._active or state.termination is None:
            return
        status, reason, diagnostics = state.termination
        if not self._apply_terminal_locked(
            state,
            status,
            diagnostics,
            terminal_exclusions=terminal_exclusions,
        ):
            status = ChunkStatus.FAILED
            reason = "control.terminal_application_failed"
            state.termination = (status, reason, diagnostics)
        self._release_lease_locked(state, context.runtime)
        if state.termination is not None:
            status, reason, diagnostics = state.termination
        self._active.pop(_state_key(state), None)
        self._pending_terminals.append(_PendingTerminal(state, status, reason, diagnostics))

    def _terminate_active_immediately_locked(self, state: _ChunkState, runtime: RuntimeSnapshot) -> None:
        if _state_key(state) not in self._active or state.termination is None:
            return
        status, reason, diagnostics = state.termination
        if not self._apply_terminal_locked(state, status, diagnostics):
            status = ChunkStatus.FAILED
            reason = "control.terminal_application_failed"
            state.termination = (status, reason, diagnostics)
        self._release_lease_locked(state, runtime)
        if state.termination is not None:
            status, reason, diagnostics = state.termination
        self._active.pop(_state_key(state), None)
        final = self._latest_context.observation_ref if self._latest_context is not None else None
        self._finish_state_locked(
            state,
            status,
            reason,
            final_observation=final,
            finished_tick=_terminal_tick(state, runtime.tick),
            diagnostics=diagnostics,
        )

    def _fail_active_before_step_locked(
        self,
        state: _ChunkState,
        context: AuthorityTickStart,
        reason: str,
        error: BaseException,
        *,
        diagnostics: Mapping[str, object] | None = None,
    ) -> None:
        failure_details: Mapping[str, object] = MappingProxyType(
            {
                "error_type": _bounded_exception_type_name(error)[0],
                "message": _bounded_exception_text(error)[0],
                **({} if diagnostics is None else diagnostics),
            }
        )
        state.termination = (ChunkStatus.FAILED, reason, failure_details)
        self._queue_active_termination_locked(state, context)

    def _apply_terminal_locked(
        self,
        state: _ChunkState,
        status: ChunkStatus,
        diagnostics: Mapping[str, object],
        *,
        terminal_exclusions: frozenset[object] = frozenset(),
    ) -> bool:
        del status, diagnostics
        terminal_values = tuple(resource for resource in state.chunk.resources if resource not in terminal_exclusions)
        if not terminal_values:
            return True
        try:
            self._required_actuation_locked().apply_terminal(
                ResourceSet(terminal_values),
                state.chunk.execution.terminal,
            )
        except ControlBackendError:
            return False
        return True

    def _release_lease_locked(self, state: _ChunkState, runtime: RuntimeSnapshot) -> None:
        release_error: BaseException | None = None
        try:
            self._release_controllers_locked(state)
        except BaseException as error:
            release_error = error
        lease = state.lease
        if lease is None:
            if release_error is not None:
                raise release_error
            return
        for resource in lease.resources:
            if self._resource_owners.get(resource) == _state_key(state):
                self._resource_owners.pop(resource, None)
        terminal_status = _terminal_lease_status(state)
        self._lease_event_sequence += 1
        terminal_lease = replace(
            lease,
            status=terminal_status,
            event_sequence=self._lease_event_sequence,
            ended_tick=max(runtime.tick, lease.acquired_tick or runtime.tick),
        )
        self._leases[lease.lease_id] = terminal_lease
        self._evict_terminal_leases_locked()
        state.lease = None
        event_kind = {
            LeaseStatus.PREEMPTED: ControlEventKind.LEASE_PREEMPTED,
            LeaseStatus.RELEASED: ControlEventKind.LEASE_RELEASED,
            LeaseStatus.EXPIRED: ControlEventKind.LEASE_EXPIRED,
            LeaseStatus.RECLAIMED: ControlEventKind.LEASE_RECLAIMED,
        }[terminal_status]
        self._event(
            event_kind,
            runtime,
            session_id=state.chunk.session_id,
            chunk_id=state.chunk.chunk_id,
            details={"lease_id": lease.lease_id, "lease_status": terminal_status.value},
        )
        if release_error is not None:
            raise release_error

    def _acquire_controllers_locked(self, state: _ChunkState) -> None:
        acquired: list[tuple[object, ControllerOwnershipContext]] = []
        try:
            for track in sorted(state.chunk.tracks, key=lambda item: item.track_id):
                ownership = ControllerOwnershipContext(
                    chunk_id=state.chunk.chunk_id,
                    session_id=state.chunk.session_id,
                    generation=state.chunk.generation,
                    resource=track.resource,
                )
                self._controllers.acquire(track.controller, ownership)
                acquired.append((track.controller, ownership))
        except BaseException as acquire_error:
            rollback_errors: list[BaseException] = []
            for controller_id, ownership in reversed(acquired):
                try:
                    self._controllers.release(
                        controller_id,
                        ControllerReleaseContext(ownership, ChunkStatus.FAILED),
                    )
                except BaseException as rollback_error:
                    rollback_errors.append(rollback_error)
            if rollback_errors:
                self._record_session_cleanup_failure_locked(state.session, rollback_errors[0])
                raise RuntimeError(
                    "controller acquire failed and rollback did not cleanly release all prior owners"
                ) from rollback_errors[0]
            raise acquire_error
        state.controllers_acquired = True

    def _release_controllers_locked(self, state: _ChunkState) -> None:
        if not state.controllers_acquired:
            return
        terminal_status = ChunkStatus.SUCCEEDED if state.termination is None else state.termination[0]
        failures: list[BaseException] = []
        for track in reversed(tuple(sorted(state.chunk.tracks, key=lambda item: item.track_id))):
            ownership = ControllerOwnershipContext(
                chunk_id=state.chunk.chunk_id,
                session_id=state.chunk.session_id,
                generation=state.chunk.generation,
                resource=track.resource,
            )
            try:
                self._controllers.release(
                    track.controller,
                    ControllerReleaseContext(ownership, terminal_status),
                )
            except BaseException as error:
                failures.append(error)
        state.controllers_acquired = False
        if failures:
            self._record_session_cleanup_failure_locked(state.session, failures[0])
            raise failures[0]

    def _finish_state_locked(
        self,
        state: _ChunkState,
        status: ChunkStatus,
        reason_code: str,
        *,
        final_observation: ControlObservationRef | None,
        finished_tick: int | None,
        diagnostics: Mapping[str, object] | None = None,
        emit_event: bool = True,
    ) -> None:
        result = ChunkResult(
            chunk_id=state.chunk.chunk_id,
            session_id=state.chunk.session_id,
            status=status,
            accepted_sequence=state.accepted_sequence,
            accepted_tick=state.accepted_tick,
            started_tick=state.started_tick,
            finished_tick=finished_tick,
            planned_frames=state.chunk.planned_frame_count,
            applied_batches=state.applied_batches,
            applied_frames=state.applied_frames,
            track_results=tuple(
                TrackResult(
                    track_id=track.track_id,
                    planned_frames=len(track.frames),
                    applied_frames=state.per_track_frames[track.track_id],
                    applied_batches=state.per_track_batches[track.track_id],
                    final_frame_index=state.per_track_final_index[track.track_id],
                )
                for track in sorted(state.chunk.tracks, key=lambda item: item.track_id)
            ),
            final_observation=final_observation,
            reason_code=reason_code,
            diagnostics={
                **({} if diagnostics is None else diagnostics),
                **({"motion_contract": state.motion_contract} if state.motion_contract is not None else {}),
            },
        )
        if not state.ticket._finish(result):
            return
        audit = self._audit_hub
        if audit is not None and audit.has_subscribers:
            audit.publish_result(result, chunk=state.chunk)
        event_kind = _terminal_event_kind(status)
        runtime = self._runtime_snapshot
        if emit_event and runtime is not None:
            self._event(
                event_kind,
                runtime,
                session_id=state.chunk.session_id,
                chunk_id=state.chunk.chunk_id,
                details={"reason_code": reason_code},
            )
        self._evict_terminal_tickets_locked()

    def _finish_rejected_locked(
        self,
        chunk: ControlChunk,
        ticket: ChunkTicket,
        admission: ChunkAdmission,
        runtime: RuntimeSnapshot,
        error: BaseException,
    ) -> None:
        self._retain_ticket_locked(chunk.session_id, chunk.chunk_id, ticket)
        result = ChunkResult(
            chunk_id=chunk.chunk_id,
            session_id=chunk.session_id,
            status=ChunkStatus.REJECTED,
            accepted_sequence=admission.accepted_sequence,
            accepted_tick=admission.accepted_tick,
            started_tick=None,
            finished_tick=None,
            planned_frames=chunk.planned_frame_count,
            applied_batches=0,
            applied_frames=0,
            track_results=_empty_track_results(chunk),
            final_observation=None,
            reason_code=_rejection_reason(error),
            diagnostics={
                "error_type": _bounded_exception_type_name(error)[0],
                "message": _bounded_exception_text(error)[0],
            },
        )
        if ticket._finish(result):
            audit = self._audit_hub
            if audit is not None and audit.has_subscribers:
                audit.publish_rejection(chunk, result)
                audit.publish_result(result, chunk=chunk)
        self._event(
            ControlEventKind.CHUNK_REJECTED,
            runtime,
            session_id=chunk.session_id,
            chunk_id=chunk.chunk_id,
            details={"reason_code": result.reason_code},
        )
        self._evict_terminal_tickets_locked()

    def _terminate_session_locked(self, session: _SessionState, runtime: RuntimeSnapshot, reason: str) -> None:
        retained: list[_ChunkState] = []
        for state in self._queued:
            if state.session is session:
                self._finish_state_locked(
                    state,
                    ChunkStatus.CANCELLED,
                    reason,
                    final_observation=None,
                    finished_tick=runtime.tick,
                )
            else:
                retained.append(state)
        self._queued = retained
        for state in tuple(self._active.values()):
            if state.session is not session:
                continue
            state.termination = (ChunkStatus.CANCELLED, reason, MappingProxyType({}))
            if runtime.state in {RuntimeState.READY, RuntimeState.PAUSED}:
                self._terminate_active_immediately_locked(state, runtime)

    def _terminate_all_locked(
        self,
        status: ChunkStatus,
        reason: str,
        *,
        final_observation: ControlObservationRef | None,
    ) -> None:
        runtime = self._runtime_snapshot
        finished_tick = None if runtime is None else runtime.tick
        failures: list[BaseException] = []
        for state in tuple(self._queued):
            state.termination = (status, reason, MappingProxyType({}))
            if runtime is not None and (state.lease is not None or state.controllers_acquired):
                try:
                    if state.lease is not None:
                        self._release_lease_locked(state, runtime)
                    else:
                        self._release_controllers_locked(state)
                except BaseException as error:
                    failures.append(error)
            try:
                self._finish_state_locked(
                    state,
                    status,
                    reason,
                    final_observation=None,
                    finished_tick=finished_tick,
                )
            except BaseException as error:
                failures.append(error)
        self._queued.clear()
        for state in tuple(self._active.values()):
            state.termination = (status, reason, MappingProxyType({}))
            if runtime is not None:
                try:
                    self._release_lease_locked(state, runtime)
                except BaseException as error:
                    failures.append(error)
            try:
                self._finish_state_locked(
                    state,
                    status,
                    reason,
                    final_observation=final_observation,
                    finished_tick=_terminal_tick(state, finished_tick),
                )
            except BaseException as error:
                failures.append(error)
        self._active.clear()
        self._resource_owners.clear()
        if failures:
            raise failures[0]

    def _expire_liveness_locked(self, runtime: RuntimeSnapshot) -> None:
        now = self._monotonic_ns()
        for session in tuple(self._sessions.values()):
            if session.closed:
                continue
            timeout = session.policy.heartbeat_timeout_wall_s
            if timeout is not None and now >= session.heartbeat_monotonic_ns + int(timeout * 1_000_000_000):
                self._begin_session_cleanup_locked(session)
                try:
                    self._terminate_session_locked(session, runtime, "control.session_heartbeat_expired")
                except BaseException as error:
                    self._record_session_cleanup_failure_locked(session, error)
                    raise
                self._event(
                    ControlEventKind.SESSION_CLOSED,
                    runtime,
                    session_id=session.handle.session_id,
                    details={"reason": "heartbeat_expired"},
                )
        for state in tuple(self._active.values()):
            lease = state.lease
            if lease is not None and lease.expires_monotonic_ns is not None and now >= lease.expires_monotonic_ns:
                state.termination = (
                    ChunkStatus.EXPIRED,
                    "control.lease_expired",
                    MappingProxyType({"lease_id": lease.lease_id}),
                )

    def _new_lease_locked(self, state: _ChunkState, context: AuthorityTickStart) -> ControlLease:
        self._lease_sequence += 1
        self._lease_event_sequence += 1
        timeout = state.session.policy.lease_timeout_wall_s
        expires = None if timeout is None else self._monotonic_ns() + int(timeout * 1_000_000_000)
        requested = ControlLease(
            lease_id=f"lease-{self._lease_sequence:08d}",
            session_id=state.chunk.session_id,
            chunk_id=state.chunk.chunk_id,
            resources=state.chunk.resources,
            generation=state.chunk.generation,
            status=LeaseStatus.REQUESTED,
            event_sequence=self._lease_event_sequence,
            acquired_tick=None,
            ended_tick=None,
            expires_monotonic_ns=expires,
            precedence_tier=state.session.policy.precedence_tier,
            priority=state.session.policy.priority,
        )
        self._leases[requested.lease_id] = requested
        self._lease_order.append(requested.lease_id)
        self._lease_event_sequence += 1
        lease = replace(
            requested,
            status=LeaseStatus.GRANTED,
            event_sequence=self._lease_event_sequence,
            acquired_tick=context.next_tick,
        )
        self._leases[lease.lease_id] = lease
        state.lease = lease
        # Both lifecycle values are now durable before public event creation;
        # an event-construction invariant failure can therefore be reclaimed by
        # Runtime's failure teardown without leaking controller ownership.
        self._event(
            ControlEventKind.LEASE_REQUESTED,
            context.runtime,
            session_id=state.chunk.session_id,
            chunk_id=state.chunk.chunk_id,
            details={"lease_id": requested.lease_id},
        )
        return lease

    def _eligible_to_start(self, state: _ChunkState, upcoming_time: float) -> bool:
        timing = state.chunk.timing
        if timing.valid_from_sim_time_s is not None and upcoming_time < timing.valid_from_sim_time_s:
            return False
        if timing.valid_until_sim_time_s is not None and upcoming_time > timing.valid_until_sim_time_s:
            self._queued.remove(state)
            self._finish_state_locked(
                state,
                ChunkStatus.EXPIRED,
                "control.simulation_deadline_expired",
                final_observation=None,
                finished_tick=None,
            )
            return False
        if timing.start_mode is ChunkStartMode.NEXT_CONTROL_TICK:
            return self._producer_rate_ready_locked(state, upcoming_time)
        assert timing.start_sim_time_s is not None
        if upcoming_time + 1e-15 < timing.start_sim_time_s:
            return False
        if upcoming_time > timing.start_sim_time_s + 1e-12 and timing.late is LatePolicy.REJECT:
            self._queued.remove(state)
            self._finish_state_locked(
                state,
                ChunkStatus.EXPIRED,
                "control.absolute_start_missed",
                final_observation=None,
                finished_tick=None,
            )
            return False
        return True

    def _conflicting_states_locked(self, resources: ResourceSet) -> tuple[_ChunkState, ...]:
        chunk_keys = {self._resource_owners[resource] for resource in resources if resource in self._resource_owners}
        return tuple(self._active[chunk_key] for chunk_key in sorted(chunk_keys))

    def _waiting_reason_locked(self, state: _ChunkState) -> str:
        runtime = self._runtime_snapshot
        upcoming_time = (
            0.0
            if runtime is None or self._physics_dt_seconds is None
            else runtime.sim_time_seconds + self._physics_dt_seconds
        )
        timing = state.chunk.timing
        if timing.valid_from_sim_time_s is not None and upcoming_time < timing.valid_from_sim_time_s:
            return "waiting_for_valid_from"
        if (
            timing.start_mode is ChunkStartMode.ABSOLUTE_SIM_TIME
            and timing.start_sim_time_s is not None
            and upcoming_time < timing.start_sim_time_s
        ):
            return "waiting_for_start_time"
        if timing.start_mode is ChunkStartMode.NEXT_CONTROL_TICK and not self._producer_rate_ready_locked(
            state, upcoming_time
        ):
            return "waiting_for_command_rate_boundary"
        conflicts = self._conflicting_states_locked(state.chunk.resources)
        if not conflicts:
            return "waiting_for_authority_tick"
        challenger_key = state.session.policy.arbitration_key
        external = tuple(incumbent for incumbent in conflicts if incumbent.session is not state.session)
        if any(incumbent.session.policy.arbitration_key < challenger_key for incumbent in external):
            return "resource_owned_by_higher_precedence"
        if any(incumbent.session.policy.arbitration_key == challenger_key for incumbent in external):
            return "resource_owned_by_equal_precedence"
        if not state.session.policy.may_preempt:
            return "preemption_not_permitted"
        if any(incumbent.chunk.execution.preemption is PreemptionPolicy.DENY for incumbent in conflicts):
            return "resource_preemption_denied"
        return "waiting_for_self_preemption_boundary" if not external else "waiting_for_preemption_boundary"

    def _producer_rate_ready_locked(self, state: _ChunkState, apply_sim_time_s: float) -> bool:
        """Return whether a next-tick chunk may emit its first authored knots."""

        for resource, maximum_rate_hz in state.command_rate_hz.items():
            previous_sim_time_s = self._last_command_sim_time_s.get(resource)
            if previous_sim_time_s is None:
                continue
            minimum_period_s = 1.0 / maximum_rate_hz
            tolerance_s = max(1e-15, minimum_period_s * 1e-12)
            if apply_sim_time_s - previous_sim_time_s < minimum_period_s - tolerance_s:
                return False
        return True

    @staticmethod
    def _can_preempt(challenger: _ChunkState, incumbents: tuple[_ChunkState, ...]) -> bool:
        if not challenger.session.policy.may_preempt or any(
            incumbent.chunk.execution.preemption is PreemptionPolicy.DENY for incumbent in incumbents
        ):
            return False
        challenger_key = challenger.session.policy.arbitration_key
        return all(
            incumbent.session is challenger.session or challenger_key < incumbent.session.policy.arbitration_key
            for incumbent in incumbents
        )

    def _retain_ticket_locked(self, session_id: str, chunk_id: str, ticket: ChunkTicket) -> None:
        key = (session_id, chunk_id)
        if key in self._tickets:
            raise ControlValidationError(f"duplicate chunk ID {chunk_id!r} in session")
        self._tickets[key] = ticket
        self._ticket_order.append(key)

    def _evict_terminal_tickets_locked(self) -> None:
        attempts = len(self._ticket_order)
        while len(self._tickets) > self._options.retained_ticket_capacity and attempts > 0:
            attempts -= 1
            key = self._ticket_order.popleft()
            ticket = self._tickets.get(key)
            if ticket is not None and ticket.done:
                self._tickets.pop(key, None)
            else:
                self._ticket_order.append(key)

    def _evict_terminal_leases_locked(self) -> None:
        attempts = len(self._lease_order)
        while len(self._leases) > self._options.lease_history_capacity and attempts > 0:
            attempts -= 1
            lease_id = self._lease_order.popleft()
            lease = self._leases.get(lease_id)
            if lease is not None and lease.status not in {LeaseStatus.REQUESTED, LeaseStatus.GRANTED}:
                self._leases.pop(lease_id, None)
            else:
                self._lease_order.append(lease_id)

    def _prune_closed_sessions_locked(self) -> None:
        removable = [
            session_id
            for session_id, session in self._sessions.items()
            if session.closed
            and self._session_capability(session.handle).completed
            and not any(key[0] == session_id and not ticket.done for key, ticket in self._tickets.items())
        ]
        for session_id in removable:
            self._sessions.pop(session_id, None)

    def _complete_session_close_waiters_locked(self) -> None:
        if self._session_cleanup_depth or self._terminal_session_cleanup_pending:
            return
        for session_id, waiters in tuple(self._session_close_waiters.items()):
            has_work = any(state.chunk.session_id == session_id for state in self._queued) or any(
                state.chunk.session_id == session_id for state in self._active.values()
            )
            if has_work:
                continue
            capability = self._session_capability(self._sessions[session_id].handle)
            capability.completed = True
            self._session_close_waiters.pop(session_id, None)
            for waiter in waiters:
                self._session_cleanup_publications.append((waiter, capability.failure))

    def _session_capability(self, handle: ExecutorSessionHandle) -> _SessionCapability:
        if not isinstance(handle, ExecutorSessionHandle) or handle.run_id != self._run_id:
            raise ControlSessionError("session handle belongs to another executor")
        capability = handle._capability
        if (
            type(capability) is not _SessionCapability
            or capability.issuer is not self._session_issuer
            or capability.identity != (handle.session_id, handle.run_id, handle.opened_generation, handle.source_id)
        ):
            raise ControlSessionError("control session capability is invalid")
        return capability

    def _begin_session_cleanup_locked(
        self, session: _SessionState, outcome: ControlOperationTicket[None] | None = None,
    ) -> _SessionCapability:
        capability = self._session_capability(session.handle)
        session.closed = True
        if capability.outcome is None:
            with capability.outcome_lock:
                capability.outcome = outcome or ControlOperationTicket("control.close_session")
            self._session_close_waiters[session.handle.session_id] = [capability.outcome]
        if outcome is not None and outcome is not capability.outcome:
            self._queue_session_cleanup_waiter_locked(session.handle, outcome)
        return capability

    def _queue_session_cleanup_waiter_locked(
        self, handle: ExecutorSessionHandle, outcome: ControlOperationTicket[None],
    ) -> None:
        capability = self._session_capability(handle)
        if capability.completed:
            self._session_cleanup_publications.append((outcome, capability.failure))
        else:
            waiters = self._session_close_waiters.setdefault(handle.session_id, [])
            if outcome not in waiters:
                waiters.append(outcome)

    def _join_session_cleanup(self, handle: ExecutorSessionHandle, outcome: ControlOperationTicket[T]) -> bool:
        with self._session_cleanup_boundary(), self._state_lock:
            capability = self._session_capability(handle)
            if capability.outcome is None:
                return False
            # Only the control.close_session path calls this transport bridge.
            self._queue_session_cleanup_waiter_locked(handle, cast(ControlOperationTicket[None], outcome))
            return True

    def _record_session_cleanup_failure_locked(self, session: _SessionState, error: BaseException) -> None:
        capability = self._session_capability(session.handle)
        if not capability.completed and capability.failure is None:
            capability.failure = _portable_control_error(error, operation="control.close_session")

    @contextmanager
    def _session_cleanup_boundary(self, *, global_cleanup: bool = False) -> Iterator[None]:
        # Enter before the authority method's state lock, so ticket callbacks
        # are published only after that outer state lock has been released.
        with self._state_lock:
            self._session_cleanup_depth += 1
        try:
            yield
        except BaseException as error:
            if global_cleanup:
                with self._state_lock:
                    for session in self._sessions.values():
                        if self._session_capability(session.handle).outcome is not None:
                            self._record_session_cleanup_failure_locked(session, error)
            raise
        finally:
            with self._state_lock:
                self._session_cleanup_depth -= 1
                self._complete_session_close_waiters_locked()
                if self._session_cleanup_depth:
                    publications = []
                else:
                    publications, self._session_cleanup_publications = self._session_cleanup_publications, []
            for outcome, failure in publications:
                if failure is None:
                    outcome._succeed(None)
                else:
                    outcome._fail(failure)

    def _require_session_locked(self, handle: ExecutorSessionHandle) -> _SessionState:
        if not isinstance(handle, ExecutorSessionHandle) or handle.run_id != self._run_id:
            raise ControlSessionError("session handle belongs to another executor")
        try:
            session = self._sessions[handle.session_id]
        except KeyError as error:
            raise ControlSessionError("control session is unknown") from error
        if session.closed:
            raise ControlSessionError("control session is closed")
        if session.handle._capability is not handle._capability:
            raise ControlSessionError("control session capability is invalid")
        return session

    def _make_context(
        self,
        world_state: WorldStateSnapshot,
        observation: ObservationSnapshot,
    ) -> ControlContext:
        dependency = self._dependency_provider.current(generation=observation.generation, scopes=())
        allowed_channels = tuple(sorted(set(world_state.values) | set(observation.values)))
        return ControlContext(
            self._run_id,
            observation.generation,
            world_state,
            observation,
            dependency,
            allowed_channels,
        )

    def _remember_observation_locked(self, observation: ObservationSnapshot) -> None:
        reference = ControlObservationRef.from_snapshot(observation)
        observation_id = reference.observation_id
        if observation_id in self._observation_refs:
            return
        self._observation_refs[observation_id] = reference
        self._observation_ref_order.append(observation_id)
        while len(self._observation_ref_order) > self._options.observation_history_capacity:
            expired = self._observation_ref_order.popleft()
            self._observation_refs.pop(expired, None)

    def _required_physics_dt_locked(self) -> float:
        if self._physics_dt_seconds is None:
            raise ControlRuntimeClosedError("ControlChunkExecutor was not prepared by Runtime")
        return self._physics_dt_seconds

    def _required_actuation_locked(self) -> AuthorityActuationPort:
        if self._actuation is None:
            raise ControlRuntimeClosedError("ControlChunkExecutor has no authority actuation port")
        return self._actuation

    def _assert_authority(self) -> None:
        owner = self._authority_thread_id
        if owner is None or threading.get_ident() != owner:
            raise RuntimeError("ControlChunkExecutor mutation requires Runtime authority thread")

    def _event(
        self,
        kind: ControlEventKind,
        runtime: RuntimeSnapshot,
        *,
        session_id: str | None = None,
        chunk_id: str | None = None,
        details: Mapping[str, object] | None = None,
    ) -> None:
        self._event_sequence += 1
        event = ControlEvent(
            sequence=self._event_sequence,
            kind=kind,
            generation=runtime.generation,
            sim_tick=runtime.tick,
            sim_time_s=runtime.sim_time_seconds,
            session_id=session_id,
            chunk_id=chunk_id,
            details={} if details is None else details,
            received_monotonic_ns=self._monotonic_ns(),
        )
        self._event_history.append(event)
        audit = self._audit_hub
        if audit is not None and audit.has_subscribers:
            audit.publish_event(event)

    def _close_audit_hub(self) -> None:
        audit = self._audit_hub
        if audit is not None:
            audit.close()

    def _raise_latched_audit_failure(self) -> None:
        audit = self._audit_hub
        if audit is None:
            return
        failure = audit.fatal_error
        if failure is not None:
            raise ControlAuditOverflowError(str(failure))


# Private Runtime commands.  They intentionally ignore the backend parameter;
# only Runtime authority linearization is consumed.


@dataclass(frozen=True, slots=True)
class _OpenSessionCommand:
    executor: ControlChunkExecutor
    policy: SessionPolicy
    outcome: ControlOperationTicket[ExecutorSessionHandle]

    @property
    def operation(self) -> str:
        return "control.open_session"

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> None:
        del backend
        _complete_control_operation(
            self.outcome,
            lambda: self.executor._open_session_authority(self.policy, context),
        )


@dataclass(frozen=True, slots=True)
class _SubmitChunkCommand:
    executor: ControlChunkExecutor
    handle: ExecutorSessionHandle
    chunk: ControlChunk
    ticket: ChunkTicket
    outcome: ControlOperationTicket[ChunkAdmission]
    planning_submission: object | None = None

    @property
    def operation(self) -> str:
        return "control.submit_chunk"

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> None:
        del backend
        try:
            admission = self.executor._submit_chunk_authority(
                self.handle,
                self.chunk,
                self.ticket,
                context,
                self.planning_submission,
            )
        except _ExpectedControlRejection as rejection:
            self.executor._finish_unadmitted(
                self.chunk,
                self.ticket,
                _rejection_reason(rejection.error),
                rejection.error,
            )
            self.outcome._fail(rejection.error)
        else:
            self.outcome._succeed(admission)


@dataclass(frozen=True, slots=True)
class _CancelChunkCommand:
    executor: ControlChunkExecutor
    handle: ExecutorSessionHandle
    chunk_id: str
    outcome: ControlOperationTicket[bool]

    @property
    def operation(self) -> str:
        return "control.cancel_chunk"

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> None:
        del backend
        _complete_control_operation(
            self.outcome,
            lambda: self.executor._cancel_chunk_authority(self.handle, self.chunk_id, context),
        )


@dataclass(frozen=True, slots=True)
class _HeartbeatCommand:
    executor: ControlChunkExecutor
    handle: ExecutorSessionHandle
    outcome: ControlOperationTicket[None]

    @property
    def operation(self) -> str:
        return "control.heartbeat"

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> None:
        del backend
        _complete_control_operation(
            self.outcome,
            lambda: self.executor._heartbeat_authority(self.handle, context),
        )


@dataclass(frozen=True, slots=True)
class _CloseSessionCommand:
    executor: ControlChunkExecutor
    handle: ExecutorSessionHandle
    outcome: ControlOperationTicket[None]

    @property
    def operation(self) -> str:
        return "control.close_session"

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> None:
        del backend
        try:
            completed = self.executor._close_session_authority(self.handle, context, self.outcome)
        except _ExpectedControlRejection as rejection:
            self.outcome._fail(rejection.error)
        else:
            if completed:
                self.outcome._succeed(None)


@dataclass(frozen=True, slots=True)
class _ReclaimAbandonedSessionCommand:
    executor: ControlChunkExecutor
    handle: ExecutorSessionHandle

    @property
    def operation(self) -> str:
        return "control.reclaim_abandoned_session"

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> None:
        del backend
        self.executor._reclaim_abandoned_session_authority(self.handle, context)


@dataclass(frozen=True, slots=True)
class _ExpireLivenessCommand:
    executor: ControlChunkExecutor

    @property
    def operation(self) -> str:
        return "control.expire_liveness"

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> None:
        del backend
        self.executor._expire_liveness_authority(context)


@dataclass(frozen=True, slots=True)
class _CloseExecutorCommand:
    executor: ControlChunkExecutor

    @property
    def operation(self) -> str:
        return "control.close_executor"

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> None:
        del backend
        self.executor._close_executor_authority(context)


@dataclass(frozen=True, slots=True)
class _CompletionBoundaryCommand:
    executor: ControlChunkExecutor
    outcome: ControlOperationTicket[ControlCompletionBoundaryReceipt]

    @property
    def operation(self) -> str:
        return "control.completion_boundary"

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> None:
        del backend
        _complete_control_operation(
            self.outcome,
            lambda: self.executor._completion_boundary_authority(context),
        )


def _completed_request(value: T) -> ControlRequest[T]:
    request, future = ControlRequest[T].pending("control.completed")
    _settle_coordination_result(future, value)
    return request


def _failed_request(error: BaseException) -> ControlRequest[T]:
    request, future = ControlRequest[T].pending("control.validation")
    _settle_coordination_failure(future, error, operation="control.validation")
    return request


def _settle_coordination_result(future: Future[T], value: T) -> None:
    """A cancelled or externally-set Future must never terminate coordination."""

    try:
        future.set_result(value)
    except InvalidStateError:
        return


def _settle_coordination_failure(future: Future[T], error: BaseException, *, operation: str) -> None:
    portable = _portable_control_error(error, operation=operation)
    try:
        future.set_exception(portable)
    except InvalidStateError:
        return


def _complete_control_operation(outcome: ControlOperationTicket[T], execute: Callable[[], T]) -> None:
    try:
        value = execute()
    except _ExpectedControlRejection as rejection:
        outcome._fail(rejection.error)
    else:
        outcome._succeed(value)


def _active_sort_key(state: _ChunkState) -> tuple[str, str, int]:
    resources = state.chunk.resources.values
    first = resources[0]
    return str(first.entity_id), str(first.group), state.accepted_sequence


def _terminal_tick(state: _ChunkState, committed_tick: int | None) -> int | None:
    """Return the boundary where a started chunk can truthfully terminate.

    A chunk becomes RUNNING at the upcoming physics boundary, before native
    actuation and before that tick commits. If an unknown native failure aborts
    ``before_physics``, Runtime still reports the last committed tick. Control
    nevertheless started at the attempted boundary, so its terminal tick must
    not move backwards behind ``started_tick``.
    """

    if state.started_tick is None:
        return committed_tick
    if committed_tick is None:
        return state.started_tick
    return max(committed_tick, state.started_tick)


def _state_key(state: _ChunkState) -> tuple[str, str]:
    return state.chunk.session_id, state.chunk.chunk_id


def _terminal_lease_status(state: _ChunkState) -> LeaseStatus:
    if state.termination is None:
        return LeaseStatus.RELEASED
    status, reason, _ = state.termination
    if status is ChunkStatus.PREEMPTED:
        return LeaseStatus.PREEMPTED
    if status is ChunkStatus.EXPIRED:
        return LeaseStatus.EXPIRED
    if status is ChunkStatus.SUCCEEDED:
        return LeaseStatus.RELEASED
    if "generation" in reason or "session" in reason or "executor" in reason or "runtime" in reason:
        return LeaseStatus.RECLAIMED
    return LeaseStatus.RELEASED


def _empty_track_results(chunk: ControlChunk) -> tuple[TrackResult, ...]:
    return tuple(
        TrackResult(track.track_id, len(track.frames), 0, 0, None)
        for track in sorted(chunk.tracks, key=lambda item: item.track_id)
    )


def _terminal_event_kind(status: ChunkStatus) -> ControlEventKind:
    return {
        ChunkStatus.SUCCEEDED: ControlEventKind.CHUNK_SUCCEEDED,
        ChunkStatus.CANCELLED: ControlEventKind.CHUNK_CANCELLED,
        ChunkStatus.PREEMPTED: ControlEventKind.CHUNK_PREEMPTED,
        ChunkStatus.EXPIRED: ControlEventKind.CHUNK_EXPIRED,
        ChunkStatus.REJECTED: ControlEventKind.CHUNK_REJECTED,
        ChunkStatus.FAILED: ControlEventKind.CHUNK_FAILED,
        ChunkStatus.GENERATION_CHANGED: ControlEventKind.GENERATION_INVALIDATED,
        ChunkStatus.WORLD_CHANGED: ControlEventKind.CHUNK_FAILED,
    }[status]


def _rejection_reason(error: BaseException) -> str:
    if isinstance(error, ControlRunCompletingError):
        return _RUN_COMPLETING
    if isinstance(error, ControlGenerationError):
        return "control.generation_changed"
    if isinstance(error, ControlSessionError):
        return "control.session_rejected"
    if isinstance(error, UnsupportedControlError):
        return "control.unsupported"
    message = _bounded_exception_text(error)[0].lower()
    if "world dependency" in message:
        return "control.world_changed"
    if "expired" in message:
        return "control.expired"
    return "control.validation_rejected"


__all__ = (
    "ArbitrationSnapshot",
    "ArbitrationWaiterSnapshot",
    "AuthoritySubmitter",
    "ControlChunkExecutor",
    "ControlChunkExecutorOptions",
)
