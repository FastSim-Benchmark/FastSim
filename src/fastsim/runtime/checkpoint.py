"""Portable FastSim runtime checkpoint service contracts.

The public handle is deliberately opaque.  Simulator-private bytes remain in
the composition root and may only be materialized through ``save``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

CHECKPOINT_SERVICE_KEY = "checkpoint"
CHECKPOINT_SERVICE_ID = "fastsim.checkpoint@1"
CHECKPOINT_HANDLE_SCHEMA = "fastsim-checkpoint-handle/1"
CHECKPOINT_RESTORE_SCHEMA = "fastsim-checkpoint-restore/1"

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,255}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")


class CheckpointError(RuntimeError):
    """A checkpoint operation could not complete safely."""


class CheckpointBusyError(CheckpointError):
    """Control work was active or queued at the requested boundary."""


class CheckpointCompatibilityError(CheckpointError):
    """A checkpoint does not belong to the active Plan/backend/world."""


@dataclass(frozen=True, slots=True)
class CheckpointHandle:
    """Opaque reference to one immutable in-memory checkpoint."""

    checkpoint_id: str
    run_id: str
    plan_digest: str
    provider_id: str
    world_id: str
    source_generation: int
    source_tick: int
    source_sim_time_s: float
    capture_record_sequence: int | None = None
    schema: str = CHECKPOINT_HANDLE_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != CHECKPOINT_HANDLE_SCHEMA:
            raise ValueError("checkpoint handle schema is unsupported")
        for label, value in (
            ("checkpoint_id", self.checkpoint_id),
            ("run_id", self.run_id),
            ("provider_id", self.provider_id),
            ("world_id", self.world_id),
        ):
            if type(value) is not str or _ID.fullmatch(value) is None:
                raise ValueError(f"checkpoint handle {label} is invalid")
        if type(self.plan_digest) is not str or _DIGEST.fullmatch(self.plan_digest) is None:
            raise ValueError("checkpoint handle plan_digest is invalid")
        if type(self.source_generation) is not int or self.source_generation <= 0:
            raise ValueError("checkpoint source_generation must be positive")
        if type(self.source_tick) is not int or self.source_tick < 0:
            raise ValueError("checkpoint source_tick must be non-negative")
        if (
            type(self.source_sim_time_s) not in {int, float}
            or not math.isfinite(float(self.source_sim_time_s))
            or float(self.source_sim_time_s) < 0.0
        ):
            raise ValueError("checkpoint source_sim_time_s must be finite and non-negative")
        if self.capture_record_sequence is not None and (
            type(self.capture_record_sequence) is not int or self.capture_record_sequence <= 0
        ):
            raise ValueError("checkpoint capture_record_sequence must be positive or None")
        object.__setattr__(self, "source_sim_time_s", float(self.source_sim_time_s))


@dataclass(frozen=True, slots=True)
class CheckpointRestoreResult:
    """Settlement of one atomic restore at the Runtime authority boundary."""

    checkpoint_id: str
    generation: int
    tick: int
    sim_time_s: float
    restore_record_sequence: int | None
    schema: str = CHECKPOINT_RESTORE_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != CHECKPOINT_RESTORE_SCHEMA or type(self.checkpoint_id) is not str:
            raise ValueError("checkpoint restore result is invalid")
        if type(self.generation) is not int or self.generation <= 0:
            raise ValueError("checkpoint restore generation must be positive")
        if type(self.tick) is not int or self.tick < 0:
            raise ValueError("checkpoint restore tick must be non-negative")
        if type(self.sim_time_s) not in {int, float} or not math.isfinite(float(self.sim_time_s)):
            raise ValueError("checkpoint restore sim_time_s must be finite")
        if self.restore_record_sequence is not None and (
            type(self.restore_record_sequence) is not int or self.restore_record_sequence <= 0
        ):
            raise ValueError("checkpoint restore record sequence must be positive or None")
        object.__setattr__(self, "sim_time_s", float(self.sim_time_s))


class CheckpointService:
    """Async service used by plugins and trusted FastSim application code."""

    service_id = CHECKPOINT_SERVICE_ID

    def __init__(
        self,
        create: Callable[[], Awaitable[CheckpointHandle]],
        restore: Callable[[CheckpointHandle], Awaitable[CheckpointRestoreResult]],
        save: Callable[[CheckpointHandle, Path], Awaitable[Path]],
        load: Callable[[Path], Awaitable[CheckpointHandle]],
    ) -> None:
        if not all(callable(item) for item in (create, restore, save, load)):
            raise TypeError("checkpoint service ports must be callable")
        self.__create = create
        self.__restore = restore
        self.__save = save
        self.__load = load

    async def create(self) -> CheckpointHandle:
        return await self.__create()

    async def restore(self, handle: CheckpointHandle) -> CheckpointRestoreResult:
        return await self.__restore(handle)

    async def save(self, handle: CheckpointHandle, path: str | Path) -> Path:
        return await self.__save(handle, _checkpoint_path(path))

    async def load(self, path: str | Path) -> CheckpointHandle:
        return await self.__load(_checkpoint_path(path))


def _checkpoint_path(value: str | Path) -> Path:
    path = Path(value)
    if path.suffix.casefold() != ".fsc":
        raise ValueError("checkpoint path must end in .fsc")
    return path


__all__ = (
    "CHECKPOINT_HANDLE_SCHEMA",
    "CHECKPOINT_RESTORE_SCHEMA",
    "CHECKPOINT_SERVICE_ID",
    "CHECKPOINT_SERVICE_KEY",
    "CheckpointBusyError",
    "CheckpointCompatibilityError",
    "CheckpointError",
    "CheckpointHandle",
    "CheckpointRestoreResult",
    "CheckpointService",
)
