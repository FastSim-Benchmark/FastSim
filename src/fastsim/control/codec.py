"""Canonical JSON wire codec for immutable ControlChunk values."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from .contracts import (
    ActuatorResource,
    AppliedControlFrame,
    AppliedTrackCommand,
    ChunkExecutionPolicy,
    ChunkResult,
    ChunkStatus,
    ChunkTiming,
    CommandSpaceId,
    ControlChunk,
    ControlFrame,
    ControllerId,
    ControlLimits,
    ControlObservationRef,
    ControlProvenance,
    ControlTrack,
    IdlePolicy,
    ResourceGroupId,
    TrackResult,
    WorldDependencyStamp,
)
from .errors import ControlValidationError

APPLIED_CONTROL_FRAME_SCHEMA_VERSION = "fastsim-applied-control-frame/1"
CHUNK_RESULT_SCHEMA_VERSION = "fastsim-control-result/1"
CONTROL_AUDIT_CODEC_MAX_BYTES = 8 * 1024 * 1024


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in sorted(value.items())}
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    return value


def chunk_to_dict(chunk: ControlChunk) -> dict[str, Any]:
    if not isinstance(chunk, ControlChunk):
        raise TypeError("chunk_to_dict requires ControlChunk")
    return {
        "chunk_id": chunk.chunk_id,
        "dependency": {
            "collision_revision": chunk.dependency.collision_revision,
            "generation": chunk.dependency.generation,
            "scene_revision": chunk.dependency.scene_revision,
            "scoped_revisions": [list(item) for item in chunk.dependency.scoped_revisions],
        },
        "execution": {
            "completion": chunk.execution.completion.value,
            "duration_s": chunk.execution.duration_s,
            "idle": {
                "continue_valid_for_sim_s": chunk.execution.idle.continue_valid_for_sim_s,
                "kind": chunk.execution.idle.kind.value,
            },
            "preemption": chunk.execution.preemption.value,
            "terminal": chunk.execution.terminal.value,
            "world_change": chunk.execution.world_change.value,
        },
        "generation": chunk.generation,
        "observation": {
            "captured_monotonic_ns": chunk.observation.captured_monotonic_ns,
            "generation": chunk.observation.generation,
            "run_id": chunk.observation.run_id,
            "schema_version": chunk.observation.schema_version,
            "sequence": chunk.observation.sequence,
            "sim_tick": chunk.observation.sim_tick,
            "sim_time_s": chunk.observation.sim_time_s,
        },
        "produced_at_monotonic_ns": chunk.produced_at_monotonic_ns,
        "provenance": {
            "details": _plain(chunk.provenance.details),
            "producer": chunk.provenance.producer,
            "producer_version": chunk.provenance.producer_version,
            "trace_id": chunk.provenance.trace_id,
        },
        "run_id": chunk.run_id,
        "schema_version": chunk.schema_version,
        "session_id": chunk.session_id,
        "timing": {
            "late": chunk.timing.late.value,
            "start_mode": chunk.timing.start_mode.value,
            "start_sim_time_s": chunk.timing.start_sim_time_s,
            "valid_from_sim_time_s": chunk.timing.valid_from_sim_time_s,
            "valid_until_sim_time_s": chunk.timing.valid_until_sim_time_s,
        },
        "tracks": [
            {
                "command_space": track.command_space.value,
                "controller": track.controller.value,
                "frames": [
                    {
                        "axes": list(frame.axes),
                        "dtype": frame.dtype,
                        "frame": frame.frame,
                        "time_from_start_s": frame.time_from_start_s,
                        "units": list(frame.units),
                        "values": list(frame.values),
                    }
                    for frame in track.frames
                ],
                "interpolation": track.interpolation.value,
                "resource": {
                    "entity_id": track.resource.entity_id.value,
                    "group": track.resource.group.value,
                },
                "semantics": _plain(track.semantics),
                "track_id": track.track_id,
            }
            for track in chunk.tracks
        ],
    }


def encode_chunk(chunk: ControlChunk, *, limits: ControlLimits | None = None) -> bytes:
    limits = limits or ControlLimits()
    if not isinstance(limits, ControlLimits):
        raise TypeError("limits must be ControlLimits")
    validate_chunk_limits(chunk, limits)
    payload = json.dumps(
        chunk_to_dict(chunk),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(payload) > limits.max_serialized_bytes:
        raise ControlValidationError(
            f"control chunk canonical size {len(payload)} exceeds {limits.max_serialized_bytes} bytes"
        )
    return payload


def decode_chunk(payload: bytes | bytearray | memoryview | str, *, limits: ControlLimits | None = None) -> ControlChunk:
    limits = limits or ControlLimits()
    if not isinstance(limits, ControlLimits):
        raise TypeError("limits must be ControlLimits")
    if isinstance(payload, str):
        if len(payload) > limits.max_serialized_bytes:
            raise ControlValidationError("control chunk text exceeds byte limit before UTF-8 encoding")
        raw_bytes = payload.encode("utf-8")
    elif isinstance(payload, bytes):
        if len(payload) > limits.max_serialized_bytes:
            raise ControlValidationError(
                f"control chunk payload size {len(payload)} exceeds {limits.max_serialized_bytes} bytes"
            )
        raw_bytes = payload
    elif isinstance(payload, (bytearray, memoryview)):
        source_size = len(payload) if isinstance(payload, bytearray) else payload.nbytes
        if source_size > limits.max_serialized_bytes:
            raise ControlValidationError(
                f"control chunk payload size {source_size} exceeds {limits.max_serialized_bytes} bytes"
            )
        raw_bytes = bytes(payload)
    else:
        raise TypeError("control chunk payload must be UTF-8 bytes or str")
    if len(raw_bytes) > limits.max_serialized_bytes:
        raise ControlValidationError(
            f"control chunk payload size {len(raw_bytes)} exceeds {limits.max_serialized_bytes} bytes"
        )
    try:
        raw = json.loads(
            raw_bytes,
            parse_constant=lambda value: _raise_non_finite(value),
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ControlValidationError(f"invalid control chunk JSON: {error}") from error
    if not isinstance(raw, dict):
        raise ControlValidationError("control chunk JSON root must be an object")
    try:
        chunk = _chunk_from_mapping(raw)
    except ControlValidationError:
        raise
    except (KeyError, TypeError, ValueError) as error:
        raise ControlValidationError(f"invalid control chunk structure: {error}") from error
    validate_chunk_limits(chunk, limits)
    return chunk


def chunk_digest(chunk: ControlChunk, *, limits: ControlLimits | None = None) -> str:
    return hashlib.sha256(encode_chunk(chunk, limits=limits)).hexdigest()


def applied_frame_to_dict(frame: AppliedControlFrame) -> dict[str, Any]:
    """Project one actual backend-bound frame into its canonical wire mapping."""

    if not isinstance(frame, AppliedControlFrame):
        raise TypeError("applied_frame_to_dict requires AppliedControlFrame")
    return {
        "apply_sim_time_s": frame.apply_sim_time_s,
        "apply_tick": frame.apply_tick,
        "chunk_id": frame.chunk_id,
        "commands": [
            {
                "axes": list(command.axes),
                "command_space": command.command_space.value,
                "controller": command.controller.value,
                "dtype": command.dtype,
                "frame": command.frame,
                "resource": {
                    "entity_id": command.resource.entity_id.value,
                    "group": command.resource.group.value,
                },
                "track_id": command.track_id,
                "units": list(command.units),
                "values": list(command.values),
            }
            for command in frame.commands
        ],
        "elapsed_s": frame.elapsed_s,
        "generation": frame.generation,
        "schema_version": APPLIED_CONTROL_FRAME_SCHEMA_VERSION,
        "session_id": frame.session_id,
    }


def encode_applied_frame(
    frame: AppliedControlFrame,
    *,
    max_serialized_bytes: int = CONTROL_AUDIT_CODEC_MAX_BYTES,
) -> bytes:
    """Encode ``fastsim-applied-control-frame/1`` as canonical UTF-8 JSON."""

    return _encode_bounded_mapping(
        applied_frame_to_dict(frame),
        label="applied control frame",
        max_serialized_bytes=max_serialized_bytes,
    )


def decode_applied_frame(
    payload: bytes | bytearray | memoryview | str,
    *,
    max_serialized_bytes: int = CONTROL_AUDIT_CODEC_MAX_BYTES,
) -> AppliedControlFrame:
    """Decode and validate ``fastsim-applied-control-frame/1``."""

    raw = _decode_bounded_mapping(
        payload,
        label="applied control frame",
        max_serialized_bytes=max_serialized_bytes,
    )
    _exact_keys(
        raw,
        {
            "apply_sim_time_s",
            "apply_tick",
            "chunk_id",
            "commands",
            "elapsed_s",
            "generation",
            "schema_version",
            "session_id",
        },
        "applied control frame",
    )
    if raw["schema_version"] != APPLIED_CONTROL_FRAME_SCHEMA_VERSION:
        raise ControlValidationError("unsupported applied control frame schema")
    raw_commands = raw["commands"]
    if not isinstance(raw_commands, list):
        raise ControlValidationError("applied control frame commands must be an array")
    commands: list[AppliedTrackCommand] = []
    for index, raw_command in enumerate(raw_commands):
        command = _mapping(raw_command, f"commands.{index}")
        _exact_keys(
            command,
            {
                "axes",
                "command_space",
                "controller",
                "dtype",
                "frame",
                "resource",
                "track_id",
                "units",
                "values",
            },
            f"commands.{index}",
        )
        resource = _mapping(command["resource"], f"commands.{index}.resource")
        _exact_keys(resource, {"entity_id", "group"}, f"commands.{index}.resource")
        commands.append(
            AppliedTrackCommand(
                track_id=command["track_id"],
                resource=ActuatorResource(resource["entity_id"], ResourceGroupId(resource["group"])),
                controller=ControllerId(command["controller"]),
                command_space=CommandSpaceId(command["command_space"]),
                axes=_string_tuple(command["axes"], "applied command axes"),
                values=_number_tuple(command["values"], "applied command values"),
                units=_string_tuple(command["units"], "applied command units"),
                frame=command["frame"],
                dtype=command["dtype"],
            )
        )
    try:
        return AppliedControlFrame(
            chunk_id=raw["chunk_id"],
            session_id=raw["session_id"],
            generation=raw["generation"],
            apply_tick=raw["apply_tick"],
            apply_sim_time_s=raw["apply_sim_time_s"],
            elapsed_s=raw["elapsed_s"],
            commands=tuple(commands),
        )
    except ControlValidationError:
        raise
    except (KeyError, TypeError, ValueError) as error:
        raise ControlValidationError(f"invalid applied control frame structure: {error}") from error


def chunk_result_to_dict(result: ChunkResult) -> dict[str, Any]:
    """Project one terminal ChunkResult into its canonical wire mapping."""

    if not isinstance(result, ChunkResult):
        raise TypeError("chunk_result_to_dict requires ChunkResult")
    observation = None
    if result.final_observation is not None:
        observation = _observation_ref_to_dict(result.final_observation)
    return {
        "accepted_sequence": result.accepted_sequence,
        "accepted_tick": result.accepted_tick,
        "applied_batches": result.applied_batches,
        "applied_frames": result.applied_frames,
        "chunk_id": result.chunk_id,
        "diagnostics": _plain(result.diagnostics),
        "final_observation": observation,
        "finished_tick": result.finished_tick,
        "planned_frames": result.planned_frames,
        "reason_code": result.reason_code,
        "schema_version": CHUNK_RESULT_SCHEMA_VERSION,
        "session_id": result.session_id,
        "started_tick": result.started_tick,
        "status": result.status.value,
        "track_results": [
            {
                "applied_batches": track.applied_batches,
                "applied_frames": track.applied_frames,
                "final_frame_index": track.final_frame_index,
                "planned_frames": track.planned_frames,
                "track_id": track.track_id,
            }
            for track in result.track_results
        ],
    }


def encode_chunk_result(
    result: ChunkResult,
    *,
    max_serialized_bytes: int = CONTROL_AUDIT_CODEC_MAX_BYTES,
) -> bytes:
    """Encode ``fastsim-control-result/1`` as canonical UTF-8 JSON."""

    return _encode_bounded_mapping(
        chunk_result_to_dict(result),
        label="control result",
        max_serialized_bytes=max_serialized_bytes,
    )


def decode_chunk_result(
    payload: bytes | bytearray | memoryview | str,
    *,
    max_serialized_bytes: int = CONTROL_AUDIT_CODEC_MAX_BYTES,
) -> ChunkResult:
    """Decode and validate ``fastsim-control-result/1``."""

    raw = _decode_bounded_mapping(
        payload,
        label="control result",
        max_serialized_bytes=max_serialized_bytes,
    )
    _exact_keys(
        raw,
        {
            "accepted_sequence",
            "accepted_tick",
            "applied_batches",
            "applied_frames",
            "chunk_id",
            "diagnostics",
            "final_observation",
            "finished_tick",
            "planned_frames",
            "reason_code",
            "schema_version",
            "session_id",
            "started_tick",
            "status",
            "track_results",
        },
        "control result",
    )
    if raw["schema_version"] != CHUNK_RESULT_SCHEMA_VERSION:
        raise ControlValidationError("unsupported control result schema")
    raw_tracks = raw["track_results"]
    if not isinstance(raw_tracks, list):
        raise ControlValidationError("control result track_results must be an array")
    track_results: list[TrackResult] = []
    for index, raw_track in enumerate(raw_tracks):
        track = _mapping(raw_track, f"track_results.{index}")
        _exact_keys(
            track,
            {"applied_batches", "applied_frames", "final_frame_index", "planned_frames", "track_id"},
            f"track_results.{index}",
        )
        track_results.append(
            TrackResult(
                track_id=track["track_id"],
                planned_frames=track["planned_frames"],
                applied_frames=track["applied_frames"],
                applied_batches=track["applied_batches"],
                final_frame_index=track["final_frame_index"],
            )
        )
    final_observation_raw = raw["final_observation"]
    final_observation = (
        None
        if final_observation_raw is None
        else _observation_ref_from_mapping(_mapping(final_observation_raw, "final_observation"))
    )
    diagnostics = _mapping(raw["diagnostics"], "diagnostics")
    try:
        return ChunkResult(
            chunk_id=raw["chunk_id"],
            session_id=raw["session_id"],
            status=ChunkStatus(raw["status"]),
            accepted_sequence=raw["accepted_sequence"],
            accepted_tick=raw["accepted_tick"],
            started_tick=raw["started_tick"],
            finished_tick=raw["finished_tick"],
            planned_frames=raw["planned_frames"],
            applied_batches=raw["applied_batches"],
            applied_frames=raw["applied_frames"],
            track_results=tuple(track_results),
            final_observation=final_observation,
            reason_code=raw["reason_code"],
            diagnostics=diagnostics,
        )
    except ControlValidationError:
        raise
    except (KeyError, TypeError, ValueError) as error:
        raise ControlValidationError(f"invalid control result structure: {error}") from error


def control_signal_payload_to_dict(chunk: ControlChunk) -> dict[str, Any]:
    """Project backend-independent command semantics for parity evidence.

    Run, session, chunk, observation, dependency, provenance and wall-clock
    identities are intentionally excluded.  Those values are authority facts
    and legitimately differ across simulator runs.  This projection is the
    exact cross-backend input identity used by the DROID parity gate.
    """

    if not isinstance(chunk, ControlChunk):
        raise TypeError("control_signal_payload_to_dict requires ControlChunk")
    return {
        "schema_version": "fastsim-control-signal-semantic/1",
        "tracks": [
            {
                "command_space": track.command_space.value,
                "controller": track.controller.value,
                "frames": [
                    {
                        "axes": list(frame.axes),
                        "time_from_start_s": frame.time_from_start_s,
                        "units": list(frame.units),
                        "values": list(frame.values),
                    }
                    for frame in track.frames
                ],
                "interpolation": track.interpolation.value,
                "resource_group": track.resource.group.value,
            }
            for track in chunk.tracks
        ],
        "execution_policy": {
            "completion": chunk.execution.completion.value,
            "duration_s": chunk.execution.duration_s,
            "idle": {
                "continue_valid_for_sim_s": chunk.execution.idle.continue_valid_for_sim_s,
                "kind": chunk.execution.idle.kind.value,
            },
            "preemption": chunk.execution.preemption.value,
            "terminal": chunk.execution.terminal.value,
            "world_change": chunk.execution.world_change.value,
        },
    }


def encode_control_signal_payload(chunk: ControlChunk) -> bytes:
    """Encode the canonical ``fastsim-control-signal-semantic/1`` payload."""

    return json.dumps(
        control_signal_payload_to_dict(chunk),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def control_signal_payload_digest(chunk: ControlChunk) -> str:
    """Return the cross-backend semantic control-input SHA-256."""

    return hashlib.sha256(encode_control_signal_payload(chunk)).hexdigest()


def _chunk_from_mapping(raw: Mapping[str, Any]) -> ControlChunk:
    _exact_keys(
        raw,
        {
            "chunk_id",
            "dependency",
            "execution",
            "generation",
            "observation",
            "produced_at_monotonic_ns",
            "provenance",
            "run_id",
            "schema_version",
            "session_id",
            "timing",
            "tracks",
        },
        "chunk",
    )
    dependency = _mapping(raw["dependency"], "dependency")
    _exact_keys(
        dependency,
        {"collision_revision", "generation", "scene_revision", "scoped_revisions"},
        "dependency",
    )
    observation = _mapping(raw["observation"], "observation")
    _exact_keys(
        observation,
        {
            "captured_monotonic_ns",
            "generation",
            "run_id",
            "schema_version",
            "sequence",
            "sim_tick",
            "sim_time_s",
        },
        "observation",
    )
    timing = _mapping(raw["timing"], "timing")
    _exact_keys(
        timing,
        {"late", "start_mode", "start_sim_time_s", "valid_from_sim_time_s", "valid_until_sim_time_s"},
        "timing",
    )
    execution = _mapping(raw["execution"], "execution")
    _exact_keys(
        execution,
        {"completion", "duration_s", "idle", "preemption", "terminal", "world_change"},
        "execution",
    )
    idle = _mapping(execution["idle"], "execution.idle")
    _exact_keys(idle, {"continue_valid_for_sim_s", "kind"}, "execution.idle")
    provenance = _mapping(raw["provenance"], "provenance")
    _exact_keys(provenance, {"details", "producer", "producer_version", "trace_id"}, "provenance")
    raw_tracks = raw["tracks"]
    if not isinstance(raw_tracks, list):
        raise ControlValidationError("tracks must be an array")
    tracks: list[ControlTrack] = []
    for track_index, raw_track in enumerate(raw_tracks):
        track = _mapping(raw_track, f"tracks.{track_index}")
        _exact_keys(
            track,
            {
                "command_space",
                "controller",
                "frames",
                "interpolation",
                "resource",
                "semantics",
                "track_id",
            },
            f"tracks.{track_index}",
        )
        resource = _mapping(track["resource"], f"tracks.{track_index}.resource")
        _exact_keys(resource, {"entity_id", "group"}, f"tracks.{track_index}.resource")
        raw_frames = track["frames"]
        if not isinstance(raw_frames, list):
            raise ControlValidationError(f"tracks.{track_index}.frames must be an array")
        frames: list[ControlFrame] = []
        for frame_index, raw_frame in enumerate(raw_frames):
            frame = _mapping(raw_frame, f"tracks.{track_index}.frames.{frame_index}")
            _exact_keys(
                frame,
                {"axes", "dtype", "frame", "time_from_start_s", "units", "values"},
                f"tracks.{track_index}.frames.{frame_index}",
            )
            frames.append(
                ControlFrame(
                    time_from_start_s=frame["time_from_start_s"],
                    axes=_string_tuple(frame["axes"], "frame axes"),
                    values=_number_tuple(frame["values"], "frame values"),
                    units=_string_tuple(frame["units"], "frame units"),
                    frame=frame["frame"],
                    dtype=frame["dtype"],
                )
            )
        semantics = _mapping(track["semantics"], f"tracks.{track_index}.semantics")
        tracks.append(
            ControlTrack(
                track_id=track["track_id"],
                resource=ActuatorResource(resource["entity_id"], ResourceGroupId(resource["group"])),
                controller=ControllerId(track["controller"]),
                command_space=CommandSpaceId(track["command_space"]),
                frames=tuple(frames),
                interpolation=track["interpolation"],
                semantics=semantics,
            )
        )
    scoped_raw = dependency["scoped_revisions"]
    if not isinstance(scoped_raw, list):
        raise ControlValidationError("dependency.scoped_revisions must be an array")
    scoped = tuple(_revision_pair(item) for item in scoped_raw)
    return ControlChunk(
        run_id=raw["run_id"],
        chunk_id=raw["chunk_id"],
        session_id=raw["session_id"],
        generation=raw["generation"],
        dependency=WorldDependencyStamp(
            generation=dependency["generation"],
            scene_revision=dependency["scene_revision"],
            collision_revision=dependency["collision_revision"],
            scoped_revisions=scoped,
        ),
        observation=ControlObservationRef(
            run_id=observation["run_id"],
            generation=observation["generation"],
            sim_tick=observation["sim_tick"],
            sim_time_s=observation["sim_time_s"],
            sequence=observation["sequence"],
            captured_monotonic_ns=observation["captured_monotonic_ns"],
            schema_version=observation["schema_version"],
        ),
        tracks=tuple(tracks),
        timing=ChunkTiming(
            start_mode=timing["start_mode"],
            start_sim_time_s=timing["start_sim_time_s"],
            valid_from_sim_time_s=timing["valid_from_sim_time_s"],
            valid_until_sim_time_s=timing["valid_until_sim_time_s"],
            late=timing["late"],
        ),
        execution=ChunkExecutionPolicy(
            completion=execution["completion"],
            world_change=execution["world_change"],
            preemption=execution["preemption"],
            terminal=execution["terminal"],
            idle=IdlePolicy(
                kind=idle["kind"],
                continue_valid_for_sim_s=idle["continue_valid_for_sim_s"],
            ),
            duration_s=execution["duration_s"],
        ),
        provenance=ControlProvenance(
            producer=provenance["producer"],
            producer_version=provenance["producer_version"],
            trace_id=provenance["trace_id"],
            details=_mapping(provenance["details"], "provenance.details"),
        ),
        produced_at_monotonic_ns=raw["produced_at_monotonic_ns"],
        schema_version=raw["schema_version"],
    )


def validate_chunk_limits(chunk: ControlChunk, limits: ControlLimits) -> None:
    """Validate source-neutral structural admission caps without serialization."""

    if not isinstance(chunk, ControlChunk):
        raise TypeError("validate_chunk_limits requires ControlChunk")
    if not isinstance(limits, ControlLimits):
        raise TypeError("limits must be ControlLimits")
    if len(chunk.tracks) > limits.max_tracks_per_chunk:
        raise ControlValidationError("control chunk exceeds max_tracks_per_chunk")
    if chunk.planned_frame_count > limits.max_total_frames:
        raise ControlValidationError("control chunk exceeds max_total_frames")
    if any(len(track.frames) > limits.max_frames_per_track for track in chunk.tracks):
        raise ControlValidationError("control chunk exceeds max_frames_per_track")
    if chunk.duration_s > limits.max_duration_s:
        raise ControlValidationError("control chunk exceeds max_duration_s")
    strings = [
        chunk.run_id,
        chunk.chunk_id,
        chunk.session_id,
        chunk.schema_version,
        chunk.dependency.scene_revision,
        chunk.dependency.collision_revision,
        chunk.observation.run_id,
        chunk.observation.schema_version,
        chunk.provenance.producer,
        chunk.provenance.producer_version,
        chunk.provenance.trace_id,
    ]
    strings.extend(value for pair in chunk.dependency.scoped_revisions for value in pair)
    metadata_roots: list[tuple[str, Any]] = []
    for track in chunk.tracks:
        strings.extend(
            (
                track.track_id,
                track.resource.entity_id.value,
                track.resource.group.value,
                track.controller.value,
                track.command_space.value,
            )
        )
        for frame in track.frames:
            if len(frame.axes) > limits.max_axes_per_frame:
                raise ControlValidationError("control frame exceeds max_axes_per_frame")
            strings.extend(frame.axes)
            strings.extend(frame.units)
            if frame.frame is not None:
                strings.append(frame.frame)
        metadata_roots.append((f"track {track.track_id!r} semantics", track.semantics))
    if any(len(value.encode("utf-8")) > limits.max_string_bytes for value in strings):
        raise ControlValidationError("control chunk string exceeds max_string_bytes")
    metadata_roots.append(("provenance metadata", chunk.provenance.details))
    _validate_metadata_limits(metadata_roots, limits)
    canonical_size = sum(
        len(piece.encode("utf-8"))
        for piece in json.JSONEncoder(
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).iterencode(chunk_to_dict(chunk))
    )
    if canonical_size > limits.max_serialized_bytes:
        raise ControlValidationError(
            f"control chunk canonical size {canonical_size} exceeds {limits.max_serialized_bytes} bytes"
        )


def _validate_metadata_limits(roots: list[tuple[str, Any]], limits: ControlLimits) -> None:
    entries = 0
    aggregate_bytes = 0
    stack: list[tuple[str, Any, int]] = [(label, value, 0) for label, value in reversed(roots)]
    while stack:
        label, item, depth = stack.pop()
        if depth > limits.max_metadata_depth:
            raise ControlValidationError(f"{label} exceeds max_metadata_depth")
        entries += 1
        if entries > limits.max_metadata_entries:
            raise ControlValidationError(f"{label} exceeds max_metadata_entries")
        if isinstance(item, Mapping):
            for key, child in item.items():
                key_bytes = len(key.encode("utf-8"))
                if key_bytes > limits.max_string_bytes:
                    raise ControlValidationError(f"{label} key exceeds max_string_bytes")
                aggregate_bytes += key_bytes
                stack.append((label, child, depth + 1))
        elif isinstance(item, tuple):
            stack.extend((label, child, depth + 1) for child in item)
        elif isinstance(item, str):
            item_bytes = len(item.encode("utf-8"))
            if item_bytes > limits.max_string_bytes:
                raise ControlValidationError(f"{label} string exceeds max_string_bytes")
            aggregate_bytes += item_bytes
        else:
            aggregate_bytes += len(str(item).encode("ascii"))
        if aggregate_bytes > limits.max_metadata_bytes:
            raise ControlValidationError(f"{label} exceeds max_metadata_bytes")


def _validated_codec_limit(value: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError("max_serialized_bytes must be a positive integer")
    if value > CONTROL_AUDIT_CODEC_MAX_BYTES:
        raise ValueError(f"max_serialized_bytes cannot exceed {CONTROL_AUDIT_CODEC_MAX_BYTES}")
    return value


def _encode_bounded_mapping(value: Mapping[str, Any], *, label: str, max_serialized_bytes: int) -> bytes:
    limit = _validated_codec_limit(max_serialized_bytes)
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(payload) > limit:
        raise ControlValidationError(f"{label} canonical size {len(payload)} exceeds {limit} bytes")
    return payload


def _decode_bounded_mapping(
    payload: bytes | bytearray | memoryview | str,
    *,
    label: str,
    max_serialized_bytes: int,
) -> Mapping[str, Any]:
    limit = _validated_codec_limit(max_serialized_bytes)
    if isinstance(payload, str):
        if len(payload) > limit:
            raise ControlValidationError(f"{label} text exceeds byte limit before UTF-8 encoding")
        raw_bytes = payload.encode("utf-8")
    elif isinstance(payload, bytes):
        raw_bytes = payload
    elif isinstance(payload, bytearray):
        if len(payload) > limit:
            raise ControlValidationError(f"{label} payload size {len(payload)} exceeds {limit} bytes")
        raw_bytes = bytes(payload)
    elif isinstance(payload, memoryview):
        if payload.nbytes > limit:
            raise ControlValidationError(f"{label} payload size {payload.nbytes} exceeds {limit} bytes")
        raw_bytes = bytes(payload)
    else:
        raise TypeError(f"{label} payload must be UTF-8 bytes or str")
    if len(raw_bytes) > limit:
        raise ControlValidationError(f"{label} payload size {len(raw_bytes)} exceeds {limit} bytes")
    try:
        raw = json.loads(raw_bytes, parse_constant=lambda value: _raise_non_finite(value))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ControlValidationError(f"invalid {label} JSON: {error}") from error
    if not isinstance(raw, dict):
        raise ControlValidationError(f"{label} JSON root must be an object")
    return raw


def _observation_ref_to_dict(observation: ControlObservationRef) -> dict[str, Any]:
    return {
        "captured_monotonic_ns": observation.captured_monotonic_ns,
        "generation": observation.generation,
        "run_id": observation.run_id,
        "schema_version": observation.schema_version,
        "sequence": observation.sequence,
        "sim_tick": observation.sim_tick,
        "sim_time_s": observation.sim_time_s,
    }


def _observation_ref_from_mapping(raw: Mapping[str, Any]) -> ControlObservationRef:
    _exact_keys(
        raw,
        {
            "captured_monotonic_ns",
            "generation",
            "run_id",
            "schema_version",
            "sequence",
            "sim_tick",
            "sim_time_s",
        },
        "final_observation",
    )
    return ControlObservationRef(
        run_id=raw["run_id"],
        generation=raw["generation"],
        sim_tick=raw["sim_tick"],
        sim_time_s=raw["sim_time_s"],
        sequence=raw["sequence"],
        captured_monotonic_ns=raw["captured_monotonic_ns"],
        schema_version=raw["schema_version"],
    )


def _mapping(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise ControlValidationError(f"{path} must be an object")
    return value


def _exact_keys(value: Mapping[str, Any], expected: set[str], path: str) -> None:
    actual = set(value)
    if actual != expected:
        unknown = sorted(actual - expected)
        missing = sorted(expected - actual)
        raise ControlValidationError(f"{path} keys mismatch; unknown={unknown}, missing={missing}")


def _string_tuple(value: Any, path: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ControlValidationError(f"{path} must be an array of strings")
    return tuple(value)


def _number_tuple(value: Any, path: str) -> tuple[float, ...]:
    if not isinstance(value, list):
        raise ControlValidationError(f"{path} must be an array of numbers")
    return tuple(value)


def _revision_pair(value: Any) -> tuple[str, str]:
    if not isinstance(value, list) or len(value) != 2 or any(not isinstance(item, str) for item in value):
        raise ControlValidationError("scoped revision must be a two-string array")
    return (value[0], value[1])


def _raise_non_finite(value: str):
    raise ControlValidationError(f"non-finite JSON number {value!r} is forbidden")


__all__ = (
    "APPLIED_CONTROL_FRAME_SCHEMA_VERSION",
    "CHUNK_RESULT_SCHEMA_VERSION",
    "CONTROL_AUDIT_CODEC_MAX_BYTES",
    "applied_frame_to_dict",
    "chunk_digest",
    "chunk_result_to_dict",
    "chunk_to_dict",
    "decode_applied_frame",
    "decode_chunk",
    "decode_chunk_result",
    "encode_applied_frame",
    "encode_chunk",
    "encode_chunk_result",
    "validate_chunk_limits",
)
