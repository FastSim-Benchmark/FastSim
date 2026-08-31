"""Stable public contracts for Record/Replay supporting services."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from fastsim.control.audit import (
    ControlAuditOverloadPolicy,
    ControlAuditStreamItem,
)
from fastsim.plan import FrozenDict, freeze, thaw

if TYPE_CHECKING:
    from .output import RunOutputCommitReceipt

RUN_LIFECYCLE_SERVICE_KEY = "run.lifecycle"
RUN_LIFECYCLE_SERVICE_ID = "fastsim.run.lifecycle@1"
CONTROL_AUDIT_SERVICE_KEY = "control.audit"
CONTROL_AUDIT_SERVICE_ID = "fastsim.control.audit@1"
EVENT_SUBSCRIBE_SERVICE_KEY = "event.subscribe"
EVENT_SUBSCRIBE_SERVICE_ID = "fastsim.event.subscribe@1"
RUN_MANIFEST_SERVICE_KEY = "run.manifest"
RUN_MANIFEST_SERVICE_ID = "fastsim.run.manifest@1"
RUN_OUTPUT_SERVICE_KEY = "run.output"
RUN_OUTPUT_SERVICE_ID = "fastsim.run.output@1"

RECORD_SERVICE_IDS = MappingProxyType(
    {
        CONTROL_AUDIT_SERVICE_KEY: CONTROL_AUDIT_SERVICE_ID,
        EVENT_SUBSCRIBE_SERVICE_KEY: EVENT_SUBSCRIBE_SERVICE_ID,
        RUN_LIFECYCLE_SERVICE_KEY: RUN_LIFECYCLE_SERVICE_ID,
        RUN_MANIFEST_SERVICE_KEY: RUN_MANIFEST_SERVICE_ID,
        RUN_OUTPUT_SERVICE_KEY: RUN_OUTPUT_SERVICE_ID,
    }
)

_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_REASON = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_SUMMARY_LIMIT_BYTES = 65_536


class RunCompletionOutcome(StrEnum):
    """Caller-authored terminal intent for one Run."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class FinalizerStatus(StrEnum):
    """Portable outcome reported by one data-consumer finalizer."""

    SUCCEEDED = "succeeded"
    DEGRADED = "degraded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunLifecycleContractError(RuntimeError):
    """Stable base error for completion/finalizer protocol violations."""


class RunCompletionConflictError(RunLifecycleContractError):
    """An idempotency key was reused with different completion content."""


class FinalizerRegistrationError(RunLifecycleContractError):
    """A finalizer registration is late, unauthorized, or conflicting."""


class FinalizerResultError(RunLifecycleContractError):
    """A finalizer result is early, mismatched, or conflicting."""


@dataclass(frozen=True, slots=True)
class RunCompletionRequest:
    """Idempotent request to complete the current Run.

    Plugin identity is intentionally absent.  Core replaces caller identity
    with the scoped identity attached to ``run.lifecycle``.
    """

    request_id: str
    outcome: RunCompletionOutcome | str
    reason_code: str
    summary: FrozenDict[str, object] | Mapping[str, object] = field(default_factory=FrozenDict)
    schema: str = field(default="fastsim-run-completion-request/1", init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "request_id", _stable_key(self.request_id, "completion request_id"))
        try:
            outcome = (
                self.outcome if isinstance(self.outcome, RunCompletionOutcome) else RunCompletionOutcome(self.outcome)
            )
        except (TypeError, ValueError) as error:
            raise ValueError("completion outcome must be succeeded, failed, or cancelled") from error
        object.__setattr__(self, "outcome", outcome)
        object.__setattr__(self, "reason_code", _reason_code(self.reason_code, "completion reason_code"))
        object.__setattr__(self, "summary", _portable_summary(self.summary, "completion summary"))


