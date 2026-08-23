"""Pure controller mappings that never receive a simulator backend."""

from __future__ import annotations

import bisect
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

from .contracts import (
    ActuatorResource,
    AppliedTrackCommand,
    ChunkStatus,
    CommandSpaceId,
    ControllerId,
    ControlTrack,
    InterpolationMode,
    TerminalPolicy,
)
from .errors import (
    ControllerLifecycleError,
    ControlValidationError,
    UnknownControllerError,
    UnsupportedControlError,
)
from .spaces import CommandSpaceDefinition, CommandSpaceRegistry


def _sequence(value: object, label: str) -> tuple[object, ...]:
    if isinstance(value, (str, bytes, bytearray)):
        raise ControlValidationError(f"{label} must be a sequence, not text or bytes")
    try:
        return tuple(value)  # type: ignore[arg-type]
    except TypeError as error:
        raise ControlValidationError(f"{label} must be a sequence") from error


@dataclass(frozen=True, slots=True)
class ControllerDescriptor:
    controller_id: ControllerId
    command_spaces: frozenset[CommandSpaceId]
    terminal_policies: frozenset[TerminalPolicy]
    supports_convergence: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.controller_id, str):
            object.__setattr__(self, "controller_id", ControllerId(self.controller_id))
        if not isinstance(self.controller_id, ControllerId):
            raise ControlValidationError("controller descriptor requires ControllerId")
        spaces = frozenset(
            CommandSpaceId(item) if isinstance(item, str) else item
            for item in _sequence(self.command_spaces, "controller command spaces")
        )
        if not spaces or any(not isinstance(item, CommandSpaceId) for item in spaces):
            raise ControlValidationError("controller must support at least one command space")
        policies: set[TerminalPolicy] = set()
        try:
            policies = {
                item if isinstance(item, TerminalPolicy) else TerminalPolicy(item)
                for item in _sequence(self.terminal_policies, "controller terminal policies")
            }
        except (TypeError, ValueError) as error:
            raise ControlValidationError("controller contains an unknown terminal policy") from error
        if not policies:
            raise ControlValidationError("controller must support at least one terminal policy")
        if not isinstance(self.supports_convergence, bool):
            raise ControlValidationError("controller supports_convergence must be boolean")
        object.__setattr__(self, "command_spaces", spaces)
        object.__setattr__(self, "terminal_policies", frozenset(policies))


class ControllerResetReason(StrEnum):
    GENERATION_STARTED = "generation_started"
    GENERATION_ENDED = "generation_ended"
    EXECUTOR_CLOSED = "executor_closed"


@dataclass(frozen=True, slots=True)
class ControllerOwnershipContext:
    chunk_id: str
    session_id: str
    generation: int
    resource: ActuatorResource

    def __post_init__(self) -> None:
        if not isinstance(self.chunk_id, str) or not self.chunk_id:
            raise ControlValidationError("controller ownership requires chunk_id")
        if not isinstance(self.session_id, str) or not self.session_id:
            raise ControlValidationError("controller ownership requires session_id")
        if not isinstance(self.generation, int) or isinstance(self.generation, bool) or self.generation <= 0:
            raise ControlValidationError("controller ownership generation must be positive")
        if not isinstance(self.resource, ActuatorResource):
            raise ControlValidationError("controller ownership requires ActuatorResource")


@dataclass(frozen=True, slots=True)
class ControllerReleaseContext:
    ownership: ControllerOwnershipContext
    status: ChunkStatus

    def __post_init__(self) -> None:
        if not isinstance(self.ownership, ControllerOwnershipContext):
            raise ControlValidationError("controller release requires ownership context")
        try:
            status = self.status if isinstance(self.status, ChunkStatus) else ChunkStatus(self.status)
        except (TypeError, ValueError) as error:
            raise ControlValidationError("controller release status is invalid") from error
        if status in {
            ChunkStatus.PENDING,
            ChunkStatus.QUEUED,
            ChunkStatus.SCHEDULED,
            ChunkStatus.RUNNING,
        }:
            raise ControlValidationError("controller release requires a terminal chunk status")
        object.__setattr__(self, "status", status)


@dataclass(frozen=True, slots=True)
class ControllerResetContext:
    generation: int | None
    reason: ControllerResetReason

    def __post_init__(self) -> None:
        if self.generation is not None and (
            not isinstance(self.generation, int) or isinstance(self.generation, bool) or self.generation <= 0
        ):
            raise ControlValidationError("controller reset generation must be positive or None")
        try:
            reason = (
                self.reason if isinstance(self.reason, ControllerResetReason) else ControllerResetReason(self.reason)
            )
        except (TypeError, ValueError) as error:
            raise ControlValidationError("controller reset reason is invalid") from error
        object.__setattr__(self, "reason", reason)


