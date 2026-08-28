"""Backend-neutral runtime scene-mutation values and service facade."""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from hashlib import blake2s
from typing import final

from ._validation import normalize_timeout

SCENE_COMMAND_SERVICE_KEY = "scene.command"
SCENE_COMMAND_SERVICE_ID = "fastsim.scene.command@1"
SCENE_POSE_COMMAND_CAPABILITY = "scene.command.pose@1"
SCENE_DRAG_COMMAND_CAPABILITY = "scene.command.drag@1"
SCENE_ATTACHMENT_COMMAND_CAPABILITY = "scene.command.attachment@1"

_COMMAND_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$")
_ENTITY_ID = re.compile(
    r"^(?:environment|(?:robots|articulations|objects|deformables|fluids|sensors|lights)\."
    r"[A-Za-z][A-Za-z0-9_-]{0,127})$"
)
_ERROR_CODE = re.compile(r"^[a-z][a-z0-9_.-]{0,127}$")
_MAX_GENERATION = 2**63 - 1
_MESSAGE_LIMIT = 4096


class SceneCommandKind(StrEnum):
    """Supported mutations of an already-loaded scene entity."""

    SET_POSE = "set_pose"
    ATTACH = "attach"
    DETACH = "detach"
    DRAG_BEGIN = "drag_begin"
    DRAG_UPDATE = "drag_update"
    DRAG_END = "drag_end"
    DRAG_CANCEL = "drag_cancel"


class SceneCommandStatus(StrEnum):
    """Stable settlement returned by every accepted backend command."""

    APPLIED = "applied"
    DUPLICATE = "duplicate"
    REJECTED = "rejected"


class SceneCommandErrorCode(StrEnum):
    """Failures at the FastSim service boundary, before a backend settlement."""

    BACKEND_ERROR = "backend_error"
    CLOSED = "closed"
    INTEGRITY = "integrity"
    INVALID_REQUEST = "invalid_request"
    STALE_GENERATION = "stale_generation"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"


class SceneCommandError(RuntimeError):
    """Detached failure from the Runtime authority boundary."""

    def __init__(
        self,
        code: SceneCommandErrorCode,
        message: str,
        *,
        command_id: str | None = None,
        entity_id: str | None = None,
        generation: int | None = None,
    ) -> None:
        if type(code) is not SceneCommandErrorCode:
            raise TypeError("scene command error code is invalid")
        if type(message) is not str or not message or "\x00" in message:
            raise TypeError("scene command error message must be a non-empty string")
        if command_id is not None:
            command_id = _identifier(command_id, "command_id")
        if entity_id is not None:
            entity_id = _entity_id(entity_id)
        if generation is not None:
            generation = _generation(generation)
        self.code = code
        self.message = message[:_MESSAGE_LIMIT]
        self.command_id = command_id
        self.entity_id = entity_id
        self.generation = generation
        self.service_id = SCENE_COMMAND_SERVICE_ID
        super().__init__(f"{self.service_id}: {self.code.value}: {self.message}")
        self.__cause__ = None
        self.__context__ = None


@dataclass(frozen=True, slots=True)
class SceneCommandPose:
    """World-frame pose used by scene mutations without an API-layer dependency."""

    xyz_m: tuple[float, float, float]
    quat_xyzw: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 1.0)

    def __post_init__(self) -> None:
        object.__setattr__(self, "xyz_m", _vector3(self.xyz_m, "xyz_m"))
        object.__setattr__(self, "quat_xyzw", _unit_quaternion(self.quat_xyzw))