@dataclass(frozen=True, slots=True)
class RunCompletionReceipt:
    """Admission result.  It never contains another plugin's private summary."""

    request_id: str
    requester_instance: str
    completion_sequence: int
    won: bool
    winning_instance: str | None
    winning_sequence: int | None
    schema: str = field(default="fastsim-run-completion-receipt/1", init=False)

    def __post_init__(self) -> None:
        _stable_key(self.request_id, "completion receipt request_id")
        _stable_key(self.requester_instance, "completion receipt requester_instance")
        _positive_int(self.completion_sequence, "completion receipt sequence")
        if type(self.won) is not bool:
            raise TypeError("completion receipt won must be boolean")
        if self.winning_instance is not None:
            _stable_key(self.winning_instance, "completion receipt winning_instance")
        if self.winning_sequence is not None:
            _positive_int(self.winning_sequence, "completion receipt winning_sequence")
        if (self.winning_instance is None) != (self.winning_sequence is None):
            raise ValueError("completion receipt winning identity and sequence must be present together")
        if self.won and (
            self.winning_instance != self.requester_instance or self.winning_sequence != self.completion_sequence
        ):
            raise ValueError("a winning completion receipt must identify itself")
        if not self.won and self.winning_sequence is None:
            raise ValueError("a losing completion receipt must identify the immutable earlier winner")
        if not self.won and self.winning_sequence is not None and self.winning_sequence >= self.completion_sequence:
            raise ValueError("a losing completion receipt must identify an earlier winning sequence")


@dataclass(frozen=True, slots=True)
class RunCompletionWinner:
    request_id: str
    requester_instance: str
    completion_sequence: int
    outcome: RunCompletionOutcome | str
    reason_code: str
    summary: FrozenDict[str, object] | Mapping[str, object]
    schema: str = field(default="fastsim-run-completion-winner/1", init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "request_id", _stable_key(self.request_id, "completion winner request_id"))
        object.__setattr__(
            self,
            "requester_instance",
            _stable_key(self.requester_instance, "completion winner requester_instance"),
        )
        _positive_int(self.completion_sequence, "completion winner sequence")
        try:
            outcome = (
                self.outcome if isinstance(self.outcome, RunCompletionOutcome) else RunCompletionOutcome(self.outcome)
            )
        except (TypeError, ValueError) as error:
            raise ValueError("completion winner outcome is invalid") from error
        object.__setattr__(self, "outcome", outcome)
        object.__setattr__(self, "reason_code", _reason_code(self.reason_code, "completion winner reason_code"))
        object.__setattr__(self, "summary", _portable_summary(self.summary, "completion winner summary"))


@dataclass(frozen=True, slots=True)
class FinalizerRegistrationRequest:
    finalizer_id: str
    required: bool
    requested_timeout_s: float
    schema: str = field(default="fastsim-plugin-finalizer-registration/1", init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "finalizer_id", _stable_key(self.finalizer_id, "finalizer_id"))
        if type(self.required) is not bool:
            raise TypeError("finalizer required must be boolean")
        object.__setattr__(
            self,
            "requested_timeout_s",
            _positive_seconds(self.requested_timeout_s, "finalizer requested_timeout_s"),
        )


@dataclass(frozen=True, slots=True)
class FinalizerResult:
    finalizer_id: str
    status: FinalizerStatus | str
    reason_code: str
    summary: FrozenDict[str, object] | Mapping[str, object] = field(default_factory=FrozenDict)
    output_commit_receipts: tuple[RunOutputCommitReceipt, ...] = ()
    schema: str = field(default="fastsim-plugin-finalizer-result/1", init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "finalizer_id", _stable_key(self.finalizer_id, "finalizer result id"))
        try:
            status = self.status if isinstance(self.status, FinalizerStatus) else FinalizerStatus(self.status)
        except (TypeError, ValueError) as error:
            raise ValueError("finalizer status is invalid") from error
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "reason_code", _reason_code(self.reason_code, "finalizer reason_code"))
        object.__setattr__(self, "summary", _portable_summary(self.summary, "finalizer summary"))
        receipts = self.output_commit_receipts
        from .output import RunOutputCommitReceipt as _RunOutputCommitReceipt

        if type(receipts) is not tuple or any(type(item) is not _RunOutputCommitReceipt for item in receipts):
            raise TypeError("output_commit_receipts must be a tuple of RunOutputCommitReceipt values")


