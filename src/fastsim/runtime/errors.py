"""Errors exposed by the FastSim runtime boundary."""

from __future__ import annotations


class RuntimeKernelError(RuntimeError):
    """Base class for deterministic runtime failures."""


class InvalidRuntimeStateError(RuntimeKernelError):
    """The requested operation is invalid for the current lifecycle state."""

    def __init__(
        self,
        message: str | None = None,
        *,
        operation: str | None = None,
        current_state: str | None = None,
        allowed_states: tuple[str, ...] = (),
    ):
        if message is None:
            allowed = ", ".join(allowed_states) or "<none>"
            message = f"{operation} requires [{allowed}], got {current_state}"
        super().__init__(message)
        self.operation = operation
        self.current_state = current_state
        self.allowed_states = allowed_states


class ThreadAffinityError(RuntimeKernelError):
    """A simulation-authority-only operation was attempted on another thread."""


class MailboxFullError(RuntimeKernelError):
    """The bounded simulation-authority mailbox cannot accept another request."""


class MailboxSubmitTimeoutError(MailboxFullError):
    """A blocking mailbox submission exceeded its bounded caller deadline."""


class TicketCancelledError(RuntimeKernelError):
    """A request was cancelled before it started."""


class CancellationRequestedError(TicketCancelledError):
    """A cooperative command observed cancellation at a declared safe point."""

    def __init__(self, safe_point: str):
        super().__init__(f"cooperative cancellation observed at safe point {safe_point!r}")
        self.safe_point = safe_point


class TicketTimeoutError(RuntimeKernelError):
    """A request did not start or finish within its caller deadline."""


class TicketExpiredError(RuntimeKernelError):
    """A request's execute deadline elapsed before authority execution began."""


class RuntimeGenerationChangedError(RuntimeKernelError):
    """A queued mutation was rejected at a reset generation barrier."""


class TerminalOperationSupersededError(RuntimeKernelError):
    """A stronger terminal operation linearized before this request."""

    def __init__(self, requested_operation: str, winning_operation: str):
        super().__init__(f"terminal operation {requested_operation!r} was superseded by {winning_operation!r}")
        self.requested_operation = requested_operation
        self.winning_operation = winning_operation


class RuntimeCommandError(RuntimeKernelError):
    """A request failed while executing on the simulation authority."""

    def __init__(self, operation: str, cause: BaseException):
        super().__init__(f"runtime operation {operation!r} failed: {cause}")
        self.operation = operation
        self.cause = cause


class RuntimeFailedError(RuntimeKernelError):
    """The runtime entered FAILED and cannot execute more requests."""


class RuntimeInvariantError(RuntimeKernelError):
    """The backend violated a required tick or lifecycle invariant."""


class RecordingHistoryUnavailableError(RuntimeKernelError):
    """A requested ordered-capture bootstrap prefix is no longer complete."""


class AuthorityParticipantError(RuntimeKernelError):
    """Base class for trusted authority-participant failures."""


class AuthorityParticipantRegistrationError(AuthorityParticipantError):
    """A participant set cannot be sealed into one deterministic runtime."""


class AuthorityParticipantExecutionError(AuthorityParticipantError):
    """A trusted participant failed in one authority lifecycle phase."""

    def __init__(self, participant_id: str, phase: str, cause: BaseException):
        super().__init__(f"authority participant {participant_id!r} failed during {phase}: {cause}")
        self.participant_id = participant_id
        self.phase = phase
        self.cause = cause


class CallbackExecutionError(RuntimeKernelError):
    """A fail-fast lifecycle callback raised an exception."""

    def __init__(self, callback_name: str, cause: BaseException):
        super().__init__(f"lifecycle callback {callback_name!r} failed: {cause}")
        self.callback_name = callback_name
        self.cause = cause


class ObservationError(RuntimeKernelError):
    """Base class for observation registration and collection failures."""


class ObservationMissingError(ObservationError):
    """A provider has no value for this tick."""


class ObservationHistoryUnavailableError(ObservationError):
    """The requested generation/tick is absent or has been evicted."""


class ObservationStaleError(ObservationError):
    """The latest value exceeds its declared freshness budget."""


class ObservationSchemaError(ObservationError):
    """A provider returned a value that does not match its descriptor."""


class RequiredObservationError(ObservationError):
    """At least one required observation provider failed."""


class WorldStateError(RuntimeKernelError):
    """Base class for world-state schema and query failures."""


class WorldStateMissingError(WorldStateError):
    """A requested world-state path is not present in the snapshot."""


class WorldStateHistoryUnavailableError(WorldStateError):
    """The requested world-state generation/tick is unavailable or evicted."""


class WorldStateStaleError(WorldStateError):
    """A requested world-state value exceeds the caller freshness budget."""


class WorldStateSchemaError(WorldStateError):
    """A world-state value violates its declared schema."""
