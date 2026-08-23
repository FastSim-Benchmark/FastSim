"""Typed failures raised by immutable execution-plan helpers."""

from __future__ import annotations


class PlanError(Exception):
    """Base error carrying a stable machine-readable plan failure code."""

    def __init__(self, code: str, message: str, *, path: str = "") -> None:
        self.code = code
        self.message = message
        self.path = path
        rendered_path = f" [{path}]" if path else ""
        super().__init__(f"{code}{rendered_path}: {message}")


class PlanLookupError(PlanError):
    """An inspection path does not identify a value in the compiled plan."""


class PlanWriteError(PlanError):
    """A compiled plan artifact cannot be written atomically."""


__all__ = ("PlanError", "PlanLookupError", "PlanWriteError")
