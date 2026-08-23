"""Portable immutable state published by the FastSim application facade."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from fastsim.plugins.events import PluginHostSnapshot
from fastsim.runtime.contracts import RuntimeSnapshot

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_RUN_ID_LIMIT = 256
_OPERATION_LIMIT = 128
_ERROR_TYPE_LIMIT = 128
_ERROR_MESSAGE_LIMIT = 1024
_FAILURE_COUNT_LIMIT = 128


class ApplicationSnapshotError(ValueError):
    """An application snapshot contains non-portable or inconsistent data."""


class ApplicationState(StrEnum):
    """Stable externally observable state of one FastSim Run."""

    NEW = "new"
    READY = "ready"
    RUNNING = "running"
    PAUSED = "paused"
    DEGRADED = "degraded"
    STOPPED = "stopped"
    FAILED = "failed"
    CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class ApplicationFailureRecord:
    """Bounded failure facts that never retain the originating exception."""

    operation: str
    error_type: str
    message: str
    fatal: bool

    def __post_init__(self) -> None:
        if type(self.operation) is not str or not self.operation:
            raise ApplicationSnapshotError("application failure operation must be an exact non-empty string")
        if type(self.error_type) is not str or not self.error_type:
            raise ApplicationSnapshotError("application failure error_type must be an exact non-empty string")
        if type(self.message) is not str:
            raise ApplicationSnapshotError("application failure message must be an exact string")
        if type(self.fatal) is not bool:
            raise ApplicationSnapshotError("application failure fatal flag must be an exact boolean")
        object.__setattr__(self, "operation", _bounded_text(self.operation, _OPERATION_LIMIT))
        object.__setattr__(self, "error_type", _bounded_text(self.error_type, _ERROR_TYPE_LIMIT))
        object.__setattr__(self, "message", _bounded_text(self.message, _ERROR_MESSAGE_LIMIT))

    @classmethod
    def from_exception(
        cls,
        error: BaseException,
        *,
        operation: str,
        fatal: bool,
    ) -> ApplicationFailureRecord:
        """Lower an arbitrary, possibly hostile exception to exact builtins."""

        if not isinstance(error, BaseException):
            raise TypeError("application failure source must be an exception")
        error_type, message = _exception_data(error)
        return cls(operation=operation, error_type=error_type, message=message, fatal=fatal)


@dataclass(frozen=True, slots=True)
class ApplicationSnapshot:
    """Cross-thread-readable public state for exactly one compiled Run."""

    run_id: str
    plan_digest: str
    state: ApplicationState
    runtime: RuntimeSnapshot
    plugins: PluginHostSnapshot | None
    failures: tuple[ApplicationFailureRecord, ...]
    application_thread_id: int

    def __post_init__(self) -> None:
        if type(self.run_id) is not str or not self.run_id or len(self.run_id) > _RUN_ID_LIMIT or "\x00" in self.run_id:
            raise ApplicationSnapshotError("application snapshot run_id must be an exact bounded string")
        if type(self.plan_digest) is not str or _SHA256.fullmatch(self.plan_digest) is None:
            raise ApplicationSnapshotError("application snapshot plan_digest must be lowercase SHA-256")
        if type(self.state) is not ApplicationState:
            raise ApplicationSnapshotError("application snapshot state is invalid")
        if type(self.runtime) is not RuntimeSnapshot:
            raise ApplicationSnapshotError("application snapshot runtime must be an exact RuntimeSnapshot")
        if self.runtime.run_id != self.run_id:
            raise ApplicationSnapshotError("application and runtime snapshot run_id values must match")
        if self.plugins is not None:
            if type(self.plugins) is not PluginHostSnapshot:
                raise ApplicationSnapshotError(
                    "application snapshot plugins must be an exact PluginHostSnapshot or None"
                )
            if self.plugins.run_id != self.run_id:
                raise ApplicationSnapshotError("application and plugin snapshot run_id values must match")
            if self.plugins.plan_digest != self.plan_digest:
                raise ApplicationSnapshotError("application and plugin snapshot plan_digest values must match")
        if (
            type(self.failures) is not tuple
            or len(self.failures) > _FAILURE_COUNT_LIMIT
            or any(type(failure) is not ApplicationFailureRecord for failure in self.failures)
        ):
            raise ApplicationSnapshotError("application snapshot failures must be a bounded immutable tuple")
        if type(self.application_thread_id) is not int or self.application_thread_id <= 0:
            raise ApplicationSnapshotError("application snapshot thread id must be a positive exact integer")


def _exception_data(error: BaseException) -> tuple[str, str]:
    try:
        name = type.__getattribute__(type(error), "__name__")
    except BaseException:
        name = "Exception"
    try:
        rendered = str(error)
        rendered = str.__str__(rendered)
    except BaseException:
        rendered = "<unprintable exception>"
    return (
        _safe_text(name, fallback="Exception", limit=_ERROR_TYPE_LIMIT),
        _safe_text(rendered, limit=_ERROR_MESSAGE_LIMIT),
    )


def _safe_text(value: object, *, fallback: str = "", limit: int) -> str:
    try:
        text = str.__str__(value) if isinstance(value, str) else fallback
    except BaseException:
        text = fallback
    return _bounded_text(text, limit)


def _bounded_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return f"{text[: limit - 1]}…"


__all__ = (
    "ApplicationFailureRecord",
    "ApplicationSnapshot",
    "ApplicationSnapshotError",
    "ApplicationState",
)
