"""Portable PluginHost errors and hostile-exception sanitization."""

from __future__ import annotations

from collections.abc import Sequence

from .events import PluginFailureRecord, PluginLifecyclePhase

_MESSAGE_LIMIT = 1024


class PluginHostError(RuntimeError):
    """Base error for PluginHost construction and lifecycle operations."""


class PluginHostStateError(PluginHostError):
    """A lifecycle operation is invalid in the current Host state."""


class PluginHostThreadAffinityError(PluginHostError):
    """A lifecycle operation was attempted outside the owning application loop."""


class PluginServiceAccessError(PluginHostError):
    """A scoped plugin service rejected an access attempt."""

    def __init__(self, *, service_id: str, instance: str, reason: str) -> None:
        self.service_id = _required_bounded_text(service_id, "service_id")
        self.instance = _required_bounded_text(instance, "instance")
        self.reason = _required_bounded_text(reason, "reason")
        super().__init__(f"plugin service {self.service_id!r} denied instance {self.instance!r}: {self.reason}")
        self.__cause__ = None
        self.__context__ = None


class PluginServiceRevokedError(PluginServiceAccessError):
    """A previously granted scoped service has been irrevocably revoked."""


class PluginLifecycleError(PluginHostError):
    """One or more sanitized plugin lifecycle failures occurred."""

    def __init__(self, operation: str, failures: Sequence[PluginFailureRecord]) -> None:
        canonical_operation = _exact_text(operation, fallback="plugin lifecycle")
        canonical_failures = tuple(failures)
        if not canonical_failures or any(not isinstance(item, PluginFailureRecord) for item in canonical_failures):
            raise TypeError("plugin lifecycle failures must be a non-empty sequence of PluginFailureRecord")
        self.operation = canonical_operation
        self.failures = canonical_failures
        first = canonical_failures[0]
        instance = "host" if first.instance is None else first.instance
        suffix = "" if len(canonical_failures) == 1 else f" (+{len(canonical_failures) - 1} cleanup failures)"
        super().__init__(
            f"plugin {canonical_operation} failed for {instance}: {first.error_type}: {first.message}{suffix}"
        )
        self.__cause__ = None
        self.__context__ = None


class PluginHookTimeoutError(PluginLifecycleError):
    """A plugin hook or managed-task cleanup exceeded its wall-time budget."""


def sanitize_plugin_failure(
    error: BaseException,
    *,
    instance: str | None,
    plugin_id: str | None,
    phase: PluginLifecyclePhase,
    fatal: bool,
) -> PluginFailureRecord:
    """Lower an arbitrary exception to exact builtins without retaining it."""

    return PluginFailureRecord(
        instance=_optional_exact_text(instance),
        plugin_id=_optional_exact_text(plugin_id),
        phase=phase,
        error_type=_exception_type_name(error),
        message=_exception_message(error),
        fatal=bool(fatal),
    )


def timeout_failure(
    *,
    instance: str | None,
    plugin_id: str | None,
    phase: PluginLifecyclePhase,
    timeout_seconds: float,
    message: str,
) -> PluginFailureRecord:
    """Create one canonical timeout record without constructing a raw exception."""

    return PluginFailureRecord(
        instance=_optional_exact_text(instance),
        plugin_id=_optional_exact_text(plugin_id),
        phase=phase,
        error_type="PluginHookTimeoutError",
        message=_bounded_text(message),
        fatal=True,
        timeout_seconds=float.__float__(timeout_seconds),
    )


def _exception_type_name(error: BaseException) -> str:
    try:
        value = type.__getattribute__(type(error), "__name__")
    except BaseException:
        return "Exception"
    return _bounded_text(value, fallback="Exception")


def _exception_message(error: BaseException) -> str:
    try:
        value = str(error)
        value = str.__str__(value)
    except BaseException:
        return "<unprintable exception>"
    return _bounded_text(value)


def _optional_exact_text(value: str | None) -> str | None:
    if value is None:
        return None
    return _exact_text(value)


def _exact_text(value: object, *, fallback: str = "") -> str:
    try:
        if isinstance(value, str):
            return str.__str__(value)
    except BaseException:
        pass
    return fallback


def _bounded_text(value: object, *, fallback: str = "", limit: int = _MESSAGE_LIMIT) -> str:
    text = _exact_text(value, fallback=fallback)
    if len(text) <= limit:
        return text
    return f"{text[:limit]}…"


def _required_bounded_text(value: object, name: str) -> str:
    text = _bounded_text(value)
    if not text:
        raise TypeError(f"plugin service {name} must be a non-empty string")
    return text


__all__ = (
    "PluginHookTimeoutError",
    "PluginHostError",
    "PluginHostStateError",
    "PluginHostThreadAffinityError",
    "PluginLifecycleError",
    "PluginServiceAccessError",
    "PluginServiceRevokedError",
)