@dataclass(frozen=True, slots=True)
class FinalizerCompletionReceipt:
    finalizer_id: str
    instance: str
    result_sequence: int
    accepted: bool = True
    schema: str = field(default="fastsim-plugin-finalizer-completion-receipt/1", init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "finalizer_id", _stable_key(self.finalizer_id, "finalizer receipt id"))
        object.__setattr__(self, "instance", _stable_key(self.instance, "finalizer receipt instance"))
        _positive_int(self.result_sequence, "finalizer receipt result_sequence")
        if type(self.accepted) is not bool:
            raise TypeError("finalizer receipt accepted must be boolean")
        if not self.accepted:
            raise ValueError("a finalizer completion receipt must represent an accepted result")


@dataclass(frozen=True, slots=True)
class FinalizerSnapshot:
    finalizer_id: str
    instance: str
    required: bool
    requested_timeout_s: float
    effective_timeout_s: float
    active: bool
    result: FinalizerResult | None
    schema: str = field(default="fastsim-plugin-finalizer-snapshot/1", init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "finalizer_id", _stable_key(self.finalizer_id, "finalizer snapshot id"))
        object.__setattr__(self, "instance", _stable_key(self.instance, "finalizer snapshot instance"))
        if type(self.required) is not bool:
            raise TypeError("finalizer snapshot required must be boolean")
        requested = _positive_seconds(self.requested_timeout_s, "finalizer snapshot requested_timeout_s")
        effective = _non_negative_seconds(self.effective_timeout_s, "finalizer snapshot effective_timeout_s")
        if effective > requested:
            raise ValueError("finalizer effective timeout cannot exceed its requested timeout")
        object.__setattr__(self, "requested_timeout_s", requested)
        object.__setattr__(self, "effective_timeout_s", effective)
        if type(self.active) is not bool:
            raise TypeError("finalizer snapshot active must be boolean")
        if self.result is not None:
            if type(self.result) is not FinalizerResult:
                raise TypeError("finalizer snapshot result must be an exact FinalizerResult or None")
            if self.result.finalizer_id != self.finalizer_id:
                raise ValueError("finalizer snapshot result id does not match the registered finalizer")
            if not self.active:
                raise ValueError("an inactive finalizer cannot have a terminal result")


@dataclass(frozen=True, slots=True)
class TerminalSemanticCut:
    """Terminal fences for each selected globally ordered source.

    ``observation_sequence`` identifies the active mutually exclusive
    observation capture lane: legacy snapshot/barrier sequence when no locked
    explicit demand exists, or channel/barrier ``capture_sequence`` when it
    does.  Consumers must not assume it is always a snapshot sequence.
    """

    run_id: str
    record_sequence: int
    lifecycle_sequence: int
    control_audit_sequence: int
    plugin_event_sequence: int
    observation_sequence: int
    media_sequence: int = 0
    fluid_audit_sequence: int = 0
    render_state_sequence: int = 0
    schema: str = field(default="fastsim-terminal-semantic-cut/1", init=False)

    def __post_init__(self) -> None:
        _stable_key(self.run_id, "terminal cut run_id")
        for name in (
            "record_sequence",
            "control_audit_sequence",
            "plugin_event_sequence",
            "observation_sequence",
            "media_sequence",
            "fluid_audit_sequence",
            "render_state_sequence",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"terminal cut {name} must be a non-negative exact integer")
        _positive_int(self.lifecycle_sequence, "terminal cut lifecycle_sequence")


