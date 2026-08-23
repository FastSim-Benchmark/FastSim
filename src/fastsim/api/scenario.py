"""Immutable Scenario projection available to capability-scoped plugins.

``scenario.read`` is the short key used with
``PluginRuntimeContext.services.require``.  The returned service advertises
the fully qualified, versioned identifier ``fastsim.scenario.read@1``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, TypeAlias, runtime_checkable

from fastsim.plan import FrozenDict, ImmutableValue

SCENARIO_READ_SERVICE_KEY = "scenario.read"
SCENARIO_READ_SERVICE_ID = "fastsim.scenario.read@1"
SCENARIO_PROJECTION_SCHEMA = "fastsim-scenario-projection/1"

FrozenMapping: TypeAlias = FrozenDict[str, ImmutableValue]

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_IDENTITY = re.compile(r"^scenario://[a-z][a-z0-9_-]*(?:/[a-z][a-z0-9_-]*)*$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.!+_-]*$")
_VARIANT = re.compile(r"^(?:\*|[a-z][a-z0-9_-]*)$")
_MESSAGE_LIMIT = 1024
_TEXT_LIMIT = 512


class ScenarioSection(StrEnum):
    """The three authored sections in a locked :class:`ScenarioPlan`."""

    SCENE = "scene"
    BEHAVIOR = "behavior"
    EVALUATION = "evaluation"


class ScenarioReadErrorCode(StrEnum):
    """Stable error codes emitted by ``fastsim.scenario.read@1``."""

    SERVICE_ACCESS_DENIED = "SERVICE_ACCESS_DENIED"
    SERVICE_REVOKED = "SERVICE_REVOKED"
    SCENARIO_SECTION_DENIED = "SCENARIO_SECTION_DENIED"
    SCENARIO_SECTION_ABSENT = "SCENARIO_SECTION_ABSENT"


@dataclass(frozen=True, slots=True)
class ScenarioComponentSelection:
    """Exact Scenario component release selected by a referenced Run."""

    identity: str
    requested: str
    version: str
    variant: str
    manifest_sha256: str

    def __post_init__(self) -> None:
        if (
            type(self.identity) is not str
            or len(self.identity) > _TEXT_LIMIT
            or _IDENTITY.fullmatch(self.identity) is None
        ):
            raise TypeError("Scenario component identity must be a canonical scenario:// identity")
        if (
            type(self.requested) is not str
            or len(self.requested) > _TEXT_LIMIT
            or not (self.requested == self.identity or self.requested.startswith(f"{self.identity}@"))
        ):
            raise TypeError("Scenario component requested selector must select the exact identity")
        if type(self.version) is not str or len(self.version) > _TEXT_LIMIT or _VERSION.fullmatch(self.version) is None:
            raise TypeError("Scenario component version must be a stable version string")
        if type(self.variant) is not str or len(self.variant) > _TEXT_LIMIT or _VARIANT.fullmatch(self.variant) is None:
            raise TypeError("Scenario component variant must be '*' or a stable variant name")
        if type(self.manifest_sha256) is not str or _SHA256.fullmatch(self.manifest_sha256) is None:
            raise TypeError("Scenario component manifest_sha256 must be lowercase SHA-256")


@dataclass(frozen=True, slots=True)
class ScenarioIdentity:
    """Portable identity of the immutable Scenario projected for one Run."""

    run_id: str
    plan_digest: str
    scenario_digest: str
    source_kind: str
    selected_component: ScenarioComponentSelection | None
    schema: str = SCENARIO_PROJECTION_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != SCENARIO_PROJECTION_SCHEMA:
            raise ValueError(f"Scenario identity schema must be {SCENARIO_PROJECTION_SCHEMA!r}")
        if type(self.run_id) is not str or not self.run_id or len(self.run_id) > _TEXT_LIMIT:
            raise TypeError("Scenario identity run_id must be a bounded non-empty string")
        for name, value in (
            ("plan_digest", self.plan_digest),
            ("scenario_digest", self.scenario_digest),
        ):
            if type(value) is not str or _SHA256.fullmatch(value) is None:
                raise TypeError(f"Scenario identity {name} must be lowercase SHA-256")
        if self.source_kind not in {"inline", "component"}:
            raise ValueError("Scenario identity source_kind must be 'inline' or 'component'")
        if self.source_kind == "inline" and self.selected_component is not None:
            raise ValueError("an inline Scenario cannot expose a selected component")
        if self.source_kind == "component" and not isinstance(
            self.selected_component,
            ScenarioComponentSelection,
        ):
            raise TypeError("a component Scenario requires an exact selected component")


class ScenarioReadError(RuntimeError):
    """Typed, bounded failure from ``fastsim.scenario.read@1``."""

    def __init__(
        self,
        code: ScenarioReadErrorCode | str,
        message: str,
        *,
        run_id: str | None = None,
        generation: int | None = None,
    ) -> None:
        try:
            canonical_code = ScenarioReadErrorCode(code)
        except (TypeError, ValueError):
            raise TypeError("Scenario read error code is not part of the @1 contract") from None
        if type(message) is not str or not message:
            raise TypeError("Scenario read error message must be a non-empty string")
        if run_id is not None and (type(run_id) is not str or not run_id or len(run_id) > _TEXT_LIMIT):
            raise TypeError("Scenario read error run_id must be a bounded non-empty string or None")
        if generation is not None and (type(generation) is not int or generation <= 0):
            raise TypeError("Scenario read error generation must be a positive integer or None")
        self.code = canonical_code.value
        self.message = message[:_MESSAGE_LIMIT]
        self.service_id = SCENARIO_READ_SERVICE_ID
        self.run_id = run_id
        self.generation = generation
        super().__init__(f"{self.code}: {self.message}")
        self.__cause__ = None
        self.__context__ = None


@runtime_checkable
class ScenarioReadService(Protocol):
    """Read-only, section-scoped projection of one locked ScenarioPlan."""

    @property
    def service_id(self) -> str: ...

    @property
    def available_sections(self) -> tuple[ScenarioSection, ...]: ...

    def identity(self) -> ScenarioIdentity: ...

    def get(self, section: ScenarioSection | str) -> FrozenMapping | None: ...


__all__ = (
    "SCENARIO_PROJECTION_SCHEMA",
    "SCENARIO_READ_SERVICE_ID",
    "SCENARIO_READ_SERVICE_KEY",
    "FrozenMapping",
    "ScenarioComponentSelection",
    "ScenarioIdentity",
    "ScenarioReadError",
    "ScenarioReadErrorCode",
    "ScenarioReadService",
    "ScenarioSection",
)
