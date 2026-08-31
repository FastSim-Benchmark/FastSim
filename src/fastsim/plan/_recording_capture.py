"""Fail-closed selection of the one explicit ordered-capture owner.

This module deliberately stays below both application composition and simulator
integrations.  It interprets only immutable :class:`ExecutionPlan` data and
returns portable strings; runtime recording objects remain owned by the callers.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import cast

from .models import ExecutionPlan

RECORDING_CAPTURE_SERVICE_KEYS = frozenset(
    {
        "control.audit",
        "event.subscribe",
        "fluid.audit",
        "media",
        "observations",
        "render.state.capture",
        "run.lifecycle",
    }
)

_SERVICE_CAPTURE_SOURCES = MappingProxyType(
    {
        "control.audit": "control.audit",
        "event.subscribe": "plugin.event",
        "fluid.audit": "fluid.audit",
        "media": "media",
        "observations": "observation",
        "render.state.capture": "render.state.capture",
        "run.lifecycle": "lifecycle",
    }
)


@dataclass(frozen=True, slots=True)
class RecordingCaptureOwner:
    """One identity-neutral capture declaration locked in an ExecutionPlan."""

    instance: str
    sources: frozenset[str]
    observation_demand: tuple[str, ...]


def recording_capture_owner(plan: ExecutionPlan) -> RecordingCaptureOwner | None:
    """Return the sole effective capture owner or reject an ambiguous Plan."""

    if type(plan) is not ExecutionPlan:
        raise TypeError("recording capture selection requires an exact ExecutionPlan")
    owners: list[RecordingCaptureOwner] = []
    for instance, record in plan.plugins.items():
        if not isinstance(record, Mapping):
            raise ValueError(f"compiled plugin {instance!r} is not a mapping")
        requirements = record.get("requirements")
        if not isinstance(requirements, Mapping):
            raise ValueError(f"compiled plugin {instance!r} has no immutable requirements mapping")
        declaration = requirements.get("recording_sources")
        if declaration is None:
            continue
        if not isinstance(declaration, tuple) or any(type(source) is not str for source in declaration):
            raise ValueError(f"compiled plugin {instance!r} has malformed recording_sources")
        service_sources = cast(tuple[str, ...], declaration)
        if service_sources != tuple(sorted(set(service_sources))) or not set(service_sources) <= set(
            RECORDING_CAPTURE_SERVICE_KEYS
        ):
            raise ValueError(f"compiled plugin {instance!r} has malformed recording_sources")
        # A non-empty Manifest declaration may legitimately narrow to no
        # effective sources under author/deployment access policy.
        if not service_sources:
            continue
        if record.get("role") != "data_consumer":
            raise ValueError(f"compiled capture owner {instance!r} must have role data_consumer")
        access = record.get("access")
        if not isinstance(access, Mapping):
            raise ValueError(f"compiled capture owner {instance!r} has no immutable access mapping")
        requirement_services = requirements.get("services")
        access_services = access.get("services")
        if (
            not isinstance(requirement_services, tuple)
            or any(type(service) is not str for service in requirement_services)
            or not isinstance(access_services, tuple)
            or any(type(service) is not str for service in access_services)
        ):
            raise ValueError(f"compiled capture owner {instance!r} has malformed service scope")
        required_service_keys = cast(tuple[str, ...], requirement_services)
        granted_service_keys = cast(tuple[str, ...], access_services)
        if not set(service_sources) <= set(required_service_keys) & set(granted_service_keys):
            raise ValueError(f"compiled capture owner {instance!r} recording_sources exceed authorized services")

        observation_demand: tuple[str, ...] = ()
        if "observations" in service_sources:
            demand = requirements.get("observation_demand")
            observe = access.get("observe")
            if (
                not isinstance(demand, tuple)
                or any(type(channel) is not str for channel in demand)
                or not isinstance(observe, tuple)
                or any(type(channel) is not str for channel in observe)
            ):
                raise ValueError(f"compiled capture owner {instance!r} has malformed observation demand/access")
            demand_keys = cast(tuple[str, ...], demand)
            observe_keys = cast(tuple[str, ...], observe)
            if demand_keys != tuple(sorted(set(demand_keys))):
                raise ValueError(f"compiled capture owner {instance!r} has malformed observation demand/access")
            observation_demand = tuple(sorted(set(demand_keys) & set(observe_keys)))
            if not observation_demand:
                raise ValueError(f"compiled capture owner {instance!r} observations source requires non-empty demand")
        owners.append(
            RecordingCaptureOwner(
                instance=instance,
                sources=frozenset(_SERVICE_CAPTURE_SOURCES[source] for source in service_sources),
                observation_demand=observation_demand,
            )
        )

    if len(owners) > 1:
        names = ", ".join(owner.instance for owner in owners)
        raise ValueError(f"ExecutionPlan declares multiple ordered recording capture owners: {names}")
    return owners[0] if owners else None


__all__ = (
    "RECORDING_CAPTURE_SERVICE_KEYS",
    "RecordingCaptureOwner",
    "recording_capture_owner",
)
