"""Logical component identities and optional release constraints."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import total_ordering

_REFERENCE_RE = re.compile(
    r"^(?P<scheme>[a-z][a-z0-9_-]*)://"
    r"(?P<path>[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)*)"
    r"(?:@(?P<constraint>[0-9]+(?:\.[0-9]+){0,2}))?$"
)


@total_ordering
@dataclass(frozen=True, slots=True)
class ComponentVersion:
    """A deliberately small numeric semantic version."""

    major: int
    minor: int
    patch: int

    @classmethod
    def parse(cls, value: str) -> ComponentVersion:
        parts = value.split(".")
        if len(parts) != 3 or any(not part.isdigit() for part in parts):
            raise ValueError(f"component release must be MAJOR.MINOR.PATCH, got {value!r}")
        return cls(*(int(part) for part in parts))

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, ComponentVersion):
            return NotImplemented
        return (self.major, self.minor, self.patch) < (other.major, other.minor, other.patch)


@dataclass(frozen=True, slots=True)
class ComponentReference:
    """Parsed `kind://identity` with an optional advanced version selector."""

    scheme: str
    path: str
    constraint: str | None = None

    @classmethod
    def parse(cls, value: str) -> ComponentReference:
        match = _REFERENCE_RE.fullmatch(value)
        if match is None:
            raise ValueError("component reference must look like 'robot://franka' or 'robot://vendor/franka@1.2.3'")
        return cls(match.group("scheme"), match.group("path"), match.group("constraint"))

    @property
    def identity(self) -> str:
        return f"{self.scheme}://{self.path}"

    def accepts(self, version: ComponentVersion) -> bool:
        if self.constraint is None:
            return True
        selector = tuple(int(part) for part in self.constraint.split("."))
        actual = (version.major, version.minor, version.patch)
        return actual[: len(selector)] == selector


__all__ = ("ComponentReference", "ComponentVersion")
