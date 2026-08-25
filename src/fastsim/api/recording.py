"""Stable public contracts for Record/Replay supporting services."""

from __future__ import annotations

from types import MappingProxyType
from typing import Protocol, runtime_checkable

from fastsim.control.audit import (
    ControlAuditOverloadPolicy,
    ControlAuditStreamItem,
)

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
    "ScopedControlAuditSubscription",
)
