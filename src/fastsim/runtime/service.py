"""Capability-safe public view of one :class:`RuntimeKernel`.

The kernel owns privileged authority submission and mutable snapshot hubs.  An
application may expose this module's narrow services without also exposing those
composition-root capabilities.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar, final

from ._validation import bounded_exception_text, bounded_type_name, canonical_string, normalize_timeout
from .contracts import ObservationKey, RuntimeEvent, RuntimeEventKind, RuntimeSnapshot, RuntimeState
from .kernel import RuntimeEventSubscription, RuntimeKernel
from .observations import (
    ObservationChannelSubscription,
    ObservationDescriptor,
    ObservationHub,
    ObservationSample,
    ObservationSnapshot,
    ObservationSubscription,
    SubscriptionOverflowPolicy,
)
from .recording import CommittedTickEnvelope
from .world_state import WorldStateHub, WorldStateSnapshot, WorldStateSubscription, WorldStateValue

_FAILURE_CHAIN_LIMIT = 16
_FAILURE_TEXT_LIMIT = 4096
_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class RuntimeFailureCause:
    """One portable exception identity retained for diagnosis."""

    error_type: str
    message: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "error_type", canonical_string(self.error_type, "runtime failure error_type"))
        object.__setattr__(
            self,
            "message",
            canonical_string(self.message, "runtime failure message", allow_empty=True),
        )


@dataclass(frozen=True, slots=True)
class RuntimeFailureRecord:
    """Portable terminal failure with no exception or backend object references."""

    operation: str
    chain: tuple[RuntimeFailureCause, ...]
    chain_truncated: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "operation", canonical_string(self.operation, "runtime failure operation"))


class RuntimeServiceError(RuntimeError):
    """Portable lifecycle failure raised without the private exception context."""

    def __init__(self, failure: RuntimeFailureRecord) -> None:
        self.failure = failure
        head = failure.chain[0] if failure.chain else RuntimeFailureCause("UnknownError", "runtime operation failed")
        super().__init__(f"runtime.{failure.operation}: {head.error_type}: {head.message}")


@final
class ObservationService:
    """Read-only observation queries and subscriptions for application clients."""

    __slots__ = ("__hub",)

    def __init__(self, hub: ObservationHub) -> None:
        self.__hub = hub

    @property
    def run_id(self) -> str:
        return self.__hub.run_id

    @property
    def generation(self) -> int:
        return self.__hub.generation

    @property
    def descriptors(self) -> tuple[ObservationDescriptor, ...]:
        return self.__hub.descriptors

    def latest_snapshot(self, *, generation: int | None = None) -> ObservationSnapshot:
        return self.__hub.latest_snapshot(generation=generation)

    def snapshot(self, tick: int, *, generation: int | None = None) -> ObservationSnapshot:
        return self.__hub.snapshot(tick, generation=generation)

    def latest(
        self,
        key: ObservationKey | str,
        *,
        generation: int | None = None,
        current_tick: int | None = None,
        max_age_ticks: int | None = None,
        allow_stale: bool = False,
    ) -> ObservationSample:
        return self.__hub.latest(
            key,
            generation=generation,
            current_tick=current_tick,
            max_age_ticks=max_age_ticks,
            allow_stale=allow_stale,
        )

    def subscribe(
        self,
        capacity: int = 16,
        overflow: SubscriptionOverflowPolicy = SubscriptionOverflowPolicy.DROP_OLDEST,
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
    ) -> ObservationSubscription:
        return self.__hub.subscribe(
            capacity,
            overflow,
            replay_history=replay_history,
            from_record_sequence=from_record_sequence,
        )

    def subscribe_channels(
        self,
        capacity: int = 16,
        overflow: SubscriptionOverflowPolicy = SubscriptionOverflowPolicy.DROP_OLDEST,
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
        _filter_keys: frozenset[str] | None = None,
    ) -> ObservationChannelSubscription:
        return self.__hub.subscribe_channels(
            capacity,
            overflow,
            replay_history=replay_history,
            from_record_sequence=from_record_sequence,
            _filter_keys=_filter_keys,
        )


@final
class WorldStateService:
    """Read-only world-state queries and subscriptions for application clients."""

    __slots__ = ("__hub",)

    def __init__(self, hub: WorldStateHub) -> None:
        self.__hub = hub

    @property
    def run_id(self) -> str:
        return self.__hub.run_id

    @property
    def generation(self) -> int:
        return self.__hub.generation

    def latest_snapshot(self, *, generation: int | None = None) -> WorldStateSnapshot:
        return self.__hub.latest_snapshot(generation=generation)

    def snapshot(self, sim_tick: int, *, generation: int | None = None) -> WorldStateSnapshot:
        return self.__hub.snapshot(sim_tick, generation=generation)

    def latest(
        self,
        path: str,
        *,
        generation: int | None = None,
        current_tick: int | None = None,
        max_age_ticks: int | None = None,
        allow_stale: bool = False,
    ) -> WorldStateValue:
        return self.__hub.latest(
            path,
            generation=generation,
            current_tick=current_tick,
            max_age_ticks=max_age_ticks,
            allow_stale=allow_stale,
        )

    def subscribe(
        self,
        capacity: int = 16,
        overflow: SubscriptionOverflowPolicy = SubscriptionOverflowPolicy.DROP_OLDEST,
    ) -> WorldStateSubscription:
        return self.__hub.subscribe(capacity, overflow)


@final
class RuntimeService:
    """Public lifecycle, committed-state and event surface for one Runtime.

    In particular, this facade deliberately has no authority-command submission,
    callback registration, provider registration, backend, or native-handle API.
    Trusted core services bind to :class:`RuntimeKernel` before this object is
    published by the composition root.
    """

    __slots__ = ("__kernel", "__observations", "__world_state")

    def __init__(self, kernel: RuntimeKernel) -> None:
        if not isinstance(kernel, RuntimeKernel):
            raise TypeError("runtime service requires RuntimeKernel")
        self.__kernel = kernel
        self.__observations = ObservationService(kernel.observations)
        self.__world_state = WorldStateService(kernel.world_state)

    @property
    def state(self) -> RuntimeState:
        return self.__kernel.state

    @property
    def failure(self) -> RuntimeFailureRecord | None:
        """Return a portable failure record; raw exception chains remain private."""

        error = self.__kernel.failure
        if error is None:
            return None
        operation = self.__kernel.failure_operation or "unknown"
        return _portable_failure(error, operation=operation)

    @property
    def snapshot(self) -> RuntimeSnapshot:
        return self.__kernel.snapshot

    @property
    def event_history(self) -> tuple[RuntimeEvent, ...]:
        return self.__kernel.event_history

    @property
    def _last_event_sequence(self) -> int:
        return self.__kernel.last_event_sequence

    @property
    def committed_tick(self) -> CommittedTickEnvelope | None:
        return self.__kernel.committed_tick

    @property
    def committed_state(self) -> tuple[WorldStateSnapshot, ObservationSnapshot] | None:
        """Return one atomically published pair from the latest committed tick."""

        return self.__kernel.committed_state

    @property
    def _last_observation_recording_sequence(self) -> int:
        """Composition-only terminal fence for the active observation capture lane."""

        return self.__kernel.observations.recording_sequence

    @property
    def authority_thread_id(self) -> int | None:
        return self.__kernel.authority_thread_id

    @property
    def authority_thread_alive(self) -> bool:
        return self.__kernel.authority_thread_alive

    @property
    def authority_participant_ids(self) -> tuple[str, ...]:
        return self.__kernel.authority_participant_ids

    @property
    def mailbox_size(self) -> int:
        return self.__kernel.mailbox_size

    @property
    def terminal_operation(self) -> str | None:
        return self.__kernel.terminal_operation

    @property
    def observations(self) -> ObservationService:
        return self.__observations

    @property
    def world_state(self) -> WorldStateService:
        return self.__world_state

    @property
    def world_states(self) -> WorldStateService:
        return self.__world_state

    def subscribe_events(
        self,
        capacity: int = 64,
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
    ) -> RuntimeEventSubscription:
        return self.__kernel.subscribe_events(
            capacity,
            replay_history=replay_history,
            from_record_sequence=from_record_sequence,
        )

    def _publish_application_event(
        self,
        kind: RuntimeEventKind,
        details: dict[str, object],
    ) -> RuntimeEvent:
        """Trusted Core marker used by application terminal coordination."""

        return self.__kernel.publish_application_event(kind, details)

    def prepare(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime prepare timeout")
        return _invoke_public("prepare", lambda: self.__kernel.prepare(timeout))

    def start(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime start timeout")
        return _invoke_public("start", lambda: self.__kernel.start(timeout))

    def pause(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime pause timeout")
        return _invoke_public("pause", lambda: self.__kernel.pause(timeout))

    def _pause_with_fence(
        self,
        fence: Callable[[], _T],
        timeout: float | None = None,
    ) -> tuple[_T, RuntimeSnapshot]:
        """Trusted application-only pause coupled to a non-blocking admission fence.

        The fence must not wait for a Runtime ticket because the kernel invokes
        it while holding the Runtime pause lock.
        """

        timeout = normalize_timeout(timeout, "runtime fenced-pause timeout")
        return _invoke_public(
            "pause",
            lambda: self.__kernel._pause_with_fence(fence, timeout),
        )

    def resume(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime resume timeout")
        return _invoke_public("resume", lambda: self.__kernel.resume(timeout))

    @property
    def _inference_pause_revision(self) -> int:
        return self.__kernel._inference_pause_revision

    def _pause_for_inference(self, timeout: float | None = None) -> tuple[RuntimeSnapshot, int, bool]:
        return _invoke_public("pause", lambda: self.__kernel._pause_for_inference(timeout))

    def _resume_after_inference(
        self, revision: int, generation: int, timeout: float | None = None,
    ) -> RuntimeSnapshot:
        return _invoke_public("resume", lambda: self.__kernel._resume_after_inference(revision, generation, timeout))

    def _step_for_inference(
        self, revision: int, generation: int, timeout: float | None = None,
    ) -> RuntimeSnapshot:
        return _invoke_public("single_step", lambda: self.__kernel._step_for_inference(revision, generation, timeout))

    def single_step(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime single-step timeout")
        return _invoke_public("single_step", lambda: self.__kernel.single_step(timeout))

    def reset(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime reset timeout")
        return _invoke_public("reset", lambda: self.__kernel.reset(timeout))

    def synchronize(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime synchronize timeout")
        return _invoke_public("synchronize", lambda: self.__kernel.synchronize(timeout))

    def stop(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime stop timeout")
        return _invoke_public("stop", lambda: self.__kernel.stop(timeout))

    def close(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime close timeout")
        return _invoke_public("close", lambda: self.__kernel.close(timeout))

    def wait_until_terminated(self, timeout: float | None = None) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime termination wait timeout")
        return _invoke_public("wait_until_terminated", lambda: self.__kernel.wait_until_terminated(timeout))

    def wait_for_tick(self, minimum_tick: int, timeout: float = 2.0) -> RuntimeSnapshot:
        timeout = normalize_timeout(timeout, "runtime tick wait timeout", allow_none=False)
        assert timeout is not None
        return _invoke_public("wait_for_tick", lambda: self.__kernel.wait_for_tick(minimum_tick, timeout))


def _invoke_public(operation: str, invoke: Callable[[], _T]) -> _T:
    failure: RuntimeFailureRecord | None = None
    try:
        return invoke()
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as error:
        # Construct the portable record inside the handler, then raise only after
        # leaving it.  ``raise ... from None`` alone would still retain the raw
        # backend exception through ``__context__``.
        failure = _portable_failure(error, operation=operation)
    assert failure is not None
    raise RuntimeServiceError(failure)


def _portable_failure(error: BaseException, *, operation: str) -> RuntimeFailureRecord:
    chain: list[RuntimeFailureCause] = []
    seen: set[int] = set()
    current: BaseException | None = error
    truncated = False
    while current is not None:
        identity = id(current)
        if identity in seen or len(chain) >= _FAILURE_CHAIN_LIMIT:
            truncated = True
            break
        seen.add(identity)
        message = bounded_exception_text(current, limit=_FAILURE_TEXT_LIMIT)
        if len(message) > _FAILURE_TEXT_LIMIT:
            truncated = True
        chain.append(RuntimeFailureCause(bounded_type_name(current, fallback="UnknownError"), message))
        try:
            cause = current.__cause__
            suppressed = current.__suppress_context__
            context = current.__context__
        except BaseException:
            truncated = True
            break
        if cause is not None:
            current = cause
        elif not suppressed:
            current = context
        else:
            current = None
    return RuntimeFailureRecord(operation=operation, chain=tuple(chain), chain_truncated=truncated)


__all__ = (
    "ObservationService",
    "RuntimeFailureCause",
    "RuntimeFailureRecord",
    "RuntimeService",
    "RuntimeServiceError",
    "WorldStateService",
)
