"""Core-owned authority modes for direct FastSim applications."""

from __future__ import annotations

from enum import StrEnum


class ApplicationAuthority(StrEnum):
    """Bounded arbitration choices for the direct application principal.

    These values intentionally replace caller-authored precedence tiers and
    priorities.  Core maps each value to one fixed, auditable session policy.
    """

    EXCLUSIVE = "exclusive"
    OPERATOR = "operator"
    BACKGROUND = "background"
    READ_ONLY = "read_only"


def normalize_application_authority(value: ApplicationAuthority | str) -> ApplicationAuthority:
    """Return one exact authority enum and reject every open-ended value."""

    if type(value) is str:
        try:
            return ApplicationAuthority(value)
        except ValueError:
            choices = ", ".join(item.value for item in ApplicationAuthority)
            raise ValueError(f"authority must be one of: {choices}") from None
    if type(value) is not ApplicationAuthority:
        raise TypeError("authority must be an ApplicationAuthority or its exact string value")
    return value


__all__ = ("ApplicationAuthority",)