@dataclass(frozen=True, slots=True)
class RunFinalOutcome:
    outcome: RunCompletionOutcome | str
    reason_code: str
    stop_reason: str
    degraded: bool
    source: str
    required_finalizer_failures: tuple[str, ...] = ()
    optional_finalizer_failures: tuple[str, ...] = ()
    schema: str = field(default="fastsim-run-final-outcome/1", init=False)

    def __post_init__(self) -> None:
        try:
            outcome = (
                self.outcome if isinstance(self.outcome, RunCompletionOutcome) else RunCompletionOutcome(self.outcome)
            )
        except (TypeError, ValueError) as error:
            raise ValueError("final outcome is invalid") from error
        object.__setattr__(self, "outcome", outcome)
        object.__setattr__(self, "reason_code", _reason_code(self.reason_code, "final outcome reason_code"))
        if type(self.stop_reason) is not str or self.stop_reason not in {
            "completed",
            "failed",
            "superseded",
            "runtime_stopped",
        }:
            raise ValueError("final outcome stop_reason is invalid")
        if type(self.degraded) is not bool:
            raise TypeError("final outcome degraded must be boolean")
        if type(self.source) is not str or self.source not in {
            "runtime_core",
            "required_finalizer",
            "completion_request",
            "user_api",
        }:
            raise ValueError("final outcome source is invalid")
        required = _failure_keys(self.required_finalizer_failures, "required finalizer failures")
        optional = _failure_keys(self.optional_finalizer_failures, "optional finalizer failures")
        object.__setattr__(self, "required_finalizer_failures", required)
        object.__setattr__(self, "optional_finalizer_failures", optional)
        if self.degraded != bool(optional):
            raise ValueError("final outcome degraded must exactly reflect optional finalizer failures")
        expected_stop = {
            RunCompletionOutcome.SUCCEEDED: "completed",
            RunCompletionOutcome.FAILED: "failed",
            RunCompletionOutcome.CANCELLED: "superseded",
        }[outcome]
        if self.source == "user_api":
            expected_stop = "runtime_stopped"
            if outcome is not RunCompletionOutcome.CANCELLED:
                raise ValueError("user_api final outcome must be cancelled")
        if self.stop_reason != expected_stop:
            raise ValueError("final outcome stop_reason does not match its outcome and source")
        if self.source in {"runtime_core", "required_finalizer"} and outcome is not RunCompletionOutcome.FAILED:
            raise ValueError("fatal final outcome sources must report failed")
        if self.source == "required_finalizer" and not required:
            raise ValueError("required_finalizer source requires at least one required finalizer failure")


@dataclass(frozen=True, slots=True)
class RunCompletionSnapshot:
    state: str
    winner: RunCompletionWinner | None
    finalizers: tuple[FinalizerSnapshot, ...]
    terminal_cut: TerminalSemanticCut | None
    final_outcome: RunFinalOutcome | None
    schema: str = field(default="fastsim-run-completion-snapshot/1", init=False)

    def __post_init__(self) -> None:
        if type(self.state) is not str or self.state not in {"open", "completing", "terminal"}:
            raise ValueError("completion snapshot state is invalid")
        if self.winner is not None and type(self.winner) is not RunCompletionWinner:
            raise TypeError("completion snapshot winner must be an exact RunCompletionWinner or None")
        if type(self.finalizers) is not tuple or any(type(item) is not FinalizerSnapshot for item in self.finalizers):
            raise TypeError("completion snapshot finalizers must be a tuple of FinalizerSnapshot values")
        identities = tuple((item.instance, item.finalizer_id) for item in self.finalizers)
        if len(set(identities)) != len(identities):
            raise ValueError("completion snapshot finalizers must have unique scoped identities")
        if self.terminal_cut is not None and type(self.terminal_cut) is not TerminalSemanticCut:
            raise TypeError("completion snapshot terminal_cut must be an exact TerminalSemanticCut or None")
        if self.final_outcome is not None and type(self.final_outcome) is not RunFinalOutcome:
            raise TypeError("completion snapshot final_outcome must be an exact RunFinalOutcome or None")
        if self.state == "open" and (
            self.winner is not None or self.terminal_cut is not None or self.final_outcome is not None
        ):
            raise ValueError("an open completion snapshot cannot contain terminal state")
        if self.state != "terminal" and self.final_outcome is not None:
            raise ValueError("only a terminal completion snapshot may contain a final outcome")
        if self.state == "terminal" and self.final_outcome is None:
            raise ValueError("a terminal completion snapshot requires a final outcome")


