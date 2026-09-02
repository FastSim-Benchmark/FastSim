"""FastSim-owned checkpoint service over UniRoboSim's physical checkpoint SPI."""

from __future__ import annotations

import asyncio
import json
import os
import struct
import tempfile
import threading
import uuid
import zlib
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, cast

from fastsim.runtime import RuntimeBackend, RuntimeEvent, RuntimeEventKind, RuntimeSnapshot
from fastsim.runtime.checkpoint import (
    CheckpointBusyError,
    CheckpointCompatibilityError,
    CheckpointError,
    CheckpointHandle,
    CheckpointRestoreResult,
    CheckpointService,
)

from .adapter import _AdapterCheckpoint, _api, _CheckpointTarget, _UniRoboSimAdapter

_FILE_SCHEMA = "fastsim-checkpoint-file/1"
_MAGIC = b"FASTFSC1"
_PREFIX = struct.Struct(">8sIQI")
_MAX_HEADER_BYTES = 8 * 1024 * 1024
_MAX_PAYLOAD_BYTES = 4 * 1024**3


@dataclass(frozen=True, slots=True)
class _CheckpointEntry:
    handle: CheckpointHandle
    checkpoint: _AdapterCheckpoint
    local_capture_record_sequence: int | None
    local: bool


@dataclass(frozen=True, slots=True)
class _CaptureCommand:
    operation: ClassVar[str] = "checkpoint.create"
    checkpoint_id: str
    executor: object
    publish: Callable[[RuntimeEventKind, dict[str, object]], RuntimeEvent]

    def execute(
        self, backend: RuntimeBackend, context: RuntimeSnapshot
    ) -> tuple[_AdapterCheckpoint, RuntimeEvent] | CheckpointError:
        busy = _idle_control_error(self.executor)
        if busy is not None:
            return busy
        if type(backend) is not _UniRoboSimAdapter:
            return CheckpointError("checkpoint backend authority is unavailable")
        _, _, _, supported = backend._checkpoint_identity()
        if not supported:
            return CheckpointCompatibilityError("selected backend does not implement checkpoint@1")
        checkpoint = backend._create_checkpoint()
        event = self.publish(
            RuntimeEventKind.CHECKPOINT_CREATED,
            {
                "checkpoint_id": self.checkpoint_id,
                "source_run_id": context.run_id,
                "source_generation": context.generation,
                "source_tick": context.tick,
                "source_sim_time_s": context.sim_time_seconds,
            },
        )
        return checkpoint, event


@dataclass(frozen=True, slots=True)
class _RestoreCommand:
    operation: ClassVar[str] = "checkpoint.restore"
    entry: _CheckpointEntry
    executor: object
    publish: Callable[[RuntimeEventKind, dict[str, object]], RuntimeEvent]
    mark_planning_dirty: Callable[[int], None] | None

    def execute(
        self, backend: RuntimeBackend, context: RuntimeSnapshot
    ) -> tuple[object, RuntimeEvent] | CheckpointError:
        busy = _idle_control_error(self.executor)
        if busy is not None:
            return busy
        if type(backend) is not _UniRoboSimAdapter:
            return CheckpointError("checkpoint backend authority is unavailable")
        provider_id, world_id, adapter_generation, supported = backend._checkpoint_identity()
        world_checkpoint = cast(Any, self.entry.checkpoint.world_checkpoint)
        if not supported:
            return CheckpointCompatibilityError("selected backend does not implement checkpoint@1")
        if world_checkpoint.provider_id != provider_id or world_checkpoint.world_id != world_id:
            return CheckpointCompatibilityError("checkpoint provider/world differs from the active Run")
        if (
            self.entry.local
            and (
                self.entry.handle.run_id != context.run_id
                or self.entry.handle.source_generation != context.generation
                or adapter_generation != context.generation
            )
        ):
            return CheckpointCompatibilityError("in-memory checkpoint crossed a Runtime reset generation")
        result = backend._restore_checkpoint(self.entry.checkpoint)
        if self.mark_planning_dirty is not None:
            self.mark_planning_dirty(context.generation)
        event = self.publish(
            RuntimeEventKind.CHECKPOINT_RESTORED,
            {
                "checkpoint_id": self.entry.handle.checkpoint_id,
                "checkpoint_source_run_id": self.entry.handle.run_id,
                "checkpoint_source_generation": self.entry.handle.source_generation,
                "checkpoint_source_tick": self.entry.handle.source_tick,
                "checkpoint_capture_record_sequence": self.entry.local_capture_record_sequence,
                "external_root": not self.entry.local,
                "initial_commit": False,
            },
        )
        return result, event


