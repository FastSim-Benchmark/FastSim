"""Shared rules for public APIs that compile a Run path."""

from __future__ import annotations

from pathlib import Path

from fastsim.diagnostics import ConfigCompileError, Diagnostic


def reject_locked_launch_profile_override(
    lock: str | Path | None,
    launch_profile: str | None,
) -> None:
    """Reject process-local mutation of an existing content-addressed Plan."""

    if lock is not None and launch_profile is not None:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="LOCK_LAUNCH_PROFILE_OVERRIDE_FORBIDDEN",
                    message="launch_profile cannot override a locked Run",
                    path="runtime.launch_profile",
                )
            ]
        )


__all__ = ("reject_locked_launch_profile_override",)
