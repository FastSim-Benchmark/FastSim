"""Typed failures exposed by the backend-neutral control boundary."""

from __future__ import annotations

from dataclasses import dataclass

from fastsim.runtime.errors import RuntimeGenerationChangedError

_FAILURE_CHAIN_LIMIT = 16
_FAILURE_TEXT_LIMIT = 4096
_FAILURE_TYPE_TEXT_LIMIT = 256


@dataclass(frozen=True, slots=True)
class ControlFailureCause:
    """One portable exception identity retained at the public control boundary."""

    error_type: str
    message: str


@dataclass(frozen=True, slots=True)
class ControlFailureRecord:
    """Portable control failure with no exception or simulator object references."""

    operation: str
    chain: tuple[ControlFailureCause, ...]
    chain_truncated: bool = False


class ControlError(RuntimeError):
    """Base class for deterministic control failures."""


class ControlValidationError(ControlError, ValueError):
    """A control value violates the public immutable contract."""


class UnknownCommandSpaceError(ControlValidationError):
    """A command-space identifier is not registered."""


class UnknownControllerError(ControlValidationError):
    """A controller identifier is not registered."""


class UnsupportedControlError(ControlValidationError):
    """A controller or actuation port cannot provide a requested capability."""


class ControlQueueFullError(ControlError):
    """The bounded chunk admission queue has no capacity."""


class ControlAuditOverflowError(ControlError):
    """A bounded control-audit subscription cannot preserve its required stream."""


class ControlAuditSubscriptionClosedError(ControlError):
    """A control-audit subscription is closed and has no retained item left."""


class ControlSessionError(ControlError):
    """A control session is unknown, closed, stale, or outside its scope."""


class ControlLeaseError(ControlError):
    """An atomic actuator-resource lease cannot be acquired or retained."""


class ControlGenerationError(ControlError):
    """A session/chunk is stale or a queued operation crossed a Runtime reset."""


class WorldDependencyError(ControlError):
    """The authoritative world dependency is missing or changed."""


class ChunkExpiredError(ControlError):
    """A chunk is no longer valid on the simulation clock."""


class ChunkCancelledError(ControlError):
    """A chunk was cancelled at an authority tick boundary."""


class ChunkPreemptedError(ControlError):
    """A stronger session preempted a chunk at an authority tick boundary."""


class ControlRuntimeClosedError(ControlError):
    """The Runtime terminated before control work could finish."""


class ControlRunCompletingError(ControlError):
    """The Run completion gate no longer admits sessions or chunks."""


class ControlBackendError(ControlError):
    """The narrow authority actuation port rejected or failed an application."""


class ControlServiceError(ControlError):
    """Unexpected public-control failure represented only by portable values."""

    def __init__(self, failure: ControlFailureRecord) -> None:
        self.failure = failure
        head = failure.chain[0] if failure.chain else ControlFailureCause("UnknownError", "control operation failed")
        super().__init__(f"{failure.operation}: {head.error_type}: {head.message}")


class ControllerLifecycleError(ControlError):
    """One or more controllers failed lifecycle cleanup after all were attempted."""

    def __init__(self, operation: str, failures: tuple[tuple[str, BaseException], ...]):
        if not failures:
            raise ValueError("controller lifecycle failure requires at least one cause")
        self.operation = operation
        self.failures = failures
        summary = ", ".join(
            f"{controller_id}: {_bounded_exception_type_name(error)[0]}" for controller_id, error in failures
        )
        super().__init__(f"controller lifecycle {operation} failed for [{summary}]")


class ControlTicketTimeoutError(ControlError):
    """A caller wait deadline elapsed without mutating chunk execution."""


_SIMPLE_PUBLIC_ERROR_TYPES = (
    ChunkCancelledError,
    ChunkExpiredError,
    ChunkPreemptedError,
    ControlBackendError,
    ControlAuditOverflowError,
    ControlAuditSubscriptionClosedError,
    ControlError,
    ControlGenerationError,
    ControlLeaseError,
    ControlQueueFullError,
    ControlRunCompletingError,
    ControlRuntimeClosedError,
    ControlSessionError,
    ControlTicketTimeoutError,
    ControlValidationError,
    UnknownCommandSpaceError,
    UnknownControllerError,
    UnsupportedControlError,
    WorldDependencyError,
)


def _portable_control_error(error: BaseException, *, operation: str) -> ControlError:
    """Copy an exception into a public value without retaining its object graph."""

    if type(error) is ControlServiceError:
        assert isinstance(error, ControlServiceError)
        return ControlServiceError(error.failure)
    message, _ = _bounded_exception_text(error)
    if type(error) is RuntimeGenerationChangedError:
        return ControlGenerationError(message)
    for error_type in _SIMPLE_PUBLIC_ERROR_TYPES:
        if type(error) is error_type:
            return error_type(message)
    return ControlServiceError(_portable_failure(error, operation=operation))


def _portable_failure(error: BaseException, *, operation: str) -> ControlFailureRecord:
    chain: list[ControlFailureCause] = []
    seen: set[int] = set()
    current: BaseException | None = error
    truncated = False
    while current is not None:
        identity = id(current)
        if identity in seen or len(chain) >= _FAILURE_CHAIN_LIMIT:
            truncated = True
            break
        seen.add(identity)
        message, text_truncated = _bounded_exception_text(current)
        error_type, type_truncated = _bounded_exception_type_name(current)
        truncated = truncated or text_truncated or type_truncated
        chain.append(ControlFailureCause(error_type, message))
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
    return ControlFailureRecord(operation=operation, chain=tuple(chain), chain_truncated=truncated)


def _bounded_exception_text(error: BaseException) -> tuple[str, bool]:
    try:
        message = str(error)
    except BaseException:
        return "<unprintable exception>", True
    try:
        message = str.__str__(message)
    except BaseException:
        return "<unprintable exception>", True
    if len(message) <= _FAILURE_TEXT_LIMIT:
        return message, False
    return f"{message[:_FAILURE_TEXT_LIMIT]}…", True


def _bounded_type_name(value: object) -> tuple[str, bool]:
    """Return an exact bounded builtin name without dispatching a metaclass."""

    try:
        name = type.__getattribute__(type(value), "__name__")
        if not isinstance(name, str):
            return "UnknownType", True
        name = str.__str__(name)
    except BaseException:
        return "UnknownType", True
    if len(name) <= _FAILURE_TYPE_TEXT_LIMIT:
        return name, False
    return f"{name[:_FAILURE_TYPE_TEXT_LIMIT]}…", True


def _bounded_exception_type_name(error: BaseException) -> tuple[str, bool]:
    name, truncated = _bounded_type_name(error)
    if name == "UnknownType":
        return "UnknownError", True
    return name, truncated


__all__ = (
    "ChunkCancelledError",
    "ChunkExpiredError",
    "ChunkPreemptedError",
    "ControlAuditOverflowError",
    "ControlAuditSubscriptionClosedError",
    "ControlBackendError",
    "ControlError",
    "ControlFailureCause",
    "ControlFailureRecord",
    "ControlGenerationError",
    "ControlLeaseError",
    "ControlQueueFullError",
    "ControlRunCompletingError",
    "ControlRuntimeClosedError",
    "ControlServiceError",
    "ControlSessionError",
    "ControlTicketTimeoutError",
    "ControlValidationError",
    "ControllerLifecycleError",
    "UnknownCommandSpaceError",
    "UnknownControllerError",
    "UnsupportedControlError",
    "WorldDependencyError",
)