class _CheckpointRoot:
    """Own opaque handles, authority submission and the bounded ``.fsc`` codec."""

    __slots__ = (
        "__adapter",
        "__closed",
        "__entries",
        "__executor",
        "__lock",
        "__mark_planning_dirty",
        "__plan_digest",
        "__publish",
        "__run_id",
        "__runtime_snapshot",
        "__startup_entry",
        "__submit",
        "service",
    )

    def __init__(
        self,
        *,
        run_id: str,
        plan_digest: str,
        adapter: _UniRoboSimAdapter,
        executor: object,
        mark_planning_dirty: Callable[[int], None] | None,
    ) -> None:
        self.__run_id = run_id
        self.__plan_digest = plan_digest
        if type(adapter) is not _UniRoboSimAdapter:
            raise TypeError("checkpoint root requires the exact UniRoboSim adapter")
        self.__adapter = adapter
        self.__executor = executor
        self.__mark_planning_dirty = mark_planning_dirty
        self.__submit: Callable[..., object] | None = None
        self.__runtime_snapshot: Callable[[], RuntimeSnapshot] | None = None
        self.__publish: Callable[[RuntimeEventKind, dict[str, object]], RuntimeEvent] | None = None
        self.__entries: dict[str, _CheckpointEntry] = {}
        self.__startup_entry: _CheckpointEntry | None = None
        self.__lock = threading.RLock()
        self.__closed = False
        self.service = CheckpointService(self._create, self._restore, self._save, self._load)

    def _bind_authority(
        self,
        submit: Callable[..., object],
        runtime_snapshot: Callable[[], RuntimeSnapshot],
        publish: Callable[[RuntimeEventKind, dict[str, object]], RuntimeEvent],
    ) -> None:
        if not all(callable(item) for item in (submit, runtime_snapshot, publish)):
            raise TypeError("checkpoint authority ports must be callable")
        with self.__lock:
            if self.__closed or self.__submit is not None:
                raise RuntimeError("checkpoint authority ports may be bound exactly once")
            self.__submit = submit
            self.__runtime_snapshot = runtime_snapshot
            self.__publish = publish

    async def _create(self) -> CheckpointHandle:
        submit, _snapshot, publish = self._ports()
        checkpoint_id = str(uuid.uuid4())
        ticket = cast(Any, submit(_CaptureCommand(checkpoint_id, self.__executor, publish)))
        outcome = await asyncio.to_thread(ticket.result)
        if isinstance(outcome, CheckpointError):
            raise outcome from None
        checkpoint, event = outcome
        if type(checkpoint) is not _AdapterCheckpoint or type(event) is not RuntimeEvent:
            raise CheckpointError("checkpoint capture returned an invalid settlement")
        world = cast(Any, checkpoint.world_checkpoint)
        handle = CheckpointHandle(
            checkpoint_id=checkpoint_id,
            run_id=self.__run_id,
            plan_digest=self.__plan_digest,
            provider_id=world.provider_id,
            world_id=world.world_id,
            source_generation=event.generation,
            source_tick=event.tick,
            source_sim_time_s=event.sim_time_seconds,
            capture_record_sequence=event.record_sequence,
        )
        entry = _CheckpointEntry(handle, checkpoint, event.record_sequence, True)
        with self.__lock:
            self._require_open()
            self.__entries[checkpoint_id] = entry
        return handle

    async def _restore(self, handle: CheckpointHandle) -> CheckpointRestoreResult:
        entry = self._entry(handle)
        submit, _snapshot, publish = self._ports()
        ticket = cast(
            Any,
            submit(
                _RestoreCommand(
                    entry,
                    self.__executor,
                    publish,
                    self.__mark_planning_dirty,
                )
            ),
        )
        outcome = await asyncio.to_thread(ticket.result)
        if isinstance(outcome, CheckpointError):
            raise outcome from None
        _, event = outcome
        return CheckpointRestoreResult(
            checkpoint_id=handle.checkpoint_id,
            generation=event.generation,
            tick=event.tick,
            sim_time_s=event.sim_time_seconds,
            restore_record_sequence=event.record_sequence,
        )

    async def _save(self, handle: CheckpointHandle, path: Path) -> Path:
        entry = self._entry(handle)
        return await asyncio.to_thread(_write_checkpoint, path, entry)

    async def _load(self, path: Path) -> CheckpointHandle:
        handle, checkpoint = await asyncio.to_thread(
            _read_checkpoint,
            path,
            active_plan_digest=self.__plan_digest,
        )
        entry = _CheckpointEntry(handle, checkpoint, None, False)
        with self.__lock:
            self._require_open()
            previous = self.__entries.get(handle.checkpoint_id)
            if previous is not None:
                if previous.handle != handle or previous.checkpoint != checkpoint:
                    raise CheckpointCompatibilityError("checkpoint identity collides with a different in-memory value")
                return previous.handle
            self.__entries[handle.checkpoint_id] = entry
        return handle

    def _stage_startup(self, handle: CheckpointHandle) -> None:
        """Stage an externally loaded checkpoint before Runtime's first commit."""

        entry = self._entry(handle)
        if entry.local:
            raise CheckpointCompatibilityError("startup checkpoint must be loaded from a .fsc file")
        with self.__lock:
            self._require_open()
            if self.__startup_entry is not None:
                raise CheckpointError("startup checkpoint was already staged")
            self.__adapter._stage_startup_checkpoint(entry.checkpoint)
            self.__startup_entry = entry

    def _complete_startup(self) -> CheckpointRestoreResult:
        """Publish the restore marker after Runtime committed restored tick zero."""

        with self.__lock:
            self._require_open()
            entry = self.__startup_entry
            snapshot = self.__runtime_snapshot
            publish = self.__publish
        if entry is None or snapshot is None or publish is None:
            raise CheckpointError("startup checkpoint was not staged or checkpoint authority is unavailable")
        context = snapshot()
        event = publish(
            RuntimeEventKind.CHECKPOINT_RESTORED,
            {
                "checkpoint_id": entry.handle.checkpoint_id,
                "checkpoint_source_run_id": entry.handle.run_id,
                "checkpoint_source_generation": entry.handle.source_generation,
                "checkpoint_source_tick": entry.handle.source_tick,
                "checkpoint_capture_record_sequence": None,
                "external_root": True,
                "initial_commit": True,
            },
        )
        with self.__lock:
            self.__startup_entry = None
        return CheckpointRestoreResult(
            checkpoint_id=entry.handle.checkpoint_id,
            generation=context.generation,
            tick=context.tick,
            sim_time_s=context.sim_time_seconds,
            restore_record_sequence=event.record_sequence,
        )

    def _entry(self, handle: CheckpointHandle) -> _CheckpointEntry:
        if type(handle) is not CheckpointHandle:
            raise TypeError("checkpoint operation requires an exact CheckpointHandle")
        with self.__lock:
            self._require_open()
            entry = self.__entries.get(handle.checkpoint_id)
        if entry is None or entry.handle != handle:
            raise CheckpointCompatibilityError("checkpoint handle is not owned by this Run")
        return entry

    def _ports(
        self,
    ) -> tuple[
        Callable[..., object],
        Callable[[], RuntimeSnapshot],
        Callable[[RuntimeEventKind, dict[str, object]], RuntimeEvent],
    ]:
        with self.__lock:
            self._require_open()
            submit = self.__submit
            snapshot = self.__runtime_snapshot
            publish = self.__publish
        if submit is None or snapshot is None or publish is None:
            raise CheckpointError("checkpoint service is not prepared")
        return submit, snapshot, publish

    def _close(self) -> None:
        with self.__lock:
            self.__closed = True
            self.__entries.clear()
            self.__startup_entry = None
            self.__submit = None
            self.__runtime_snapshot = None
            self.__publish = None

    def _require_open(self) -> None:
        if self.__closed:
            raise CheckpointError("checkpoint service is closed")


