"""Structured diagnostics for configuration compilation."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class DiagnosticSeverity(StrEnum):
    """Severity of a compiler diagnostic."""

    ERROR = "error"
    WARNING = "warning"


@dataclass(frozen=True, slots=True)
class SourceLocation:
    """One-based source position."""

    source: str
    line: int | None = None
    column: int | None = None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"source": self.source}
        if self.line is not None:
            result["line"] = self.line
        if self.column is not None:
            result["column"] = self.column
        return result


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """A stable machine-readable compiler diagnostic."""

    code: str
    message: str
    path: str = ""
    location: SourceLocation | None = None
    severity: DiagnosticSeverity = DiagnosticSeverity.ERROR
    expected: Any = None
    actual: Any = None
    suggestions: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "path": self.path,
            "severity": self.severity.value,
        }
        if self.location is not None:
            result["location"] = self.location.to_dict()
        if self.expected is not None:
            result["expected"] = self.expected
        if self.actual is not None:
            result["actual"] = self.actual
        if self.suggestions:
            result["suggestions"] = list(self.suggestions)
        return result


class ConfigCompileError(ValueError):
    """Compilation failed with one or more structured diagnostics."""

    def __init__(self, diagnostics: list[Diagnostic] | tuple[Diagnostic, ...]) -> None:
        if not diagnostics:
            raise ValueError("ConfigCompileError requires at least one diagnostic")
        self.diagnostics = tuple(diagnostics)
        super().__init__(self._render())

    def _render(self) -> str:
        lines: list[str] = []
        for item in self.diagnostics:
            position = ""
            if item.location is not None:
                position = item.location.source
                if item.location.line is not None:
                    position += f":{item.location.line}"
                    if item.location.column is not None:
                        position += f":{item.location.column}"
                position += ": "
            path = f" [{item.path}]" if item.path else ""
            lines.append(f"{position}{item.code}{path}: {item.message}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "diagnostics": [item.to_dict() for item in self.diagnostics],
        }


__all__ = (
    "ConfigCompileError",
    "Diagnostic",
    "DiagnosticSeverity",
    "SourceLocation",
)