@dataclass(frozen=True, slots=True)
class SceneCommand:
    """One validated command before it enters Runtime authority.

    ``expected_generation=None`` means "bind to the committed generation at
    submission".  It never means that generation checks are disabled.
    """

    command_id: str
    entity_id: str
    kind: SceneCommandKind
    expected_generation: int | None = None
    target_pose: SceneCommandPose | None = None
    drag_id: str | None = None
    grab_point_world_m: tuple[float, float, float] | None = None
    attachment_id: str | None = None
    parent_entity_id: str | None = None
    parent_link_name: str | None = None
    child_link_name: str | None = None
    parent_T_child: SceneCommandPose | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "command_id", _identifier(self.command_id, "command_id"))
        object.__setattr__(self, "entity_id", _entity_id(self.entity_id))
        if type(self.kind) is not SceneCommandKind:
            raise TypeError("scene command kind is invalid")
        if self.expected_generation is not None:
            object.__setattr__(self, "expected_generation", _generation(self.expected_generation))
        if self.target_pose is not None and type(self.target_pose) is not SceneCommandPose:
            raise TypeError("scene command target_pose must be an exact SceneCommandPose or None")
        drag_command = self.kind in {
            SceneCommandKind.DRAG_BEGIN,
            SceneCommandKind.DRAG_UPDATE,
            SceneCommandKind.DRAG_END,
            SceneCommandKind.DRAG_CANCEL,
        }
        if drag_command:
            if self.drag_id is None:
                raise ValueError("drag commands require drag_id")
            object.__setattr__(self, "drag_id", _identifier(self.drag_id, "drag_id"))
        elif self.drag_id is not None or self.grab_point_world_m is not None:
            raise ValueError("set_pose cannot contain drag fields")
        if self.kind in {SceneCommandKind.SET_POSE, SceneCommandKind.DRAG_UPDATE}:
            if self.target_pose is None:
                raise ValueError(f"{self.kind.value} requires target_pose")
        elif self.target_pose is not None:
            raise ValueError(f"{self.kind.value} cannot contain target_pose")
        if self.kind is SceneCommandKind.DRAG_BEGIN:
            if self.grab_point_world_m is None:
                raise ValueError("drag_begin requires grab_point_world_m")
            object.__setattr__(
                self,
                "grab_point_world_m",
                _vector3(self.grab_point_world_m, "grab_point_world_m"),
            )
        elif self.grab_point_world_m is not None:
            raise ValueError("only drag_begin may contain grab_point_world_m")
        attachment_command = self.kind in {SceneCommandKind.ATTACH, SceneCommandKind.DETACH}
        attachment_fields = (
            self.attachment_id,
            self.parent_entity_id,
            self.parent_link_name,
            self.child_link_name,
            self.parent_T_child,
        )
        if not attachment_command and any(value is not None for value in attachment_fields):
            raise ValueError("non-attachment commands cannot contain attachment fields")
        if attachment_command:
            if self.attachment_id is None:
                raise ValueError("attachment commands require attachment_id")
            object.__setattr__(self, "attachment_id", _identifier(self.attachment_id, "attachment_id"))
        if self.kind is SceneCommandKind.ATTACH:
            if self.parent_entity_id is None:
                raise ValueError("attach requires parent_entity_id")
            object.__setattr__(self, "parent_entity_id", _entity_id(self.parent_entity_id))
            if self.parent_entity_id == self.entity_id:
                raise ValueError("an attachment must connect two different entities")
            for name in ("parent_link_name", "child_link_name"):
                value = getattr(self, name)
                if value is not None:
                    object.__setattr__(self, name, _identifier(value, name))
            if self.parent_T_child is not None and type(self.parent_T_child) is not SceneCommandPose:
                raise TypeError("parent_T_child must be an exact SceneCommandPose or None")
        elif self.kind is SceneCommandKind.DETACH and any(
            value is not None
            for value in (
                self.parent_entity_id,
                self.parent_link_name,
                self.child_link_name,
                self.parent_T_child,
            )
        ):
            raise ValueError("detach accepts only entity_id and attachment_id")


@dataclass(frozen=True, slots=True)
class SceneCommandResult:
    """Portable settlement of one command at one scene sequence and tick."""

    command_id: str
    entity_id: str
    kind: SceneCommandKind
    status: SceneCommandStatus
    run_id: str
    generation: int
    scene_sequence: int
    sim_tick: int
    sim_time_s: float
    drag_id: str | None = None
    error_code: str | None = None
    message: str | None = None
    attachment_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "command_id", _identifier(self.command_id, "command_id"))
        object.__setattr__(self, "entity_id", _entity_id(self.entity_id))
        if type(self.kind) is not SceneCommandKind or type(self.status) is not SceneCommandStatus:
            raise TypeError("scene command result kind/status is invalid")
        if type(self.run_id) is not str or not self.run_id or len(self.run_id) > 256 or "\x00" in self.run_id:
            raise ValueError("scene command result run_id is invalid")
        object.__setattr__(self, "generation", _generation(self.generation))
        if type(self.scene_sequence) is not int or not 0 <= self.scene_sequence <= _MAX_GENERATION:
            raise ValueError("scene command result scene_sequence is invalid")
        if type(self.sim_tick) is not int or not 0 <= self.sim_tick <= _MAX_GENERATION:
            raise ValueError("scene command result sim_tick is invalid")
        if type(self.sim_time_s) not in {int, float} or not math.isfinite(float(self.sim_time_s)):
            raise ValueError("scene command result sim_time_s must be finite")
        if float(self.sim_time_s) < 0.0:
            raise ValueError("scene command result sim_time_s must be non-negative")
        object.__setattr__(self, "sim_time_s", float(self.sim_time_s))
        if self.drag_id is not None:
            object.__setattr__(self, "drag_id", _identifier(self.drag_id, "drag_id"))
        if self.attachment_id is not None:
            object.__setattr__(self, "attachment_id", _identifier(self.attachment_id, "attachment_id"))
        rejected = self.status is SceneCommandStatus.REJECTED
        if rejected != (self.error_code is not None):
            raise ValueError("only rejected scene command results require error_code")
        if self.error_code is not None and _ERROR_CODE.fullmatch(self.error_code) is None:
            raise ValueError("scene command result error_code is invalid")
        if self.message is not None:
            if type(self.message) is not str or not self.message or "\x00" in self.message:
                raise ValueError("scene command result message is invalid")
            object.__setattr__(self, "message", self.message[:_MESSAGE_LIMIT])


