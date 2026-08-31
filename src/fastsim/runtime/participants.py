"""Trusted authority-thread participant contracts used by FastSim core services.

This module intentionally exposes no backend or runtime-kernel handle.  A core
participant receives immutable, already-committed snapshots and may use only the
narrow authority-affine ports injected into that participant by the application
composition root.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

from .contracts import RuntimeSnapshot, RuntimeState
from .errors import AuthorityParticipantRegistrationError, RuntimeInvariantError
from .observations import ObservationSnapshot
from .world_state import WorldStateSnapshot

_PARTICIPANT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")


class AuthorityStepMode(StrEnum):
    AUTOMATIC = "automatic"
    RENDER_FRAME = "render_frame"
    SINGLE_STEP = "single_step"


class AuthorityPostCommitDirective(StrEnum):
    CONTINUE = "continue"
    PAUSE = "pause"


class AuthorityGenerationStartReason(StrEnum):
    INITIAL = "initial"
    RESET = "reset"


class AuthorityGenerationEndReason(StrEnum):
    RESET = "reset"
    STOP = "stop"
    CLOSE = "close"
    FAILURE = "failure"


class AuthorityCloseReason(StrEnum):
    STOP = "stop"
    CLOSE = "close"
    FAILURE = "failure"


@dataclass(frozen=True, slots=True)
class AuthorityPrepareContext:
    run_id: str
    base_seed: int
    physics_dt_seconds: float

    def __post_init__(self) -> None:
        if not isinstance(self.run_id, str) or not self.run_id:
            raise RuntimeInvariantError("authority prepare context requires a run ID")
        if not isinstance(self.base_seed, int) or isinstance(self.base_seed, bool):
            raise RuntimeInvariantError("authority prepare context seed must be an integer")
        if (
            not isinstance(self.physics_dt_seconds, (int, float))
            or isinstance(self.physics_dt_seconds, bool)
            or not math.isfinite(float(self.physics_dt_seconds))
            or float(self.physics_dt_seconds) <= 0.0
        ):
            raise RuntimeInvariantError("authority prepare context physics dt must be finite and positive")
        object.__setattr__(self, "physics_dt_seconds", float(self.physics_dt_seconds))


@dataclass(frozen=True, slots=True)
class AuthorityGenerationStarted:
    runtime: RuntimeSnapshot
    seed: int
    reason: AuthorityGenerationStartReason
    world_state: WorldStateSnapshot
    observation: ObservationSnapshot

    def __post_init__(self) -> None:
        if not isinstance(self.seed, int) or isinstance(self.seed, bool):
            raise RuntimeInvariantError("authority generation seed must be an integer")
        if not isinstance(self.reason, AuthorityGenerationStartReason):
            raise RuntimeInvariantError("authority generation start reason is invalid")
        _require_committed_envelope(self.runtime, self.world_state, self.observation)


@dataclass(frozen=True, slots=True)
class AuthorityGenerationEnding:
    runtime: RuntimeSnapshot
    reason: AuthorityGenerationEndReason
    world_state: WorldStateSnapshot
    observation: ObservationSnapshot
    cause: BaseException | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.reason, AuthorityGenerationEndReason):
            raise RuntimeInvariantError("authority generation end reason is invalid")
        if self.reason is AuthorityGenerationEndReason.FAILURE:
            _require_same_generation(self.runtime, self.world_state, self.observation)
        else:
            _require_committed_envelope(self.runtime, self.world_state, self.observation)
        if self.cause is not None and not isinstance(self.cause, BaseException):
            raise RuntimeInvariantError("authority generation end cause must be an exception or None")


@dataclass(frozen=True, slots=True)
class AuthorityTickStart:
    runtime: RuntimeSnapshot
    next_tick: int
    nominal_dt_seconds: float
    mode: AuthorityStepMode
    world_state: WorldStateSnapshot
    observation: ObservationSnapshot

    def __post_init__(self) -> None:
        if not isinstance(self.mode, AuthorityStepMode):
            raise RuntimeInvariantError("authority tick mode is invalid")
        if self.mode is AuthorityStepMode.RENDER_FRAME:
            if self.next_tick <= self.runtime.tick:
                raise RuntimeInvariantError("render-frame tick must advance strictly")
        elif self.next_tick != self.runtime.tick + 1:
            raise RuntimeInvariantError("authority tick start must target exactly the next physics tick")
        if (
            not isinstance(self.nominal_dt_seconds, (int, float))
            or isinstance(self.nominal_dt_seconds, bool)
            or not math.isfinite(float(self.nominal_dt_seconds))
            or float(self.nominal_dt_seconds) <= 0.0
        ):
            raise RuntimeInvariantError("authority tick start dt must be finite and positive")
        object.__setattr__(self, "nominal_dt_seconds", float(self.nominal_dt_seconds))
        expected_state = {
            AuthorityStepMode.AUTOMATIC: RuntimeState.RUNNING,
            AuthorityStepMode.RENDER_FRAME: RuntimeState.PAUSED,
            AuthorityStepMode.SINGLE_STEP: RuntimeState.SINGLE_STEPPING,
        }[self.mode]
        if self.runtime.state is not expected_state:
            raise RuntimeInvariantError(
                f"authority tick mode {self.mode.value!r} requires runtime state {expected_state.value!r}"
            )
        _require_committed_envelope(self.runtime, self.world_state, self.observation)


@dataclass(frozen=True, slots=True)
class AuthorityTickCommit:
    start: AuthorityTickStart
    runtime: RuntimeSnapshot
    world_state: WorldStateSnapshot
    observation: ObservationSnapshot

    def __post_init__(self) -> None:
        if self.runtime.run_id != self.start.runtime.run_id:
            raise RuntimeInvariantError("authority tick commit changed run ID")
        if self.runtime.generation != self.start.runtime.generation:
            raise RuntimeInvariantError("authority tick commit changed generation")
        if self.runtime.tick != self.start.next_tick:
            raise RuntimeInvariantError("authority tick commit did not reach its declared next tick")
        if self.runtime.sim_time_seconds <= self.start.runtime.sim_time_seconds:
            raise RuntimeInvariantError("authority tick commit simulation time did not advance")
        _require_committed_envelope(self.runtime, self.world_state, self.observation)


@dataclass(frozen=True, slots=True)
class AuthorityParticipantClose:
    runtime: RuntimeSnapshot
    reason: AuthorityCloseReason
    cause: BaseException | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.reason, AuthorityCloseReason):
            raise RuntimeInvariantError("authority participant close reason is invalid")
        if self.cause is not None and not isinstance(self.cause, BaseException):
            raise RuntimeInvariantError("authority participant close cause must be an exception or None")


@runtime_checkable
class AuthorityTickParticipant(Protocol):
    """Synchronous, non-blocking lifecycle run only by simulation authority."""

    def prepare(self, context: AuthorityPrepareContext) -> None: ...

    def generation_started(self, context: AuthorityGenerationStarted) -> None: ...

    def before_physics(self, context: AuthorityTickStart) -> None: ...

    def after_commit(
        self,
        context: AuthorityTickCommit,
    ) -> AuthorityPostCommitDirective | None: ...

    def generation_ending(self, context: AuthorityGenerationEnding) -> None: ...

    def close(self, context: AuthorityParticipantClose) -> None: ...


@dataclass(frozen=True, slots=True)
class AuthorityParticipantSpec:
    participant_id: str
    order: int
    participant: AuthorityTickParticipant

    def __post_init__(self) -> None:
        if not isinstance(self.participant_id, str) or not _PARTICIPANT_ID.fullmatch(self.participant_id):
            raise AuthorityParticipantRegistrationError(
                "authority participant ID must be a stable non-empty identifier"
            )
        if not isinstance(self.order, int) or isinstance(self.order, bool):
            raise AuthorityParticipantRegistrationError("authority participant order must be an integer")
        if not isinstance(self.participant, AuthorityTickParticipant):
            raise AuthorityParticipantRegistrationError(
                f"authority participant {self.participant_id!r} does not implement AuthorityTickParticipant"
            )


def _require_same_generation(
    runtime: RuntimeSnapshot,
    world_state: WorldStateSnapshot,
    observation: ObservationSnapshot,
) -> None:
    if runtime.run_id != world_state.run_id or runtime.run_id != observation.run_id:
        raise RuntimeInvariantError("authority participant snapshots changed run ID")
    if runtime.generation != world_state.generation or runtime.generation != observation.generation:
        raise RuntimeInvariantError("authority participant snapshots changed generation")


def _require_committed_envelope(
    runtime: RuntimeSnapshot,
    world_state: WorldStateSnapshot,
    observation: ObservationSnapshot,
) -> None:
    _require_same_generation(runtime, world_state, observation)
    expected = (runtime.tick, runtime.sim_time_seconds)
    if (world_state.sim_tick, world_state.sim_time_s) != expected:
        raise RuntimeInvariantError("authority participant world-state snapshot is not the committed runtime tick")
    if (observation.sim_tick, observation.sim_time_s) != expected:
        raise RuntimeInvariantError("authority participant observation is not the committed runtime tick")
