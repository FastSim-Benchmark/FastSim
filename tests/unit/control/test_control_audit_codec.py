from __future__ import annotations

import json

import pytest

from fastsim.control.codec import (
    APPLIED_CONTROL_FRAME_SCHEMA_VERSION,
    CHUNK_RESULT_SCHEMA_VERSION,
    applied_frame_to_dict,
    chunk_result_to_dict,
    decode_applied_frame,
    decode_chunk_result,
    encode_applied_frame,
    encode_chunk_result,
)
from fastsim.control.contracts import (
    ActuatorResource,
    AppliedControlFrame,
    AppliedTrackCommand,
    ChunkResult,
    ChunkStatus,
    ControlObservationRef,
    ResourceGroupId,
    TrackResult,
)
from fastsim.control.errors import ControlValidationError
from fastsim.runtime import EntityId


def _frame() -> AppliedControlFrame:
    return AppliedControlFrame(
        chunk_id="chunk-audit",
        session_id="session-audit",
        generation=3,
        apply_tick=17,
        apply_sim_time_s=0.25,
        elapsed_s=0.1,
        commands=(
            AppliedTrackCommand(
                track_id="arm",
                resource=ActuatorResource(EntityId("robots.droid"), ResourceGroupId("arm")),
                controller="joint.passthrough@1",
                command_space="joint.position@1",
                axes=("joint_1", "joint_2"),
                values=(0.125, -0.25),
                units=("rad", "rad"),
                frame=None,
            ),
        ),
    )


def _result() -> ChunkResult:
    return ChunkResult(
        chunk_id="chunk-audit",
        session_id="session-audit",
        status=ChunkStatus.SUCCEEDED,
        accepted_sequence=4,
        accepted_tick=11,
        started_tick=12,
        finished_tick=18,
        planned_frames=2,
        applied_batches=2,
        applied_frames=2,
        track_results=(TrackResult("arm", 2, 2, 2, 1),),
        final_observation=ControlObservationRef(
            "run-audit",
            3,
            18,
            0.3,
            19,
            987654321,
            "fastsim-observation/1",
        ),
        reason_code="control.completed",
        diagnostics={"settle_ticks": 2, "portable": True},
    )


@pytest.mark.parametrize(
    ("value", "to_dict", "encode", "decode", "schema"),
    [
        (
            _frame(),
            applied_frame_to_dict,
            encode_applied_frame,
            decode_applied_frame,
            APPLIED_CONTROL_FRAME_SCHEMA_VERSION,
        ),
        (_result(), chunk_result_to_dict, encode_chunk_result, decode_chunk_result, CHUNK_RESULT_SCHEMA_VERSION),
    ],
)
def test_control_audit_codecs_round_trip_canonically(value, to_dict, encode, decode, schema: str) -> None:
    payload = encode(value)
    restored = decode(payload)
    assert restored == value
    assert encode(restored) == payload
    assert to_dict(restored)["schema_version"] == schema
    assert payload == json.dumps(
        to_dict(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


@pytest.mark.parametrize(
    ("value", "to_dict", "decode"),
    [
        (_frame(), applied_frame_to_dict, decode_applied_frame),
        (_result(), chunk_result_to_dict, decode_chunk_result),
    ],
)
def test_control_audit_codecs_reject_unknown_missing_schema_and_nonfinite(value, to_dict, decode) -> None:
    raw = to_dict(value)
    raw["unknown"] = True
    with pytest.raises(ControlValidationError, match="unknown"):
        decode(json.dumps(raw))

    raw = to_dict(value)
    del raw["schema_version"]
    with pytest.raises(ControlValidationError, match="missing"):
        decode(json.dumps(raw))

    raw = to_dict(value)
    raw["schema_version"] = "unsupported/9"
    with pytest.raises(ControlValidationError, match="unsupported"):
        decode(json.dumps(raw))

    raw = to_dict(value)
    if "apply_sim_time_s" in raw:
        raw["apply_sim_time_s"] = float("nan")
    else:
        raw["final_observation"]["sim_time_s"] = float("nan")
    with pytest.raises(ControlValidationError, match="non-finite"):
        decode(json.dumps(raw))


@pytest.mark.parametrize(
    ("value", "encode", "decode"),
    [(_frame(), encode_applied_frame, decode_applied_frame), (_result(), encode_chunk_result, decode_chunk_result)],
)
def test_control_audit_codecs_enforce_bounds_before_copy(value, encode, decode) -> None:
    payload = encode(value)
    with pytest.raises(ControlValidationError, match="canonical size"):
        encode(value, max_serialized_bytes=len(payload) - 1)
    with pytest.raises(ControlValidationError, match="payload size"):
        decode(bytearray(payload), max_serialized_bytes=len(payload) - 1)
    with pytest.raises(ControlValidationError, match="payload size"):
        decode(memoryview(payload), max_serialized_bytes=len(payload) - 1)
    with pytest.raises(ValueError, match="cannot exceed"):
        decode(payload, max_serialized_bytes=8 * 1024 * 1024 + 1)