@runtime_checkable
class Controller(Protocol):
    @property
    def descriptor(self) -> ControllerDescriptor: ...

    def normalize(
        self,
        track: ControlTrack,
        *,
        values: tuple[float, ...],
    ) -> AppliedTrackCommand: ...

    def acquire(self, context: ControllerOwnershipContext) -> None: ...

    def release(self, context: ControllerReleaseContext) -> None: ...

    def reset(self, context: ControllerResetContext) -> None: ...

    def close(self) -> None: ...


class PassthroughController:
    """A backend-neutral named-axis mapper for adapter-resolved controllers."""

    def __init__(self, descriptor: ControllerDescriptor):
        self._descriptor = descriptor

    @property
    def descriptor(self) -> ControllerDescriptor:
        return self._descriptor

    def normalize(self, track: ControlTrack, *, values: tuple[float, ...]) -> AppliedTrackCommand:
        first = track.frames[0]
        if len(values) != len(first.axes):
            raise ControlValidationError("sampled controller values have the wrong shape")
        return AppliedTrackCommand(
            track_id=track.track_id,
            resource=track.resource,
            controller=track.controller,
            command_space=track.command_space,
            axes=first.axes,
            values=values,
            units=first.units,
            frame=first.frame,
            dtype=first.dtype,
        )

    def acquire(self, context: ControllerOwnershipContext) -> None:
        if not isinstance(context, ControllerOwnershipContext):
            raise TypeError("controller acquire requires ControllerOwnershipContext")

    def release(self, context: ControllerReleaseContext) -> None:
        if not isinstance(context, ControllerReleaseContext):
            raise TypeError("controller release requires ControllerReleaseContext")

    def reset(self, context: ControllerResetContext) -> None:
        if not isinstance(context, ControllerResetContext):
            raise TypeError("controller reset requires ControllerResetContext")

    def close(self) -> None:
        return None


class ControllerRegistry:
    """Instance-scoped controller registry with pure pre-backend normalization."""

    def __init__(
        self,
        command_spaces: CommandSpaceRegistry,
        controllers: Iterable[Controller] = (),
    ) -> None:
        self._spaces = command_spaces
        self._lock = threading.RLock()
        self._controllers: dict[ControllerId, Controller] = {}
        self._sealed = False
        self._close_attempted = False
        self._close_error: ControllerLifecycleError | None = None
        for controller in controllers:
            self.register(controller)

    def register(self, controller: Controller) -> None:
        if not isinstance(controller, Controller):
            raise TypeError("controller does not implement Controller")
        descriptor = controller.descriptor
        with self._lock:
            if self._sealed:
                raise RuntimeError("controller registry is sealed")
            if descriptor.controller_id in self._controllers:
                raise ControlValidationError(f"duplicate controller: {descriptor.controller_id}")
            for space_id in descriptor.command_spaces:
                self._spaces.resolve(space_id)
            self._controllers[descriptor.controller_id] = controller

    def seal(self) -> None:
        with self._lock:
            self._spaces.seal()
            self._sealed = True

    @property
    def identifiers(self) -> tuple[ControllerId, ...]:
        with self._lock:
            return tuple(sorted(self._controllers))

    def resolve(self, controller_id: ControllerId | str) -> Controller:
        identity = ControllerId(controller_id) if isinstance(controller_id, str) else controller_id
        with self._lock:
            try:
                return self._controllers[identity]
            except KeyError as error:
                raise UnknownControllerError(f"unknown controller: {identity}") from error

    def resolve_command_space(self, command_space_id: CommandSpaceId | str) -> CommandSpaceDefinition:
        """Return the exact command-space definition used by this registry."""

        return self._spaces.resolve(command_space_id)

    def validate_track(self, track: ControlTrack, *, terminal: TerminalPolicy) -> None:
        self._spaces.validate(track)
        descriptor = self.resolve(track.controller).descriptor
        if track.command_space not in descriptor.command_spaces:
            raise UnsupportedControlError(
                f"controller {track.controller} does not support command space {track.command_space}"
            )
        if terminal not in descriptor.terminal_policies:
            raise UnsupportedControlError(
                f"controller {track.controller} does not support terminal policy {terminal.value}"
            )

    def normalize(self, track: ControlTrack, *, elapsed_s: float) -> tuple[AppliedTrackCommand, int]:
        values, frame_index = sample_track(track, elapsed_s)
        return self.resolve(track.controller).normalize(track, values=values), frame_index

    def supports_convergence(self, controller_id: ControllerId) -> bool:
        return self.resolve(controller_id).descriptor.supports_convergence

    def acquire(self, controller_id: ControllerId, context: ControllerOwnershipContext) -> None:
        self.resolve(controller_id).acquire(context)

    def release(self, controller_id: ControllerId, context: ControllerReleaseContext) -> None:
        self.resolve(controller_id).release(context)

    def reset(self, context: ControllerResetContext) -> None:
        if not isinstance(context, ControllerResetContext):
            raise TypeError("controller registry reset requires ControllerResetContext")
        failures: list[tuple[str, BaseException]] = []
        for controller_id in self.identifiers:
            try:
                self.resolve(controller_id).reset(context)
            except BaseException as error:
                failures.append((controller_id.value, error))
        if failures:
            raise ControllerLifecycleError("reset", tuple(failures))

    def close(self) -> None:
        with self._lock:
            if self._close_attempted:
                if self._close_error is not None:
                    raise self._close_error
                return
            self._close_attempted = True
        failures: list[tuple[str, BaseException]] = []
        for controller_id in self.identifiers:
            try:
                self.resolve(controller_id).close()
            except BaseException as error:
                failures.append((controller_id.value, error))
        if failures:
            aggregate = ControllerLifecycleError("close", tuple(failures))
            with self._lock:
                self._close_error = aggregate
            raise aggregate


