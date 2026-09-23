"""Application-owned Run completion and data-consumer finalizer coordination."""

from __future__ import annotations

import asyncio
import contextvars
import math
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from fastsim.api.recording import (
    FinalizerCompletionReceipt,
    FinalizerRegistrationError,
    FinalizerRegistrationRequest,
    FinalizerResult,
    FinalizerResultError,
    FinalizerSnapshot,
    FinalizerStatus,
    RunCompletionConflictError,
    RunCompletionOutcome,
    RunCompletionReceipt,
    RunCompletionRequest,
    RunCompletionSnapshot,
    RunCompletionWinner,
    RunFinalOutcome,
    RunLifecycleContractError,
    RunTerminalPolicy,
    ScopedFinalizerHandle,
    TerminalSemanticCut,
)


class _RevocationPort(Protocol):
    def require_active(self, service_id: str) -> None: ...


@dataclass(slots=True)
class _CompletionAdmission:
    request: RunCompletionRequest
    receipt: RunCompletionReceipt


@dataclass(slots=True)
class _FinalizerEntry:
    instance: str
    request: FinalizerRegistrationRequest
    handle: _ScopedFinalizerHandle
    effective_timeout_s: float
    active: bool = False
    result: FinalizerResult | None = None
    receipt: FinalizerCompletionReceipt | None = None


class _ScopedFinalizerHandle:
    """Opaque non-picklable capability returned to exactly one plugin grant."""

    __slots__ = ("_coordinator", "_finalizer_id", "_instance", "_service_id", "_token")

    def __init__(
        self,
        coordinator: RunTerminalCoordinator,
        *,
        instance: str,
        finalizer_id: str,
        token: _RevocationPort,
        service_id: str,
    ) -> None:
        self._coordinator = coordinator
        self._instance = instance
        self._finalizer_id = finalizer_id
        self._token = token
        self._service_id = service_id

    @property
    def finalizer_id(self) -> str:
        return self._finalizer_id

    @property
    def effective_timeout_s(self) -> float:
        self._token.require_active(self._service_id)
        return self._coordinator.finalizer_effective_timeout(self._instance, self._finalizer_id)

    def complete(self, result: FinalizerResult) -> FinalizerCompletionReceipt:
        self._token.require_active(self._service_id)
        return self._coordinator.complete_finalizer(self._instance, self._finalizer_id, result)

    def __reduce__(self):
        raise TypeError("ScopedFinalizerHandle is a process-local capability and cannot be pickled")

    def __reduce_ex__(self, protocol: int):
        del protocol
        raise TypeError("ScopedFinalizerHandle is a process-local capability and cannot be pickled")