@final
class SceneCommandService:
    """Synchronous command facade backed by Runtime's authority mailbox."""

    __slots__ = ("__execute",)

    service_id = SCENE_COMMAND_SERVICE_ID

    def __init__(self, execute: Callable[[SceneCommand, float | None], SceneCommandResult]) -> None:
        if not callable(execute):
            raise TypeError("scene command service requires a callable execution port")
        self.__execute = execute

    def execute(self, command: SceneCommand, deadline_s: float | None = None) -> SceneCommandResult:
        if type(command) is not SceneCommand:
            raise SceneCommandError(
                SceneCommandErrorCode.INVALID_REQUEST,
                "command must be an exact SceneCommand",
            ) from None
        deadline = normalize_timeout(deadline_s, "scene command deadline", positive=True)
        return self.__execute(command, deadline)

    def set_pose(
        self,
        entity_id: str,
        *,
        xyz_m: Sequence[float],
        quat_xyzw: Sequence[float] = (0.0, 0.0, 0.0, 1.0),
        generation: int | None = None,
        command_id: str | None = None,
        deadline_s: float | None = None,
    ) -> SceneCommandResult:
        command = SceneCommand(
            command_id=_new_id("scene") if command_id is None else command_id,
            entity_id=entity_id,
            kind=SceneCommandKind.SET_POSE,
            expected_generation=generation,
            target_pose=_pose(xyz_m, quat_xyzw),
        )
        return self.execute(command, deadline_s)

    def begin_drag(
        self,
        entity_id: str,
        *,
        grab_point_world_m: Sequence[float],
        generation: int | None = None,
        command_id: str | None = None,
        drag_id: str | None = None,
        deadline_s: float | None = None,
    ) -> SceneCommandResult:
        effective_command_id = _new_id("scene") if command_id is None else command_id
        command = SceneCommand(
            command_id=effective_command_id,
            entity_id=entity_id,
            kind=SceneCommandKind.DRAG_BEGIN,
            expected_generation=generation,
            drag_id=_derived_id("drag", effective_command_id) if drag_id is None else drag_id,
            grab_point_world_m=_vector3(grab_point_world_m, "grab_point_world_m"),
        )
        return self.execute(command, deadline_s)

    def attach(
        self,
        child_entity_id: str,
        *,
        parent_entity_id: str,
        parent_link_name: str | None = None,
        child_link_name: str | None = None,
        parent_T_child_xyz_m: Sequence[float] | None = None,
        parent_T_child_quat_xyzw: Sequence[float] = (0.0, 0.0, 0.0, 1.0),
        generation: int | None = None,
        command_id: str | None = None,
        attachment_id: str | None = None,
        deadline_s: float | None = None,
    ) -> SceneCommandResult:
        """Create a fixed relationship between rigid-body or articulation-link endpoints."""

        effective_command_id = _new_id("scene") if command_id is None else command_id
        command = SceneCommand(
            command_id=effective_command_id,
            entity_id=child_entity_id,
            kind=SceneCommandKind.ATTACH,
            expected_generation=generation,
            attachment_id=(
                _derived_id("attachment", effective_command_id)
                if attachment_id is None
                else attachment_id
            ),
            parent_entity_id=parent_entity_id,
            parent_link_name=parent_link_name,
            child_link_name=child_link_name,
            parent_T_child=(
                None
                if parent_T_child_xyz_m is None
                else _pose(parent_T_child_xyz_m, parent_T_child_quat_xyzw)
            ),
        )
        return self.execute(command, deadline_s)

    def detach(
        self,
        child_entity_id: str,
        attachment_id: str,
        *,
        generation: int | None = None,
        command_id: str | None = None,
        deadline_s: float | None = None,
    ) -> SceneCommandResult:
        """Remove one active physical relationship without teleporting the child."""

        return self.execute(
            SceneCommand(
                command_id=_new_id("scene") if command_id is None else command_id,
                entity_id=child_entity_id,
                kind=SceneCommandKind.DETACH,
                expected_generation=generation,
                attachment_id=attachment_id,
            ),
            deadline_s,
        )

    def update_drag(
        self,
        entity_id: str,
        drag_id: str,
        *,
        xyz_m: Sequence[float],
        quat_xyzw: Sequence[float] = (0.0, 0.0, 0.0, 1.0),
        generation: int | None = None,
        command_id: str | None = None,
        deadline_s: float | None = None,
    ) -> SceneCommandResult:
        command = SceneCommand(
            command_id=_new_id("scene") if command_id is None else command_id,
            entity_id=entity_id,
            kind=SceneCommandKind.DRAG_UPDATE,
            expected_generation=generation,
            target_pose=_pose(xyz_m, quat_xyzw),
            drag_id=drag_id,
        )
        return self.execute(command, deadline_s)

    def end_drag(
        self,
        entity_id: str,
        drag_id: str,
        *,
        generation: int | None = None,
        command_id: str | None = None,
        deadline_s: float | None = None,
    ) -> SceneCommandResult:
        return self.execute(
            SceneCommand(
                command_id=_new_id("scene") if command_id is None else command_id,
                entity_id=entity_id,
                kind=SceneCommandKind.DRAG_END,
                expected_generation=generation,
                drag_id=drag_id,
            ),
            deadline_s,
        )

    def cancel_drag(
        self,
        entity_id: str,
        drag_id: str,
        *,
        generation: int | None = None,
        command_id: str | None = None,
        deadline_s: float | None = None,
    ) -> SceneCommandResult:
        return self.execute(
            SceneCommand(
                command_id=_new_id("scene") if command_id is None else command_id,
                entity_id=entity_id,
                kind=SceneCommandKind.DRAG_CANCEL,
                expected_generation=generation,
                drag_id=drag_id,
            ),
            deadline_s,
        )