def _idle_control_error(executor: object) -> CheckpointError | None:
    active = getattr(executor, "active_chunk_count", None)
    queued = getattr(executor, "queued_chunk_count", None)
    if type(active) is not int or type(queued) is not int:
        return CheckpointError("checkpoint control fence is unavailable")
    if active or queued:
        return CheckpointBusyError(
            f"checkpoint requires an idle control boundary; active={active}, queued={queued}"
        )
    return None


def _write_checkpoint(path: Path, entry: _CheckpointEntry) -> Path:
    checkpoint = entry.checkpoint
    world = cast(Any, checkpoint.world_checkpoint)
    header = {
        "schema": _FILE_SCHEMA,
        "checkpoint_id": entry.handle.checkpoint_id,
        "source_run_id": entry.handle.run_id,
        "plan_digest": entry.handle.plan_digest,
        "source_runtime_generation": entry.handle.source_generation,
        "source_runtime_tick": entry.handle.source_tick,
        "source_runtime_sim_time_s": entry.handle.source_sim_time_s,
        "capture_record_sequence": entry.handle.capture_record_sequence,
        "world": {
            "schema_version": world.schema_version,
            "provider_id": world.provider_id,
            "world_id": world.world_id,
            "source_generation": world.source_generation,
            "source_tick": {
                "step_index": world.source_tick.step_index,
                "sim_time_seconds": world.source_tick.sim_time_seconds,
            },
            "payload_schema": world.payload_schema,
            "fidelity": world.fidelity.value,
            "entity_count": world.entity_count,
        },
        "persistent_targets": [
            {
                "entity_id": item.entity_id,
                "group": item.group,
                "axes": list(item.axes),
                "values": list(item.values),
                "units": list(item.units),
            }
            for item in checkpoint.persistent_targets
        ],
    }
    encoded = json.dumps(header, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    payload = world.payload
    if not encoded or len(encoded) > _MAX_HEADER_BYTES or not payload or len(payload) > _MAX_PAYLOAD_BYTES:
        raise CheckpointError("checkpoint exceeds the .fsc v1 bounds")
    checksum = zlib.crc32(payload, zlib.crc32(encoded)) & 0xFFFFFFFF
    prefix = _PREFIX.pack(_MAGIC, len(encoded), len(payload), checksum)
    parent = path.expanduser().resolve().parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(prefix)
            stream.write(encoded)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path.expanduser().resolve())
    except BaseException:
        with suppress(OSError):
            os.unlink(temporary)
        raise
    return path.expanduser().resolve()