@dataclass(frozen=True, slots=True)
class RunTerminalPolicy:
    """Trusted launch policy; never compiled from scenario or plugin config."""

    global_deadline_s: float = 120.0
    per_consumer_cap_s: float = 60.0
    cleanup_reserve_s: float = 10.0

    def __post_init__(self) -> None:
        for name in ("global_deadline_s", "per_consumer_cap_s", "cleanup_reserve_s"):
            object.__setattr__(self, name, _positive_seconds(getattr(self, name), name))
        if self.cleanup_reserve_s >= self.global_deadline_s:
            raise ValueError("cleanup_reserve_s must be smaller than global_deadline_s")


@runtime_checkable
class ScopedFinalizerHandle(Protocol):
    """Process-local finalizer completion capability."""

    @property
    def finalizer_id(self) -> str: ...

    @property
    def effective_timeout_s(self) -> float: ...

    def complete(self, result: FinalizerResult) -> FinalizerCompletionReceipt: ...


@runtime_checkable
class ScopedControlAuditSubscription(Protocol):
    """Bounded, revocable subscription to the portable control audit stream."""

    @property
    def closed(self) -> bool: ...

    @property
    def queued_items(self) -> int: ...

    @property
    def queued_bytes(self) -> int: ...

    @property
    def dropped_items(self) -> int: ...

    @property
    def dropped_bytes(self) -> int: ...

    def get(self, timeout: float | None = None) -> ControlAuditStreamItem: ...

    async def get_async(self, timeout: float | None = None) -> ControlAuditStreamItem: ...

    def close(self) -> None: ...


@runtime_checkable
class ControlAuditService(Protocol):
    """Capability-scoped access to authored and applied control evidence."""

    @property
    def service_id(self) -> str: ...

    def subscribe(
        self,
        capacity: int = 1024,
        max_item_bytes: int = 1_048_576,
        overload: ControlAuditOverloadPolicy | str = ControlAuditOverloadPolicy.FAIL_RUN,
    ) -> ScopedControlAuditSubscription: ...


@runtime_checkable
class RunLifecycleSubscription(Protocol):
    """Bounded, revocable stream of portable run-lifecycle envelopes."""

    @property
    def closed(self) -> bool: ...

    @property
    def dropped(self) -> int: ...

    def get(self, timeout: float | None = None) -> object: ...

    async def get_async(self, timeout: float | None = None) -> object: ...

    def close(self) -> None: ...


@runtime_checkable
class RunLifecycleService(Protocol):
    """Scoped lifecycle view plus completion/finalizer admission."""

    @property
    def service_id(self) -> str: ...

    @property
    def snapshot(self) -> object: ...

    def request_completion(self, request: RunCompletionRequest) -> RunCompletionReceipt: ...

    def register_finalizer(self, request: FinalizerRegistrationRequest) -> ScopedFinalizerHandle: ...

    def subscribe(
        self,
        capacity: int = 64,
        max_item_bytes: int = 1_048_576,
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
    ) -> RunLifecycleSubscription: ...


def _stable_key(value: object, label: str) -> str:
    if type(value) is not str or _KEY.fullmatch(value) is None:
        raise ValueError(f"{label} must be stable ASCII with at most 128 characters")
    return str(value)