class RunTerminalCoordinator:
    """Thread-safe admission state; orchestration remains on the app loop."""

    __slots__ = (
        "_admissions",
        "_cleanup_reserve_s",
        "_completion_sequence",
        "_deadline",
        "_fatal_reason",
        "_final_outcome",
        "_finalizer_result_sequence",
        "_finalizers",
        "_lock",
        "_loop",
        "_plan_digest",
        "_policy",
        "_registration_open",
        "_run_id",
        "_schedule_winner",
        "_state",
        "_terminal_cut",
        "_terminal_started",
        "_winner",
    )

    def __init__(
        self,
        *,
        run_id: str,
        plan_digest: str,
        policy: RunTerminalPolicy,
        schedule_winner: Callable[[], None],
    ) -> None:
        if type(run_id) is not str or not run_id:
            raise TypeError("terminal coordinator run_id must be non-empty")
        if type(plan_digest) is not str or len(plan_digest) != 64:
            raise TypeError("terminal coordinator plan_digest must be SHA-256")
        if type(policy) is not RunTerminalPolicy:
            raise TypeError("terminal coordinator policy must be exact RunTerminalPolicy")
        if not callable(schedule_winner):
            raise TypeError("terminal coordinator schedule_winner must be callable")
        self._loop = asyncio.get_running_loop()
        self._run_id = run_id
        self._plan_digest = plan_digest
        self._policy = policy
        self._schedule_winner = schedule_winner
        self._lock = threading.RLock()
        self._completion_sequence = 0
        self._finalizer_result_sequence = 0
        self._admissions: dict[tuple[str, str], _CompletionAdmission] = {}
        self._winner: RunCompletionWinner | None = None
        self._registration_open = True
        self._terminal_started = False
        self._deadline = math.inf
        self._cleanup_reserve_s = policy.cleanup_reserve_s
        self._state = "open"
        self._fatal_reason: str | None = None
        self._finalizers: OrderedDict[tuple[str, str], _FinalizerEntry] = OrderedDict()
        self._terminal_cut: TerminalSemanticCut | None = None
        self._final_outcome: RunFinalOutcome | None = None

    @property
    def policy(self) -> RunTerminalPolicy:
        return self._policy

    @property
    def cleanup_reserve_s(self) -> float:
        """Cleanup share of the admitted total budget, frozen at terminal entry."""

        with self._lock:
            return self._cleanup_reserve_s

    @property
    def deadline(self) -> float:
        with self._lock:
            return self._deadline

    @property
    def winner(self) -> RunCompletionWinner | None:
        with self._lock:
            return self._winner

    @property
    def final_outcome(self) -> RunFinalOutcome | None:
        with self._lock:
            return self._final_outcome

    @property
    def fatal_reason(self) -> str | None:
        with self._lock:
            return self._fatal_reason

    def request_completion(self, instance: str, request: RunCompletionRequest) -> RunCompletionReceipt:
        if type(instance) is not str or not instance:
            raise TypeError("completion requester instance must be non-empty")
        if type(request) is not RunCompletionRequest:
            raise TypeError("request_completion requires an exact RunCompletionRequest")
        schedule = False
        with self._lock:
            key = (instance, request.request_id)
            existing = self._admissions.get(key)
            if existing is not None:
                if existing.request != request:
                    self._fatal_reason = "COMPLETION_IDEMPOTENCY_CONFLICT"
                    raise RunCompletionConflictError(
                        "completion request_id was reused with different immutable content"
                    ) from None
                return existing.receipt
            if self._winner is None and (self._terminal_started or self._final_outcome is not None):
                raise RunLifecycleContractError("completion admission is closed") from None
            self._completion_sequence += 1
            sequence = self._completion_sequence
            won = self._winner is None and not self._terminal_started and self._final_outcome is None
            if won:
                self._winner = RunCompletionWinner(
                    request_id=request.request_id,
                    requester_instance=instance,
                    completion_sequence=sequence,
                    outcome=request.outcome,
                    reason_code=request.reason_code,
                    summary=request.summary,
                )
                self._state = "completing"
                schedule = True
            winner = self._winner
            receipt = RunCompletionReceipt(
                request_id=request.request_id,
                requester_instance=instance,
                completion_sequence=sequence,
                won=won,
                winning_instance=None if winner is None else winner.requester_instance,
                winning_sequence=None if winner is None else winner.completion_sequence,
            )
            self._admissions[key] = _CompletionAdmission(request, receipt)
        if schedule:
            self._schedule_in_clean_context()
        return receipt

    def register_finalizer(
        self,
        instance: str,
        role: str,
        request: FinalizerRegistrationRequest,
        *,
        token: _RevocationPort,
        service_id: str,
    ) -> ScopedFinalizerHandle:
        if role != "data_consumer":
            raise FinalizerRegistrationError("only data_consumer plugins may register finalizers") from None
        if type(request) is not FinalizerRegistrationRequest:
            raise TypeError("register_finalizer requires an exact FinalizerRegistrationRequest")
        with self._lock:
            if not self._registration_open:
                raise FinalizerRegistrationError("finalizers may only be registered during plugin prepare") from None
            key = (instance, request.finalizer_id)
            existing = self._finalizers.get(key)
            if existing is not None:
                if existing.request != request:
                    self._fatal_reason = "FINALIZER_REGISTRATION_CONFLICT"
                    raise FinalizerRegistrationError(
                        "finalizer_id was reused with different immutable registration content"
                    ) from None
                return existing.handle
            configured = min(request.requested_timeout_s, self._policy.per_consumer_cap_s)
            handle = _ScopedFinalizerHandle(
                self,
                instance=instance,
                finalizer_id=request.finalizer_id,
                token=token,
                service_id=service_id,
            )
            self._finalizers[key] = _FinalizerEntry(
                instance=instance,
                request=request,
                handle=handle,
                effective_timeout_s=configured,
            )
            return handle

    def close_registration(self) -> None:
        with self._lock:
            self._registration_open = False

    def begin_terminal(self, requested_timeout_s: float | None = None) -> float:
        """Linearize the one global deadline exactly once."""

        with self._lock:
            if not self._terminal_started:
                budget = self._policy.global_deadline_s
                if requested_timeout_s is not None:
                    if type(requested_timeout_s) not in {int, float}:
                        raise TypeError("terminal timeout must be numeric or None")
                    requested = float(requested_timeout_s)
                    if not math.isfinite(requested) or requested < 0.0:
                        raise ValueError("terminal timeout must be finite and non-negative")
                    budget = min(budget, requested)
                # Preserve the configured cleanup fraction when a caller caps
                # the total budget; an absolute reserve could consume it all.
                self._cleanup_reserve_s = (
                    self._policy.cleanup_reserve_s * budget / self._policy.global_deadline_s
                )
                self._deadline = time.monotonic() + budget
                self._terminal_started = True
                self._registration_open = False
                self._state = "completing"
            return self._deadline

    def mark_fatal(self, reason_code: str) -> None:
        if type(reason_code) is not str or not reason_code:
            raise TypeError("fatal reason_code must be non-empty")
        with self._lock:
            self._fatal_reason = reason_code

    def activate_finalizers(self) -> None:
        with self._lock:
            now = time.monotonic()
            usable = max(0.0, self._deadline - now - self._cleanup_reserve_s)
            for entry in self._finalizers.values():
                entry.effective_timeout_s = min(
                    entry.request.requested_timeout_s,
                    self._policy.per_consumer_cap_s,
                    usable,
                )
                entry.active = True

    def finalizer_timeouts_by_instance(self) -> dict[str, float]:
        with self._lock:
            timeouts: dict[str, float] = {}
            for entry in self._finalizers.values():
                current = timeouts.get(entry.instance)
                if current is None or entry.effective_timeout_s < current:
                    timeouts[entry.instance] = entry.effective_timeout_s
            return timeouts

    def has_finalizer(self, instance: str) -> bool:
        with self._lock:
            return any(entry.instance == instance for entry in self._finalizers.values())

    def finalizer_effective_timeout(self, instance: str, finalizer_id: str) -> float:
        with self._lock:
            entry = self._finalizers.get((instance, finalizer_id))
            if entry is None:
                raise FinalizerResultError("finalizer handle is unknown") from None
            return entry.effective_timeout_s

    def complete_finalizer(
        self,
        instance: str,
        finalizer_id: str,
        result: FinalizerResult,
    ) -> FinalizerCompletionReceipt:
        if type(result) is not FinalizerResult:
            raise TypeError("finalizer completion requires an exact FinalizerResult")
        with self._lock:
            entry = self._finalizers.get((instance, finalizer_id))
            if entry is None:
                raise FinalizerResultError("finalizer handle is unknown") from None
            if not entry.active:
                raise FinalizerResultError("finalizer handle is not active") from None
            if result.finalizer_id != finalizer_id:
                raise FinalizerResultError("finalizer result id does not match its scoped handle") from None
            for output in result.output_commit_receipts:
                if output.run_id != self._run_id or output.plugin_instance != instance:
                    raise FinalizerResultError(
                        "finalizer output receipt is outside the scoped run/plugin identity"
                    ) from None
            if entry.result is not None:
                if entry.result == result:
                    assert entry.receipt is not None
                    return entry.receipt
                self._fatal_reason = "FINALIZER_RESULT_CONFLICT"
                raise FinalizerResultError(
                    "a finalizer submitted conflicting results for one idempotency key"
                ) from None
            self._finalizer_result_sequence += 1
            receipt = FinalizerCompletionReceipt(
                finalizer_id=finalizer_id,
                instance=instance,
                result_sequence=self._finalizer_result_sequence,
            )
            entry.result = result
            entry.receipt = receipt
            return receipt

    def synthesize_unfinished(self, instance: str, reason_code: str) -> None:
        with self._lock:
            for entry in self._finalizers.values():
                if entry.instance != instance or entry.result is not None:
                    continue
                self._finalizer_result_sequence += 1
                entry.result = FinalizerResult(
                    finalizer_id=entry.request.finalizer_id,
                    status=FinalizerStatus.FAILED,
                    reason_code=reason_code,
                    summary={},
                )
                entry.receipt = FinalizerCompletionReceipt(
                    finalizer_id=entry.request.finalizer_id,
                    instance=instance,
                    result_sequence=self._finalizer_result_sequence,
                )

    def set_terminal_cut(self, cut: TerminalSemanticCut) -> None:
        if type(cut) is not TerminalSemanticCut:
            raise TypeError("terminal cut must be an exact TerminalSemanticCut")
        if cut.run_id != self._run_id:
            raise ValueError("terminal cut run_id does not match its coordinator")
        with self._lock:
            if self._terminal_cut is not None and self._terminal_cut != cut:
                self._fatal_reason = "TERMINAL_CUT_CONFLICT"
                raise RuntimeError("TerminalSemanticCut is immutable once published")
            self._terminal_cut = cut

    def preview_outcome(self, *, user_reason_code: str = "RUNTIME_STOPPED") -> RunFinalOutcome:
        """Compute an immutable candidate without making it externally final."""

        with self._lock:
            if self._final_outcome is not None:
                return self._final_outcome
            return self._build_outcome_locked(user_reason_code)

    def finalize_outcome(
        self,
        *,
        user_reason_code: str = "RUNTIME_STOPPED",
        expected: RunFinalOutcome | None = None,
    ) -> RunFinalOutcome:
        with self._lock:
            if self._final_outcome is not None:
                if expected is not None and self._final_outcome != expected:
                    raise RuntimeError("final outcome differs from the published candidate")
                return self._final_outcome
            candidate = self._build_outcome_locked(user_reason_code)
            if expected is not None:
                if type(expected) is not RunFinalOutcome:
                    raise TypeError("expected final outcome must be an exact RunFinalOutcome or None")
                if candidate != expected:
                    raise RuntimeError("final outcome changed before publication could commit")
            self._final_outcome = candidate
            self._state = "terminal"
            return self._final_outcome

    def _build_outcome_locked(self, user_reason_code: str) -> RunFinalOutcome:
        required_failures: list[str] = []
        optional_failures: list[str] = []
        for entry in self._finalizers.values():
            result = entry.result
            unsuccessful = result is None or result.status is not FinalizerStatus.SUCCEEDED
            if not unsuccessful:
                continue
            target = required_failures if entry.request.required else optional_failures
            target.append(f"{entry.instance}/{entry.request.finalizer_id}")
        winner = self._winner
        if self._fatal_reason is not None:
            outcome = RunCompletionOutcome.FAILED
            reason = self._fatal_reason
            source = "runtime_core"
        elif required_failures:
            outcome = RunCompletionOutcome.FAILED
            reason = "REQUIRED_FINALIZER_FAILED"
            source = "required_finalizer"
        elif winner is not None:
            outcome = winner.outcome
            reason = winner.reason_code
            source = "completion_request"
        else:
            outcome = RunCompletionOutcome.CANCELLED
            reason = user_reason_code
            source = "user_api"
        stop_reason = {
            RunCompletionOutcome.SUCCEEDED: "completed",
            RunCompletionOutcome.FAILED: "failed",
            RunCompletionOutcome.CANCELLED: "superseded",
        }[outcome]
        if winner is None and source == "user_api":
            stop_reason = "runtime_stopped"
        return RunFinalOutcome(
            outcome=outcome,
            reason_code=reason,
            stop_reason=stop_reason,
            degraded=bool(optional_failures),
            source=source,
            required_finalizer_failures=tuple(required_failures),
            optional_finalizer_failures=tuple(optional_failures),
        )

    def snapshot(self) -> RunCompletionSnapshot:
        with self._lock:
            finalizers = tuple(
                FinalizerSnapshot(
                    finalizer_id=entry.request.finalizer_id,
                    instance=entry.instance,
                    required=entry.request.required,
                    requested_timeout_s=entry.request.requested_timeout_s,
                    effective_timeout_s=entry.effective_timeout_s,
                    active=entry.active,
                    result=entry.result,
                )
                for entry in self._finalizers.values()
            )
            return RunCompletionSnapshot(
                state=self._state,
                winner=self._winner,
                finalizers=finalizers,
                terminal_cut=self._terminal_cut,
                final_outcome=self._final_outcome,
            )

    def _schedule_in_clean_context(self) -> None:
        def invoke() -> None:
            self._schedule_winner()

        self._loop.call_soon_threadsafe(invoke, context=contextvars.Context())


__all__ = ("RunTerminalCoordinator",)