def _read_checkpoint(
    path: Path,
    *,
    active_plan_digest: str,
) -> tuple[CheckpointHandle, _AdapterCheckpoint]:
    source = path.expanduser().resolve()
    try:
        with source.open("rb") as stream:
            prefix = stream.read(_PREFIX.size)
            if len(prefix) != _PREFIX.size:
                raise CheckpointCompatibilityError("checkpoint file is truncated")
            magic, header_size, payload_size, expected_crc = _PREFIX.unpack(prefix)
            if magic != _MAGIC or not 1 <= header_size <= _MAX_HEADER_BYTES:
                raise CheckpointCompatibilityError("checkpoint file header is invalid")
            if not 1 <= payload_size <= _MAX_PAYLOAD_BYTES:
                raise CheckpointCompatibilityError("checkpoint payload size is invalid")
            encoded = stream.read(header_size)
            payload = stream.read(payload_size)
            if len(encoded) != header_size or len(payload) != payload_size or stream.read(1):
                raise CheckpointCompatibilityError("checkpoint file length is invalid")
    except OSError as error:
        raise CheckpointError(f"checkpoint file cannot be read: {error}") from None
    actual_crc = zlib.crc32(payload, zlib.crc32(encoded)) & 0xFFFFFFFF
    if actual_crc != expected_crc:
        raise CheckpointCompatibilityError("checkpoint checksum differs")
    try:
        document = json.loads(encoded)
        if type(document) is not dict or document.get("schema") != _FILE_SCHEMA:
            raise ValueError
        if document["plan_digest"] != active_plan_digest:
            raise CheckpointCompatibilityError("checkpoint Plan digest differs from the active Run")
        world_doc = document["world"]
        tick_doc = world_doc["source_tick"]
        api = _api()
        world = api.WorldCheckpoint(
            provider_id=world_doc["provider_id"],
            world_id=world_doc["world_id"],
            source_generation=world_doc["source_generation"],
            source_tick=api.Tick(tick_doc["step_index"], tick_doc["sim_time_seconds"]),
            payload_schema=world_doc["payload_schema"],
            fidelity=api.CheckpointFidelity(world_doc["fidelity"]),
            payload=payload,
            entity_count=world_doc["entity_count"],
            schema_version=world_doc["schema_version"],
        )
        targets = tuple(
            _CheckpointTarget(
                entity_id=item["entity_id"],
                group=item["group"],
                axes=tuple(item["axes"]),
                values=tuple(float(value) for value in item["values"]),
                units=tuple(item["units"]),
            )
            for item in document["persistent_targets"]
        )
        handle = CheckpointHandle(
            checkpoint_id=document["checkpoint_id"],
            run_id=document["source_run_id"],
            plan_digest=document["plan_digest"],
            provider_id=world.provider_id,
            world_id=world.world_id,
            source_generation=document["source_runtime_generation"],
            source_tick=document["source_runtime_tick"],
            source_sim_time_s=document["source_runtime_sim_time_s"],
            capture_record_sequence=document["capture_record_sequence"],
        )
    except CheckpointCompatibilityError:
        raise
    except (KeyError, TypeError, ValueError, OverflowError):
        raise CheckpointCompatibilityError("checkpoint metadata is invalid") from None
    return handle, _AdapterCheckpoint(cast(object, world), targets)


__all__ = ("_CheckpointRoot",)