def _pose(xyz_m: Sequence[float], quat_xyzw: Sequence[float]) -> SceneCommandPose:
    return SceneCommandPose(
        _vector3(xyz_m, "xyz_m"),
        _unit_quaternion(quat_xyzw),
    )


def _vector(value: Sequence[float], size: int, name: str) -> tuple[float, ...]:
    if isinstance(value, (str, bytes)):
        raise TypeError(f"{name} must contain {size} numbers")
    try:
        values = tuple(float(item) for item in value)
    except (TypeError, ValueError, OverflowError):
        raise TypeError(f"{name} must contain {size} numbers") from None
    if len(values) != size or any(not math.isfinite(item) for item in values):
        raise ValueError(f"{name} must contain {size} finite numbers")
    return values


def _unit_quaternion(value: Sequence[float]) -> tuple[float, float, float, float]:
    values = _vector(value, 4, "quat_xyzw")
    norm = math.sqrt(sum(item * item for item in values))
    if not math.isclose(norm, 1.0, rel_tol=1.0e-6, abs_tol=1.0e-6):
        raise ValueError("quat_xyzw must be a unit quaternion")
    return values[0], values[1], values[2], values[3]


def _vector3(value: Sequence[float], name: str) -> tuple[float, float, float]:
    values = _vector(value, 3, name)
    return values[0], values[1], values[2]


def _identifier(value: object, name: str) -> str:
    if type(value) is not str or _COMMAND_ID.fullmatch(value) is None:
        raise ValueError(f"{name} must be a bounded portable identifier")
    return value


def _entity_id(value: object) -> str:
    if type(value) is not str or _ENTITY_ID.fullmatch(value) is None:
        raise ValueError("entity_id must identify one canonical FastSim scene entity")
    return value


def _generation(value: object) -> int:
    if type(value) is not int or not 1 <= value <= _MAX_GENERATION:
        raise ValueError("generation must be a bounded positive exact integer")
    return value


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def _derived_id(prefix: str, source: str) -> str:
    candidate = f"{prefix}-{source}"
    if len(candidate) <= 128:
        return candidate
    digest = blake2s(source.encode("ascii"), digest_size=16).hexdigest()
    retained = 128 - len(prefix) - len(digest) - 2
    return f"{prefix}-{source[:retained]}-{digest}"


__all__ = (
    "SCENE_ATTACHMENT_COMMAND_CAPABILITY",
    "SCENE_COMMAND_SERVICE_ID",
    "SCENE_COMMAND_SERVICE_KEY",
    "SCENE_DRAG_COMMAND_CAPABILITY",
    "SCENE_POSE_COMMAND_CAPABILITY",
    "SceneCommand",
    "SceneCommandError",
    "SceneCommandErrorCode",
    "SceneCommandKind",
    "SceneCommandPose",
    "SceneCommandResult",
    "SceneCommandService",
    "SceneCommandStatus",
)
