"""Private Runtime-authority bridge for public scene commands."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, ClassVar, NoReturn, cast

from fastsim.runtime import (
    InvalidRuntimeStateError,
    MailboxFullError,
    RuntimeBackend,
    RuntimeCommandError,
    RuntimeFailedError,
    RuntimeGenerationChangedError,
    RuntimeSnapshot,
    RuntimeState,
    TicketCancelledError,
    TicketExpiredError,
    TicketTimeoutError,
)
from fastsim.runtime.scene_command import (
    SceneCommand,
    SceneCommandError,
    SceneCommandErrorCode,
    SceneCommandResult,
    SceneCommandService,
    SceneCommandStatus,
)

from .adapter import _UniRoboSimAdapter

_COMMAND_FAILURE = "scene command failed at the runtime authority boundary"
_MUTABLE_STATES = frozenset({RuntimeState.READY, RuntimeState.RUNNING, RuntimeState.PAUSED})


@dataclass(frozen=True, slots=True)
class _ApplySceneCommand:
    operation: ClassVar[str] = "scene.command"
    command: SceneCommand
    mark_scene_mutated: Callable[[int], None] | None = None

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> SceneCommandResult:
        if type(backend) is not _UniRoboSimAdapter:
            raise RuntimeError("scene command authority backend is unavailable")
        result = backend._apply_scene_command(self.command, context)
        if result.status is SceneCommandStatus.APPLIED and self.mark_scene_mutated is not None:
            self.mark_scene_mutated(result.generation)
        return result


class _SceneCommandRoot:
    """Own one public facade and submit every mutation through Runtime."""

    __slots__ = (
        "__closed",
        "__lock",
        "__mark_scene_mutated",
        "__run_id",
        "__runtime_snapshot",
        "__submit",
        "service",
    )

    def __init__(self, *, run_id: str, mark_scene_mutated: Any = None) -> None:
        if type(run_id) is not str or not run_id:
            raise TypeError("scene command root requires a non-empty run_id")
        if mark_scene_mutated is not None and not callable(mark_scene_mutated):
            raise TypeError("scene command mutation callback must be callable or None")
        self.__run_id = run_id
        self.__submit: Any = None
        self.__runtime_snapshot: Any = None
        self.__mark_scene_mutated = mark_scene_mutated
        self.__closed = False
        self.__lock = threading.Lock()
        self.service = SceneCommandService(self._execute)

    def _bind_authority(self, submit: Any, runtime_snapshot: Any) -> None:
        if not callable(submit) or not callable(runtime_snapshot):
            raise TypeError("scene command authority ports must be callable")
        with self.__lock:
            if self.__closed or self.__submit is not None or self.__runtime_snapshot is not None:
                raise RuntimeError("scene command authority ports may be bound exactly once")
            self.__submit = submit
            self.__runtime_snapshot = runtime_snapshot

    def _close(self) -> None:
        with self.__lock:
            self.__closed = True
            self.__submit = None
            self.__runtime_snapshot = None
            self.__mark_scene_mutated = None

    def _execute(self, command: SceneCommand, deadline_s: float | None) -> SceneCommandResult:
        started = time.monotonic()
        submit, snapshot_port, mark_scene_mutated = self._ports(command)
        before = self._snapshot(snapshot_port, command)
        expected_generation = before.generation if command.expected_generation is None else command.expected_generation
        pinned = replace(command, expected_generation=expected_generation)
        remaining = _remaining(started, deadline_s)
        ticket: Any = None
        try:
            ticket = submit(
                _ApplySceneCommand(pinned, mark_scene_mutated),
                submit_timeout=remaining,
                execute_deadline_seconds=remaining,
            )
            result = _settle(ticket, _remaining(started, deadline_s))
        except SceneCommandError:
            raise
        except (TicketTimeoutError, TicketExpiredError) as error:
            if ticket is not None:
                ticket.cancel()
            _scrub(error)
            self._raise(
                SceneCommandErrorCode.TIMEOUT,
                "scene command exceeded its deadline",
                pinned,
                expected_generation,
            )
        except TicketCancelledError as error:
            _scrub(error)
            self._raise(
                SceneCommandErrorCode.UNAVAILABLE,
                "scene command was cancelled before settlement",
                pinned,
                expected_generation,
            )
        except RuntimeGenerationChangedError as error:
            _scrub(error)
            self._raise(
                SceneCommandErrorCode.STALE_GENERATION,
                "scene command crossed a reset generation boundary",
                pinned,
                expected_generation,
            )
        except InvalidRuntimeStateError as error:
            _scrub(error)
            self._raise(
                SceneCommandErrorCode.CLOSED,
                "scene command is unavailable in the current Run state",
                pinned,
                expected_generation,
            )
        except (MailboxFullError, RuntimeFailedError) as error:
            _scrub(error)
            self._raise(SceneCommandErrorCode.UNAVAILABLE, _COMMAND_FAILURE, pinned, expected_generation)
        except RuntimeCommandError as error:
            _scrub(error)
            self._raise(SceneCommandErrorCode.BACKEND_ERROR, _COMMAND_FAILURE, pinned, expected_generation)
        except BaseException as error:
            _scrub(error)
            self._raise(SceneCommandErrorCode.UNAVAILABLE, _COMMAND_FAILURE, pinned, expected_generation)
        if type(result) is not SceneCommandResult:
            self._raise(SceneCommandErrorCode.INTEGRITY, _COMMAND_FAILURE, pinned, expected_generation)
        after = self._snapshot(snapshot_port, pinned)
        if (
            after.run_id != before.run_id
            or after.generation != expected_generation
            or result.run_id != after.run_id
            or result.generation != after.generation
            or result.command_id != pinned.command_id
            or result.entity_id != pinned.entity_id
            or result.kind is not pinned.kind
            or result.drag_id != pinned.drag_id
        ):
            self._raise(
                SceneCommandErrorCode.STALE_GENERATION,
                "scene command settlement belongs to a stale generation",
                pinned,
                expected_generation,
            )
        return result

    def _ports(self, command: SceneCommand) -> tuple[Any, Any, Callable[[int], None] | None]:
        with self.__lock:
            submit = self.__submit
            snapshot_port = self.__runtime_snapshot
            mark_scene_mutated = self.__mark_scene_mutated
            closed = self.__closed
        if closed:
            self._raise(SceneCommandErrorCode.CLOSED, "scene command service is closed", command)
        if submit is None or snapshot_port is None:
            self._raise(SceneCommandErrorCode.UNAVAILABLE, "scene command service is not bound", command)
        return submit, snapshot_port, mark_scene_mutated

    def _snapshot(self, snapshot_port: Any, command: SceneCommand) -> RuntimeSnapshot:
        try:
            snapshot = snapshot_port()
        except BaseException as error:
            _scrub(error)
            self._raise(SceneCommandErrorCode.UNAVAILABLE, _COMMAND_FAILURE, command)
        if type(snapshot) is not RuntimeSnapshot or snapshot.run_id != self.__run_id:
            self._raise(SceneCommandErrorCode.INTEGRITY, _COMMAND_FAILURE, command)
        if snapshot.state not in _MUTABLE_STATES or snapshot.generation <= 0:
            code = (
                SceneCommandErrorCode.CLOSED
                if snapshot.state in {RuntimeState.STOPPED, RuntimeState.CLOSED, RuntimeState.STOPPING}
                else SceneCommandErrorCode.UNAVAILABLE
            )
            self._raise(code, f"scene command requires a prepared Run, got {snapshot.state.value}", command)
        return snapshot

    def _raise(
        self,
        code: SceneCommandErrorCode,
        message: str,
        command: SceneCommand,
        generation: int | None = None,
    ) -> NoReturn:
        raise SceneCommandError(
            code,
            message,
            command_id=command.command_id,
            entity_id=command.entity_id,
            generation=generation,
        ) from None


def _remaining(started: float, deadline_s: float | None) -> float | None:
    if deadline_s is None:
        return None
    remaining = deadline_s - (time.monotonic() - started)
    if remaining <= 0.0:
        raise SceneCommandError(SceneCommandErrorCode.TIMEOUT, "scene command exceeded its deadline") from None
    return remaining


def _settle(ticket: Any, timeout: float | None) -> SceneCommandResult:
    """Cancel pending work at the deadline, but linearize work already running."""

    try:
        return cast(SceneCommandResult, ticket.result(timeout))
    except TicketTimeoutError:
        if ticket.cancel():
            raise
        return cast(SceneCommandResult, ticket.result(None))


def _scrub(error: BaseException) -> None:
    try:
        error.__traceback__ = None
        error.__cause__ = None
        error.__context__ = None
    except BaseException:
        return


__all__: tuple[str, ...] = ()
