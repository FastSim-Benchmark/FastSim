"""Trusted Runtime participant for deterministic authority-tick control."""

from __future__ import annotations

from fastsim.runtime import (
    AuthorityGenerationEnding,
    AuthorityGenerationStarted,
    AuthorityParticipantClose,
    AuthorityParticipantSpec,
    AuthorityPostCommitDirective,
    AuthorityPrepareContext,
    AuthorityTickCommit,
    AuthorityTickStart,
)

from .contracts import AuthorityActuationPort
from .executor import ControlChunkExecutor


class ControlAuthorityDriver:
    """Synchronous non-blocking bridge from Runtime ticks to ControlChunkExecutor."""

    def __init__(self, executor: ControlChunkExecutor, actuation: AuthorityActuationPort) -> None:
        if not isinstance(executor, ControlChunkExecutor):
            raise TypeError("control authority driver requires ControlChunkExecutor")
        if not isinstance(actuation, AuthorityActuationPort):
            raise TypeError("control authority driver requires AuthorityActuationPort")
        self._executor = executor
        self._actuation = actuation
        self._executor._bind_actuation_port(actuation)

    def participant_spec(self, *, order: int = 100) -> AuthorityParticipantSpec:
        return AuthorityParticipantSpec("fastsim.control", order, self)

    def prepare(self, context: AuthorityPrepareContext) -> None:
        self._executor._authority_prepare(context)

    def generation_started(self, context: AuthorityGenerationStarted) -> None:
        self._executor._authority_generation_started(context)

    def before_physics(self, context: AuthorityTickStart) -> None:
        self._executor._authority_before_physics(context)

    def after_commit(self, context: AuthorityTickCommit) -> AuthorityPostCommitDirective | None:
        if self._executor._authority_after_commit(context):
            return AuthorityPostCommitDirective.PAUSE
        return None

    def generation_ending(self, context: AuthorityGenerationEnding) -> None:
        self._executor._authority_generation_ending(context)

    def close(self, context: AuthorityParticipantClose) -> None:
        self._executor._authority_close(context)


__all__ = ("ControlAuthorityDriver",)
