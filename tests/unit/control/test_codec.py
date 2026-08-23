from __future__ import annotations

import json

import pytest

from fastsim.control.codec import (
    chunk_digest,
    chunk_to_dict,
    decode_chunk,
    encode_chunk,
    validate_chunk_limits,
)
from fastsim.control.contracts import (
    ActuatorResource,
    ControlChunk,
    ControlFrame,
    ControlLimits,
    ControlObservationRef,
    ControlProvenance,
    ControlTrack,
    ResourceGroupId,
    WorldDependencyStamp,
)
from fastsim.control.errors import ControlValidationError
from fastsim.runtime import EntityId


def chunk() -> ControlChunk:
    return ControlChunk(
        run_id="run-wire",
        chunk_id="chunk-wire",
        session_id="session-wire",
        generation=2,
        dependency=WorldDependencyStamp(
            2,
            "scene-r8",
            "collision-r4",
            (("kitchen", "scope-r2"),),
        ),
        observation=ControlObservationRef(
            "run-wire",
            2,
            7,
            0.125,
            9,
            123456789,
            "fastsim-observation/1",
        ),
        tracks=(
            ControlTrack(
                track_id="arm",
                resource=ActuatorResource(EntityId("robots.franka"), ResourceGroupId("arm")),
                controller="joint.passthrough@1",
                command_space="joint.position@1",
                frames=(
                    ControlFrame(0.0, ("revolute", "prismatic"), (0.0, 0.1), ("rad", "m")),
                    ControlFrame(0.07, ("revolute", "prismatic"), (0.2, 0.15), ("rad", "m")),
                    ControlFrame(0.19, ("revolute", "prismatic"), (0.4, 0.2), ("rad", "m")),
                ),
                interpolation="linear",
                semantics={"projection": "physical-joint-binding"},
            ),
        ),
        provenance=ControlProvenance(
            "planner",
            "v3",
            "trace-wire",
            {"request": {"seed": 7, "tags": ["nonuniform", "mixed-joint"]}},
        ),
        produced_at_monotonic_ns=987654321,
    )


def test_canonical_codec_round_trip_is_byte_and_digest_stable() -> None:
    original = chunk()
    payload = encode_chunk(original)
    restored = decode_chunk(payload)
    assert restored == original
    assert chunk_to_dict(original)["tracks"][0]["frames"][0]["dtype"] == "float64"
    assert encode_chunk(restored) == payload
    assert chunk_digest(restored) == chunk_digest(original)
    assert (
        payload
        == json.dumps(
            chunk_to_dict(original),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    )


def test_codec_rejects_unknown_missing_and_nonfinite_source_fields() -> None:
    data = chunk_to_dict(chunk())
    data["unknown"] = True
    with pytest.raises(ControlValidationError, match="unknown"):
        decode_chunk(json.dumps(data))

    data = chunk_to_dict(chunk())
    del data["timing"]["late"]
    with pytest.raises(ControlValidationError, match="missing"):
        decode_chunk(json.dumps(data))

    payload = encode_chunk(chunk()).replace(b"0.2", b"NaN", 1)
    with pytest.raises(ControlValidationError, match="non-finite"):
        decode_chunk(payload)


def test_codec_rejects_invalid_enum_instead_of_falling_through_to_linear() -> None:
    data = chunk_to_dict(chunk())
    data["tracks"][0]["interpolation"] = "bogus"
    with pytest.raises(ControlValidationError, match="interpolation must be one of"):
        decode_chunk(json.dumps(data))

    data = chunk_to_dict(chunk())
    data["tracks"][0]["frames"][0]["dtype"] = "float32"
    with pytest.raises(ControlValidationError, match="dtype"):
        decode_chunk(json.dumps(data))


def test_limits_use_canonical_bytes_frames_tracks_and_duration() -> None:
    original = chunk()
    size = len(encode_chunk(original))
    with pytest.raises(ControlValidationError, match="canonical size"):
        validate_chunk_limits(original, ControlLimits(max_serialized_bytes=size - 1))
    with pytest.raises(ControlValidationError, match="canonical size"):
        encode_chunk(original, limits=ControlLimits(max_serialized_bytes=size - 1))
    with pytest.raises(ControlValidationError, match="payload size"):
        decode_chunk(encode_chunk(original), limits=ControlLimits(max_serialized_bytes=size - 1))
    with pytest.raises(ControlValidationError, match="max_frames_per_track"):
        encode_chunk(original, limits=ControlLimits(max_frames_per_track=2))
    with pytest.raises(ControlValidationError, match="max_duration_s"):
        encode_chunk(original, limits=ControlLimits(max_duration_s=0.1))
    with pytest.raises(ControlValidationError, match="max_axes_per_frame"):
        encode_chunk(original, limits=ControlLimits(max_axes_per_frame=1))
    with pytest.raises(ControlValidationError, match="max_metadata_depth"):
        encode_chunk(original, limits=ControlLimits(max_metadata_depth=1))
    with pytest.raises(ControlValidationError, match="max_metadata_entries"):
        encode_chunk(original, limits=ControlLimits(max_metadata_entries=7))


def test_structural_admission_and_encode_share_the_same_limit_validator() -> None:
    original = chunk()
    limits = ControlLimits(max_frames_per_track=2)
    with pytest.raises(ControlValidationError, match="max_frames_per_track") as direct:
        validate_chunk_limits(original, limits)
    with pytest.raises(ControlValidationError, match="max_frames_per_track") as encoded:
        encode_chunk(original, limits=limits)
    assert str(direct.value) == str(encoded.value)


def test_decode_checks_mutable_buffer_size_before_copying() -> None:
    payload = bytearray(b"x" * 1025)
    with pytest.raises(ControlValidationError, match="payload size"):
        decode_chunk(payload, limits=ControlLimits(max_serialized_bytes=1024))


def test_observation_identity_is_rebuildable_and_excludes_local_capture_clock() -> None:
    first = chunk().observation
    second = ControlObservationRef(
        first.run_id,
        first.generation,
        first.sim_tick,
        first.sim_time_s,
        first.sequence,
        first.captured_monotonic_ns + 999,
        first.schema_version,
    )
    assert first.observation_id == second.observation_id