def _reason_code(value: object, label: str) -> str:
    if type(value) is not str or _REASON.fullmatch(value) is None:
        raise ValueError(f"{label} must be an uppercase stable reason code")
    return str(value)


def _positive_int(value: object, label: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{label} must be a positive exact integer")
    return value


def _positive_seconds(value: object, label: str) -> float:
    if type(value) not in {int, float}:
        raise TypeError(f"{label} must be numeric")
    result = float(value)
    if not math.isfinite(result) or result <= 0.0:
        raise ValueError(f"{label} must be finite and positive")
    return result


def _non_negative_seconds(value: object, label: str) -> float:
    if type(value) not in {int, float}:
        raise TypeError(f"{label} must be numeric")
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{label} must be finite and non-negative")
    return result


def _failure_keys(value: object, label: str) -> tuple[str, ...]:
    if type(value) is not tuple:
        raise TypeError(f"{label} must be a tuple")
    keys = tuple(_stable_key(item, label) for item in value)
    if len(set(keys)) != len(keys):
        raise ValueError(f"{label} must not contain duplicates")
    return keys


def _portable_summary(value: object, label: str) -> FrozenDict[str, object]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{label} must be a portable mapping")
    frozen = freeze(value)
    if not isinstance(frozen, FrozenDict):
        raise TypeError(f"{label} must freeze to a mapping")
    encoded = json.dumps(thaw(frozen), ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(encoded) > _SUMMARY_LIMIT_BYTES:
        raise ValueError(f"{label} exceeds {_SUMMARY_LIMIT_BYTES} UTF-8 bytes")
    return frozen


@runtime_checkable
class PluginEventSubscriptionService(Protocol):
    """Bounded, revocable stream of portable plugin-event envelopes."""

    @property
    def closed(self) -> bool: ...

    @property
    def dropped(self) -> int: ...

    def get(self, timeout: float | None = None) -> object: ...

    async def get_async(self, timeout: float | None = None) -> object: ...

    def close(self) -> None: ...


@runtime_checkable
class EventSubscribeService(Protocol):
    """Topic-filtered event view with optional ordered-history bootstrap."""

    @property
    def service_id(self) -> str: ...

    def subscribe(
        self,
        capacity: int = 64,
        max_item_bytes: int = 1_048_576,
        overload: str = "drop_oldest",
        topics: tuple[str, ...] = (),
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
    ) -> PluginEventSubscriptionService: ...


__all__ = (
    "CONTROL_AUDIT_SERVICE_ID",
    "CONTROL_AUDIT_SERVICE_KEY",
    "EVENT_SUBSCRIBE_SERVICE_ID",
    "EVENT_SUBSCRIBE_SERVICE_KEY",
    "RECORD_SERVICE_IDS",
    "RUN_LIFECYCLE_SERVICE_ID",
    "RUN_LIFECYCLE_SERVICE_KEY",
    "RUN_MANIFEST_SERVICE_ID",
    "RUN_MANIFEST_SERVICE_KEY",
    "RUN_OUTPUT_SERVICE_ID",
    "RUN_OUTPUT_SERVICE_KEY",
    "ControlAuditService",
    "EventSubscribeService",
    "FinalizerCompletionReceipt",
    "FinalizerRegistrationError",
    "FinalizerRegistrationRequest",
    "FinalizerResult",
    "FinalizerResultError",
    "FinalizerSnapshot",
    "FinalizerStatus",
    "PluginEventSubscriptionService",
    "RunCompletionConflictError",
    "RunCompletionOutcome",
    "RunCompletionReceipt",
    "RunCompletionRequest",
    "RunCompletionSnapshot",
    "RunCompletionWinner",
    "RunFinalOutcome",
    "RunLifecycleContractError",
    "RunLifecycleService",
    "RunLifecycleSubscription",
    "RunTerminalPolicy",
    "ScopedControlAuditSubscription",
    "ScopedFinalizerHandle",
    "TerminalSemanticCut",
)
