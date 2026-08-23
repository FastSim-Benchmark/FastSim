"""Portable, immutable PluginHost state and event values."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from enum import StrEnum

from .spi import PLUGIN_API_VERSION, PluginContractError

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_DISTRIBUTION = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")
_DISTRIBUTION_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.!+_-]*$")
_ENTRY_POINT = re.compile(r"^[A-Za-z][A-Za-z0-9._-]*$")
_ENTRY_POINT_VALUE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_.]*$")
_PROVENANCE_TEXT_LIMIT = 256


class PluginHostState(StrEnum):
    """Stable state of one application-loop PluginHost."""

    NEW = "new"
    CREATED = "created"
    PREPARED = "prepared"
    STARTED = "started"
    DEGRADED = "degraded"
    FAILED = "failed"
    STOPPED = "stopped"
    CLOSED = "closed"


class PluginInstanceState(StrEnum):
    """Stable lifecycle state of one owned plugin instance."""

    DISCOVERED = "discovered"
    CREATED = "created"
    PREPARED = "prepared"
    STARTED = "started"
    STOPPED = "stopped"
    FAILED = "failed"
    CLOSED = "closed"


class PluginLifecyclePhase(StrEnum):
    """Operation that produced a lifecycle event or failure."""

    CREATE = "create"
    PREPARE = "prepare"
    START = "start"
    TASK = "task"
    STOP = "stop"
    CLOSE = "close"
    TASK_CLEANUP = "task_cleanup"
    EVENT_SINK = "event_sink"


class PluginEventKind(StrEnum):
    """Kinds emitted by PluginHost in monotonic sequence order."""

    PLUGIN_CREATE_STARTED = "plugin_create_started"
    PLUGIN_CREATED = "plugin_created"
    PLUGIN_PREPARE_STARTED = "plugin_prepare_started"
    PLUGIN_PREPARED = "plugin_prepared"
    PLUGIN_START_STARTED = "plugin_start_started"
    PLUGIN_STARTED = "plugin_started"
    PLUGIN_TASK_COMPLETED = "plugin_task_completed"
    PLUGIN_TASK_CANCELLED = "plugin_task_cancelled"
    PLUGIN_TASK_FAILED = "plugin_task_failed"
    PLUGIN_STOP_STARTED = "plugin_stop_started"
    PLUGIN_STOPPED = "plugin_stopped"
    PLUGIN_CLOSE_STARTED = "plugin_close_started"
    PLUGIN_CLOSED = "plugin_closed"
    PLUGIN_HOOK_FAILED = "plugin_hook_failed"
    PLUGIN_LIFECYCLE_TIMEOUT = "plugin_lifecycle_timeout"
    PLUGIN_HOST_DEGRADED = "plugin_host_degraded"
    PLUGIN_HOST_FAILED = "plugin_host_failed"
    PLUGIN_HOST_CLOSED = "plugin_host_closed"


@dataclass(frozen=True, slots=True)
class PluginFactoryProvenance:
    """Locked package and entry-point identity for one selected factory."""

    distribution: str
    distribution_version: str
    entry_point: str
    entry_point_value: str
    api_version: str = PLUGIN_API_VERSION

    def __post_init__(self) -> None:
        if (
            type(self.distribution) is not str
            or len(self.distribution) > _PROVENANCE_TEXT_LIMIT
            or _DISTRIBUTION.fullmatch(self.distribution) is None
        ):
            raise PluginContractError("plugin factory distribution must be a stable package name")
        if (
            type(self.distribution_version) is not str
            or len(self.distribution_version) > _PROVENANCE_TEXT_LIMIT
            or _DISTRIBUTION_VERSION.fullmatch(self.distribution_version) is None
        ):
            raise PluginContractError("plugin factory distribution version must be stable ASCII")
        if (
            type(self.entry_point) is not str
            or len(self.entry_point) > _PROVENANCE_TEXT_LIMIT
            or _ENTRY_POINT.fullmatch(self.entry_point) is None
        ):
            raise PluginContractError("plugin factory entry point must be a stable ASCII name")
        if (
            type(self.entry_point_value) is not str
            or len(self.entry_point_value) > _PROVENANCE_TEXT_LIMIT
            or _ENTRY_POINT_VALUE.fullmatch(self.entry_point_value) is None
        ):
            raise PluginContractError("plugin factory entry-point value must be an exact module:attribute reference")
        if type(self.api_version) is not str or self.api_version != PLUGIN_API_VERSION:
            raise PluginContractError(f"plugin factory provenance API must be {PLUGIN_API_VERSION!r}")


@dataclass(frozen=True, slots=True)
class PluginFailureRecord:
    """Sanitized failure data that never retains the originating exception."""

    instance: str | None
    plugin_id: str | None
    phase: PluginLifecyclePhase
    error_type: str
    message: str
    fatal: bool
    timeout_seconds: float | None = None

    def __post_init__(self) -> None:
        for name, value in (("instance", self.instance), ("plugin_id", self.plugin_id)):
            if value is not None and (type(value) is not str or not value):
                raise PluginContractError(f"plugin failure {name} must be an exact non-empty string or None")
        if not isinstance(self.phase, PluginLifecyclePhase):
            raise PluginContractError("plugin failure phase is invalid")
        if type(self.error_type) is not str or not self.error_type:
            raise PluginContractError("plugin failure error_type must be an exact non-empty string")
        if type(self.message) is not str:
            raise PluginContractError("plugin failure message must be an exact string")
        if type(self.fatal) is not bool:
            raise PluginContractError("plugin failure fatal flag must be an exact boolean")
        if self.timeout_seconds is not None:
            if type(self.timeout_seconds) is not float:
                raise PluginContractError("plugin failure timeout must be an exact float or None")
            if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0.0:
                raise PluginContractError("plugin failure timeout must be finite and positive")


@dataclass(frozen=True, slots=True)
class PluginInstanceSnapshot:
    """Public state for one instance without its private binding or services."""

    instance: str
    role: str
    plugin_id: str
    plugin_version: str
    manifest_sha256: str
    variant: str
    provenance: PluginFactoryProvenance
    state: PluginInstanceState
    active_task_count: int
    failure: PluginFailureRecord | None

    def __post_init__(self) -> None:
        for name, value in (
            ("instance", self.instance),
            ("role", self.role),
            ("plugin_id", self.plugin_id),
            ("plugin_version", self.plugin_version),
            ("variant", self.variant),
        ):
            if type(value) is not str or not value:
                raise PluginContractError(f"plugin snapshot {name} must be an exact non-empty string")
        if type(self.manifest_sha256) is not str or _SHA256.fullmatch(self.manifest_sha256) is None:
            raise PluginContractError("plugin snapshot manifest digest is invalid")
        if not isinstance(self.provenance, PluginFactoryProvenance):
            raise PluginContractError("plugin snapshot provenance is invalid")
        if not isinstance(self.state, PluginInstanceState):
            raise PluginContractError("plugin snapshot state is invalid")
        if type(self.active_task_count) is not int or self.active_task_count < 0:
            raise PluginContractError("plugin snapshot task count must be a non-negative exact integer")
        if self.failure is not None and not isinstance(self.failure, PluginFailureRecord):
            raise PluginContractError("plugin snapshot failure is invalid")


@dataclass(frozen=True, slots=True)
class PluginHostSnapshot:
    """Cross-thread-readable immutable Host snapshot."""

    run_id: str
    plan_digest: str
    state: PluginHostState
    event_sequence: int
    instances: tuple[PluginInstanceSnapshot, ...]
    failures: tuple[PluginFailureRecord, ...]
    active_task_count: int

    def __post_init__(self) -> None:
        if type(self.run_id) is not str or not self.run_id:
            raise PluginContractError("plugin Host snapshot run_id must be an exact non-empty string")
        if type(self.plan_digest) is not str or _SHA256.fullmatch(self.plan_digest) is None:
            raise PluginContractError("plugin Host snapshot plan_digest must be lowercase SHA-256")
        if not isinstance(self.state, PluginHostState):
            raise PluginContractError("plugin Host snapshot state is invalid")
        if type(self.event_sequence) is not int or self.event_sequence < 0:
            raise PluginContractError("plugin Host event sequence must be a non-negative exact integer")
        if type(self.instances) is not tuple or any(
            not isinstance(item, PluginInstanceSnapshot) for item in self.instances
        ):
            raise PluginContractError("plugin Host instance snapshots must be an immutable tuple")
        if type(self.failures) is not tuple or any(not isinstance(item, PluginFailureRecord) for item in self.failures):
            raise PluginContractError("plugin Host failures must be an immutable tuple")
        if type(self.active_task_count) is not int or self.active_task_count < 0:
            raise PluginContractError("plugin Host task count must be a non-negative exact integer")


@dataclass(frozen=True, slots=True)
class PluginHostEvent:
    """One sanitized Host event suitable for a non-blocking fault sink."""

    run_id: str
    plan_digest: str
    sequence: int
    captured_monotonic_ns: int
    kind: PluginEventKind
    phase: PluginLifecyclePhase
    application_thread_id: int
    instance: str | None
    plugin_id: str | None
    plugin_version: str | None
    manifest_sha256: str | None
    variant: str | None
    provenance: PluginFactoryProvenance | None
    failure: PluginFailureRecord | None = None

    def __post_init__(self) -> None:
        if type(self.run_id) is not str or not self.run_id:
            raise PluginContractError("plugin event run_id must be an exact non-empty string")
        if type(self.plan_digest) is not str or _SHA256.fullmatch(self.plan_digest) is None:
            raise PluginContractError("plugin event plan_digest must be lowercase SHA-256")
        if type(self.sequence) is not int or self.sequence <= 0:
            raise PluginContractError("plugin event sequence must be a positive exact integer")
        if type(self.captured_monotonic_ns) is not int or self.captured_monotonic_ns <= 0:
            raise PluginContractError("plugin event timestamp must be a positive exact integer")
        if not isinstance(self.kind, PluginEventKind) or not isinstance(self.phase, PluginLifecyclePhase):
            raise PluginContractError("plugin event kind or phase is invalid")
        if type(self.application_thread_id) is not int or self.application_thread_id <= 0:
            raise PluginContractError("plugin event application thread ID must be a positive exact integer")
        optional_strings = (
            ("instance", self.instance),
            ("plugin_id", self.plugin_id),
            ("plugin_version", self.plugin_version),
            ("manifest_sha256", self.manifest_sha256),
            ("variant", self.variant),
        )
        for name, value in optional_strings:
            if value is not None and (type(value) is not str or not value):
                raise PluginContractError(f"plugin event {name} must be an exact non-empty string or None")
        if self.manifest_sha256 is not None and _SHA256.fullmatch(self.manifest_sha256) is None:
            raise PluginContractError("plugin event manifest digest is invalid")
        if self.provenance is not None and not isinstance(self.provenance, PluginFactoryProvenance):
            raise PluginContractError("plugin event provenance is invalid")
        if self.failure is not None and not isinstance(self.failure, PluginFailureRecord):
            raise PluginContractError("plugin event failure is invalid")


__all__ = (
    "PluginEventKind",
    "PluginFactoryProvenance",
    "PluginFailureRecord",
    "PluginHostEvent",
    "PluginHostSnapshot",
    "PluginHostState",
    "PluginInstanceSnapshot",
    "PluginInstanceState",
    "PluginLifecyclePhase",
)