def sample_track(track: ControlTrack, elapsed_s: float) -> tuple[tuple[float, ...], int]:
    """Sample one immutable track on simulation time.

    The returned index is the newest authored knot covered by this sample.  The
    caller records each newly covered index exactly once even when intermediate
    control ticks use interpolation.
    """

    if elapsed_s <= 0.0:
        return track.frames[0].values, 0
    times = tuple(frame.time_from_start_s for frame in track.frames)
    right = bisect.bisect_right(times, elapsed_s)
    previous_index = max(0, right - 1)
    if previous_index >= len(track.frames) - 1:
        return track.frames[-1].values, len(track.frames) - 1
    previous = track.frames[previous_index]
    following = track.frames[previous_index + 1]
    if track.interpolation is InterpolationMode.ZERO_ORDER_HOLD:
        return previous.values, previous_index
    width = following.time_from_start_s - previous.time_from_start_s
    fraction = (elapsed_s - previous.time_from_start_s) / width
    values = tuple(
        left + (right_value - left) * fraction
        for left, right_value in zip(previous.values, following.values, strict=True)
    )
    return values, previous_index


def default_passthrough_registry() -> ControllerRegistry:
    spaces = CommandSpaceRegistry.with_builtins()
    controllers = (
        PassthroughController(
            ControllerDescriptor(
                ControllerId("joint.passthrough@1"),
                frozenset(
                    {
                        CommandSpaceId("joint.position@1"),
                        CommandSpaceId("joint.velocity@1"),
                        CommandSpaceId("joint.effort@1"),
                        CommandSpaceId("joint.trajectory_point@1"),
                    }
                ),
                frozenset(TerminalPolicy),
            )
        ),
        PassthroughController(
            ControllerDescriptor(
                ControllerId("ee.passthrough@1"),
                frozenset(
                    {
                        CommandSpaceId("ee.pose@1"),
                        CommandSpaceId("ee.delta_pose@1"),
                        CommandSpaceId("ee.twist@1"),
                    }
                ),
                frozenset(TerminalPolicy),
            )
        ),
        PassthroughController(
            ControllerDescriptor(
                ControllerId("base.passthrough@1"),
                frozenset(
                    {
                        CommandSpaceId("base.pose@1"),
                        CommandSpaceId("base.velocity@1"),
                        CommandSpaceId("base.path_point@1"),
                        CommandSpaceId("base.trajectory_point@1"),
                    }
                ),
                frozenset(TerminalPolicy),
            )
        ),
        PassthroughController(
            ControllerDescriptor(
                ControllerId("gripper.passthrough@1"),
                frozenset({CommandSpaceId("gripper.position@1"), CommandSpaceId("gripper.effort@1")}),
                frozenset(TerminalPolicy),
            )
        ),
        PassthroughController(
            ControllerDescriptor(
                ControllerId("articulation.passthrough@1"),
                frozenset(
                    {
                        CommandSpaceId("articulation.position@1"),
                        CommandSpaceId("articulation.velocity@1"),
                        CommandSpaceId("articulation.effort@1"),
                    }
                ),
                frozenset(TerminalPolicy),
            )
        ),
    )
    registry = ControllerRegistry(spaces, controllers)
    registry.seal()
    return registry


__all__ = (
    "Controller",
    "ControllerDescriptor",
    "ControllerOwnershipContext",
    "ControllerRegistry",
    "ControllerReleaseContext",
    "ControllerResetContext",
    "ControllerResetReason",
    "PassthroughController",
    "default_passthrough_registry",
    "sample_track",
)
