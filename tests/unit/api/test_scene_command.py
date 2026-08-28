from __future__ import annotations

import math

import pytest

from fastsim.api import (
    SCENE_ATTACHMENT_COMMAND_CAPABILITY,
    SCENE_COMMAND_SERVICE_ID,
    SCENE_COMMAND_SERVICE_KEY,
    SceneCommand,
    SceneCommandError,
    SceneCommandErrorCode,
    SceneCommandKind,
    SceneCommandPose,
    SceneCommandResult,
    SceneCommandService,
    SceneCommandStatus,
)


def _command(**updates: object) -> SceneCommand:
    values: dict[str, object] = {
        "command_id": "command-1",
        "entity_id": "objects.cube",
        "kind": SceneCommandKind.SET_POSE,
        "expected_generation": 1,
        "target_pose": SceneCommandPose((0.1, 0.2, 0.3), (0.0, 0.0, 0.0, 1.0)),
    }
    values.update(updates)
    return SceneCommand(**values)  # type: ignore[arg-type]


def test_scene_command_public_exports_and_service_identity() -> None:
    assert SCENE_COMMAND_SERVICE_KEY == "scene.command"
    assert SCENE_COMMAND_SERVICE_ID == "fastsim.scene.command@1"
    assert SCENE_ATTACHMENT_COMMAND_CAPABILITY == "scene.command.attachment@1"
    result = SceneCommandResult(
        "command-1",
        "objects.cube",
        SceneCommandKind.SET_POSE,
        SceneCommandStatus.APPLIED,
        "run-1",
        1,
        2,
        3,
        0.05,
    )
    service = SceneCommandService(lambda command, deadline: result)
    assert service.service_id == SCENE_COMMAND_SERVICE_ID
    assert service.execute(_command()) is result


@pytest.mark.parametrize(
    ("updates", "message"),
    (
        ({"command_id": ""}, "command_id"),
        ({"entity_id": "cube"}, "entity_id"),
        ({"expected_generation": 0}, "generation"),
        ({"expected_generation": 2**63}, "generation"),
        ({"target_pose": object()}, "SceneCommandPose"),
    ),
)
def test_scene_command_identity_generation_and_frame_are_bounded(updates: dict[str, object], message: str) -> None:
    with pytest.raises((TypeError, ValueError), match=message):
        _command(**updates)


def test_scene_command_kind_fields_are_exact() -> None:
    with pytest.raises(ValueError, match="requires target_pose"):
        _command(target_pose=None)
    with pytest.raises(ValueError, match="drag commands require drag_id"):
        _command(kind=SceneCommandKind.DRAG_END, target_pose=None)
    with pytest.raises(ValueError, match="drag_begin requires"):
        _command(kind=SceneCommandKind.DRAG_BEGIN, target_pose=None, drag_id="drag-1")
    with pytest.raises(ValueError, match="cannot contain target_pose"):
        _command(kind=SceneCommandKind.DRAG_END, drag_id="drag-1")
    with pytest.raises(ValueError, match="parent_entity_id"):
        _command(kind=SceneCommandKind.ATTACH, target_pose=None, attachment_id="held")
    with pytest.raises(ValueError, match="accepts only"):
        _command(
            kind=SceneCommandKind.DETACH,
            target_pose=None,
            attachment_id="held",
            parent_entity_id="robots.franka",
        )


def test_attachment_convenience_api_is_pose_preserving_by_default() -> None:
    captured: list[SceneCommand] = []

    def execute(command: SceneCommand, deadline: float | None) -> SceneCommandResult:
        del deadline
        captured.append(command)
        return SceneCommandResult(
            command.command_id,
            command.entity_id,
            command.kind,
            SceneCommandStatus.APPLIED,
            "run-1",
            1,
            1,
            0,
            0.0,
            attachment_id=command.attachment_id,
        )

    service = SceneCommandService(execute)
    attached = service.attach(
        "objects.cup",
        parent_entity_id="robots.franka",
        parent_link_name="panda_hand",
        command_id="hold-cup",
    )
    attach = captured[-1]
    assert attach.kind is SceneCommandKind.ATTACH
    assert attach.parent_T_child is None
    assert attached.attachment_id == attach.attachment_id
    assert attach.attachment_id is not None

    service.attach(
        "articulations.refrigerator",
        child_link_name="door",
        parent_entity_id="robots.franka",
        parent_link_name="panda_hand",
        command_id="hold-door",
    )
    articulated = captured[-1]
    assert articulated.entity_id == "articulations.refrigerator"
    assert articulated.child_link_name == "door"

    service.detach("objects.cup", attach.attachment_id, command_id="release-cup")
    detach = captured[-1]
    assert detach.kind is SceneCommandKind.DETACH
    assert detach.attachment_id == attach.attachment_id


@pytest.mark.parametrize(
    "xyz",
    (
        (math.nan, 0.0, 0.0),
        (math.inf, 0.0, 0.0),
        (0.0, 0.0),
    ),
)
def test_scene_command_service_rejects_non_finite_or_malformed_vectors(xyz: tuple[float, ...]) -> None:
    service = SceneCommandService(lambda command, deadline: None)  # type: ignore[arg-type]
    with pytest.raises((TypeError, ValueError)):
        service.set_pose("objects.cube", xyz_m=xyz)


def test_scene_command_service_rejects_non_unit_quaternion_and_deadline() -> None:
    service = SceneCommandService(lambda command, deadline: None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unit quaternion"):
        service.set_pose("objects.cube", xyz_m=(0.0, 0.0, 0.0), quat_xyzw=(0.0, 0.0, 0.0, 2.0))
    with pytest.raises(ValueError, match="positive"):
        service.execute(_command(), 0.0)


def test_scene_command_result_and_error_contracts_are_stable() -> None:
    rejected = SceneCommandResult(
        "command-1",
        "objects.cube",
        SceneCommandKind.SET_POSE,
        SceneCommandStatus.REJECTED,
        "run-1",
        1,
        0,
        0,
        0.0,
        error_code="target_not_found",
        message="missing",
    )
    assert rejected.error_code == "target_not_found"
    with pytest.raises(ValueError, match="require error_code"):
        SceneCommandResult(
            "command-1",
            "objects.cube",
            SceneCommandKind.SET_POSE,
            SceneCommandStatus.REJECTED,
            "run-1",
            1,
            0,
            0,
            0.0,
        )
    error = SceneCommandError(
        SceneCommandErrorCode.STALE_GENERATION,
        "reset crossed the request",
        command_id="command-1",
        entity_id="objects.cube",
        generation=1,
    )
    assert error.code is SceneCommandErrorCode.STALE_GENERATION
    assert error.service_id == SCENE_COMMAND_SERVICE_ID
