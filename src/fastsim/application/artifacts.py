"""Private scoped implementation of the plugin artifact-read service."""

from __future__ import annotations

import asyncio
import json
import math
import re
import sys
import threading
import time
import urllib.parse
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Protocol, runtime_checkable

from fastsim.api.artifacts import ARTIFACT_READ_SERVICE_ID, ArtifactDescriptor, ResolvedArtifact
from fastsim.plan import ExecutionPlan, FrozenDict
from fastsim.plugins.errors import PluginServiceAccessError, PluginServiceRevokedError

_ARTIFACT_RECORD_FIELDS = frozenset({"cache_hit", "format", "local_path", "requested_uri", "resolved_uri", "sha256"})
_MAX_PRIVATE_TEXT = 4096
_MAX_HASH_OUTPUT_BYTES = 4096
_HASH_CANCEL_TIMEOUT_SECONDS = 2.0
_HASH_TERMINATE_GRACE_SECONDS = 0.1
_WORKER_ERROR = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,127}$")

# This worker is deliberately self-contained and receives the private path over
# stdin, so the path is not placed in argv or imported into a thread that cannot
# be cancelled.  It reports only a digest/byte count or a sanitized error type.
_HASH_WORKER_SOURCE = r"""
import hashlib
import json
import sys

assert sys.dont_write_bytecode

try:
    path = json.loads(sys.stdin.buffer.readline().decode("utf-8"))
    if type(path) is not str or not path:
        raise TypeError("invalid path")
    digest = hashlib.sha256()
    size_bytes = 0
    with open(path, "rb", buffering=0) as stream:
        while True:
            block = stream.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
            size_bytes += len(block)
    result = {"sha256": digest.hexdigest(), "size_bytes": size_bytes}
except BaseException as error:
    result = {"error": type(error).__name__}
sys.stdout.write(json.dumps(result, separators=(",", ":"), sort_keys=True))
"""


@runtime_checkable
class _RevocationGuard(Protocol):
    @property
    def active(self) -> bool: ...

    def require_active(self, service_id: str) -> None: ...

    def revoked_error(self, service_id: str) -> PluginServiceRevokedError: ...


@dataclass(frozen=True, slots=True)
class _ArtifactGrantRecord:
    descriptor: ArtifactDescriptor
    requested_uri: str
    resolved_uri: str
    local_path: Path


@dataclass(frozen=True, slots=True)
class _HashResult:
    sha256: str
    size_bytes: int


@dataclass(slots=True)
class _HashJob:
    record: _ArtifactGrantRecord
    task: asyncio.Task[_HashResult] | None = None
    process: asyncio.subprocess.Process | None = None
    cancel_deadline: float | None = None


class _ArtifactHashError(Exception):
    __slots__ = ("error_type",)

    def __init__(self, error_type: str) -> None:
        self.error_type = error_type
        super().__init__(error_type)


class ScopedArtifactReadGrant:
    """Revocable, exact-artifact catalog owned by the application broker."""

    __slots__ = ("_descriptors", "_index", "_instance", "_jobs", "_lock", "_revoked", "_token")

    def __init__(
        self,
        records: tuple[_ArtifactGrantRecord, ...],
        token: _RevocationGuard,
        instance: str,
    ) -> None:
        if (
            type(records) is not tuple
            or not records
            or any(type(record) is not _ArtifactGrantRecord for record in records)
        ):
            raise TypeError("artifact grant requires a non-empty exact record tuple")
        artifact_ids = tuple(record.descriptor.artifact_id for record in records)
        if len(set(artifact_ids)) != len(artifact_ids) or artifact_ids != tuple(sorted(artifact_ids)):
            raise ValueError("artifact grant descriptors must have unique canonical IDs")
        if not isinstance(token, _RevocationGuard):
            raise TypeError("artifact grant requires a revocation guard")
        if type(instance) is not str or not instance:
            raise TypeError("artifact grant instance must be an exact non-empty string")
        self._descriptors: tuple[ArtifactDescriptor, ...] | None = tuple(record.descriptor for record in records)
        self._index: Mapping[str, _ArtifactGrantRecord] | None = dict(zip(artifact_ids, records, strict=True))
        self._token = token
        self._instance = instance
        self._lock = threading.Lock()
        self._revoked = False
        self._jobs: dict[int, _HashJob] = {}

    @property
    def service_id(self) -> str:
        return ARTIFACT_READ_SERVICE_ID

    @property
    def descriptors(self) -> tuple[ArtifactDescriptor, ...]:
        self._token.require_active(self.service_id)
        with self._lock:
            descriptors = self._descriptors
        if descriptors is None:
            raise self._token.revoked_error(self.service_id) from None
        return descriptors

    async def resolve(self, artifact_id: str) -> ResolvedArtifact:
        if type(artifact_id) is not str:
            raise TypeError("artifact lookup requires an exact string ID")
        with self._lock:
            self._token.require_active(self.service_id)
            index = self._index
            if index is None or self._revoked:
                raise self._token.revoked_error(self.service_id) from None
            try:
                record = index[artifact_id]
            except KeyError:
                raise PluginServiceAccessError(
                    service_id=self.service_id,
                    instance=self._instance,
                    reason=f"artifact {artifact_id!r} is outside the exact grant",
                ) from None
            job = _HashJob(record=record)
            task = asyncio.create_task(
                self._hash_record(job),
                name=f"fastsim-artifact-hash:{self._instance}:{artifact_id}",
            )
            job.task = task
            job_key = id(job)
            self._jobs[job_key] = job
            task.add_done_callback(partial(self._hash_job_done, job_key))

        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            if self._revoked_or_inactive():
                raise self._token.revoked_error(self.service_id) from None
            await self._cancel_job(job, time.monotonic() + _HASH_CANCEL_TIMEOUT_SECONDS)
            raise
        except _ArtifactHashError as error:
            if self._revoked_or_inactive():
                raise self._token.revoked_error(self.service_id) from None
            raise PluginServiceAccessError(
                service_id=self.service_id,
                instance=self._instance,
                reason=f"artifact {artifact_id!r} cannot be verified: {error.error_type}",
            ) from None
        except TimeoutError:
            if self._revoked_or_inactive():
                raise self._token.revoked_error(self.service_id) from None
            raise PluginServiceAccessError(
                service_id=self.service_id,
                instance=self._instance,
                reason=f"artifact {artifact_id!r} hash worker cleanup timed out",
            ) from None
        self._require_active_grant()
        if result.sha256 != record.descriptor.sha256:
            raise PluginServiceAccessError(
                service_id=self.service_id,
                instance=self._instance,
                reason=f"artifact {artifact_id!r} digest differs from the compiled lock",
            ) from None
        descriptor = record.descriptor
        return ResolvedArtifact(
            artifact_id=descriptor.artifact_id,
            format=descriptor.format,
            sha256=descriptor.sha256,
            cache_hit=descriptor.cache_hit,
            requested_uri=record.requested_uri,
            resolved_uri=record.resolved_uri,
            local_path=str(record.local_path),
            size_bytes=result.size_bytes,
        )

    async def _revoke(self, deadline: float) -> None:
        if not isinstance(deadline, (int, float)) or isinstance(deadline, bool) or not math.isfinite(float(deadline)):
            raise TypeError("artifact grant revocation deadline must be a monotonic timestamp")
        with self._lock:
            if self._revoked and not self._jobs:
                return
            self._revoked = True
            self._descriptors = None
            self._index = None
            jobs = tuple(self._jobs.values())
            for job in jobs:
                job.cancel_deadline = float(deadline)

        for job in jobs:
            if job.process is not None and job.process.returncode is None:
                _terminate_now(job.process)
            if job.task is not None:
                job.task.cancel()
        tasks = tuple(job.task for job in jobs if job.task is not None)
        cleanup_failures: list[TimeoutError] = []
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=_remaining(deadline))
            if pending:
                for job in jobs:
                    if job.task in pending and job.process is not None and job.process.returncode is None:
                        _kill_now(job.process)
                _, pending = await asyncio.wait(pending, timeout=_remaining(deadline))
                pending = {task for task in pending if not task.done()}
            if pending:
                # Each unfinished task remains in ``_jobs`` and owns its worker
                # cleanup.  Its done callback removes it after the child watcher
                # confirms exit, so a deadline failure never becomes untracked.
                raise TimeoutError(f"artifact grant {self._instance!r} hash cleanup timed out")
            for task in tasks:
                if task.cancelled():
                    continue
                error = task.exception()
                if isinstance(error, TimeoutError):
                    cleanup_failures.append(error)
        with self._lock:
            for job in jobs:
                if job.task is None or job.task.done():
                    self._jobs.pop(id(job), None)
        if cleanup_failures:
            raise ExceptionGroup(
                f"artifact grant {self._instance!r} hash cleanup failed",
                cleanup_failures,
            )

    async def _hash_record(self, job: _HashJob) -> _HashResult:
        process: asyncio.subprocess.Process | None = None
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-B",
                "-S",
                "-c",
                _HASH_WORKER_SOURCE,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            with self._lock:
                job.process = process
                cancelled = self._revoked or job.cancel_deadline is not None
                deadline = job.cancel_deadline
            if cancelled:
                await _stop_process(process, deadline or time.monotonic())
                raise asyncio.CancelledError

            payload = json.dumps(str(job.record.local_path), ensure_ascii=True).encode("utf-8") + b"\n"
            stdout, _stderr = await process.communicate(input=payload)
            if process.returncode != 0:
                raise _ArtifactHashError("HashWorkerError")
            return _parse_hash_result(stdout)
        except asyncio.CancelledError:
            if process is not None:
                with self._lock:
                    deadline = job.cancel_deadline
                await _stop_process(
                    process,
                    deadline or (time.monotonic() + _HASH_CANCEL_TIMEOUT_SECONDS),
                )
            raise
        except _ArtifactHashError:
            raise
        except (OSError, TypeError, ValueError) as error:
            if process is not None:
                await _stop_process(process, time.monotonic() + _HASH_CANCEL_TIMEOUT_SECONDS)
            raise _ArtifactHashError(type(error).__name__) from None
        finally:
            with self._lock:
                if job.process is process:
                    job.process = None

    async def _cancel_job(self, job: _HashJob, deadline: float) -> None:
        with self._lock:
            job.cancel_deadline = deadline
            process = job.process
            task = job.task
        if process is not None and process.returncode is None:
            _terminate_now(process)
        if task is None:
            return
        task.cancel()
        _, pending = await asyncio.wait((task,), timeout=_remaining(deadline))
        with self._lock:
            process = job.process
        if pending and process is not None and process.returncode is None:
            _kill_now(process)
            await asyncio.wait(pending, timeout=_remaining(deadline))
        # If a hostile/uninterruptible worker outlives the local cancellation
        # budget, its task intentionally stays in ``_jobs``.  Broker revocation
        # can retry it, and ``_hash_job_done`` removes it only after real exit.

    def _hash_job_done(self, job_key: int, task: asyncio.Task[_HashResult]) -> None:
        if not task.cancelled():
            with suppress(Exception):
                task.exception()
        with self._lock:
            job = self._jobs.get(job_key)
            if job is not None and job.task is task:
                self._jobs.pop(job_key, None)

    def _revoked_or_inactive(self) -> bool:
        with self._lock:
            revoked = self._revoked
        return revoked or not self._token.active

    def _require_active_grant(self) -> None:
        self._token.require_active(self.service_id)
        with self._lock:
            if self._revoked:
                raise self._token.revoked_error(self.service_id) from None


def artifact_records(plan: ExecutionPlan, instance: str) -> tuple[_ArtifactGrantRecord, ...]:
    """Lower core-private artifact locations without placing them in PluginBinding."""

    if not isinstance(plan, ExecutionPlan):
        raise TypeError("artifact records require an ExecutionPlan")
    if type(instance) is not str or not instance:
        raise TypeError("artifact records require an exact non-empty instance")
    plugin = plan.plugins.get(instance)
    if not isinstance(plugin, FrozenDict):
        raise _invalid_artifact(instance, "plugin instance is absent from the compiled plan")
    requirements = plugin.get("requirements")
    if not isinstance(requirements, FrozenDict):
        raise _invalid_artifact(instance, "compiled requirements are not an immutable mapping")
    artifacts = requirements.get("artifacts")
    if artifacts is None:
        return ()
    if not isinstance(artifacts, FrozenDict):
        raise _invalid_artifact(instance, "compiled artifact requirements are not an immutable mapping")

    result: list[_ArtifactGrantRecord] = []
    for artifact_id, record in sorted(artifacts.items()):
        if type(artifact_id) is not str or not isinstance(record, FrozenDict):
            raise _invalid_artifact(instance, "artifact records must map exact IDs to immutable mappings")
        if frozenset(record) != _ARTIFACT_RECORD_FIELDS:
            raise _invalid_artifact(instance, f"artifact {artifact_id!r} has invalid compiled fields")
        try:
            local_path_value = record["local_path"]
            if type(local_path_value) is not str:
                raise TypeError("local path is not an exact string")
            local_path = Path(local_path_value)
            if not local_path.is_absolute():
                raise ValueError("local path is not absolute")
            descriptor = ArtifactDescriptor(
                artifact_id=artifact_id,
                format=record["format"],
                sha256=record["sha256"],
                cache_hit=record["cache_hit"],
            )
            grant_record = _ArtifactGrantRecord(
                descriptor=descriptor,
                requested_uri=_validated_private_uri(record["requested_uri"], "requested_uri"),
                resolved_uri=_validated_private_uri(record["resolved_uri"], "resolved_uri"),
                local_path=local_path,
            )
        except (KeyError, TypeError, ValueError) as error:
            raise _invalid_artifact(
                instance,
                f"artifact {artifact_id!r} is invalid: {type(error).__name__}",
            ) from None
        result.append(grant_record)
    return tuple(result)


def _invalid_artifact(instance: str, reason: str) -> PluginServiceAccessError:
    return PluginServiceAccessError(
        service_id=ARTIFACT_READ_SERVICE_ID,
        instance=instance,
        reason=reason,
    )


def _validated_private_uri(value: object, label: str) -> str:
    if type(value) is not str or not value or len(value) > _MAX_PRIVATE_TEXT or "\x00" in value:
        raise TypeError(f"artifact {label} must be an exact non-empty bounded string")
    try:
        parsed = urllib.parse.urlsplit(value)
        _ = parsed.port
    except ValueError as error:
        raise ValueError(f"artifact {label} is not a valid sanitized URI") from error
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError(f"artifact {label} must not contain credentials, query parameters, or fragments")
    return value


def _parse_hash_result(payload: bytes) -> _HashResult:
    if type(payload) is not bytes or not payload or len(payload) > _MAX_HASH_OUTPUT_BYTES:
        raise _ArtifactHashError("HashWorkerProtocolError")
    try:
        value = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _ArtifactHashError("HashWorkerProtocolError") from None
    if type(value) is not dict:
        raise _ArtifactHashError("HashWorkerProtocolError")
    if frozenset(value) == {"error"}:
        error_type = value["error"]
        if type(error_type) is not str or _WORKER_ERROR.fullmatch(error_type) is None:
            raise _ArtifactHashError("HashWorkerProtocolError")
        raise _ArtifactHashError(error_type)
    if frozenset(value) != {"sha256", "size_bytes"}:
        raise _ArtifactHashError("HashWorkerProtocolError")
    digest = value["sha256"]
    size_bytes = value["size_bytes"]
    if (
        type(digest) is not str
        or len(digest) != 64
        or any(character not in "0123456789abcdef" for character in digest)
        or type(size_bytes) is not int
        or size_bytes < 0
    ):
        raise _ArtifactHashError("HashWorkerProtocolError")
    return _HashResult(sha256=digest, size_bytes=size_bytes)


async def _stop_process(process: asyncio.subprocess.Process, deadline: float) -> None:
    if process.returncode is not None:
        return
    _terminate_now(process)
    grace = min(_HASH_TERMINATE_GRACE_SECONDS, _remaining(deadline))
    if grace > 0.0:
        with suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(process.wait()), timeout=grace)
    if process.returncode is not None:
        return
    _kill_now(process)
    remaining = _remaining(deadline)
    if remaining <= 0.0:
        await asyncio.sleep(0)
    else:
        with suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(process.wait()), timeout=remaining)
    if process.returncode is None:
        raise TimeoutError("artifact hash worker cleanup timed out")


def _terminate_now(process: asyncio.subprocess.Process) -> None:
    with suppress(ProcessLookupError):
        process.terminate()


def _kill_now(process: asyncio.subprocess.Process) -> None:
    with suppress(ProcessLookupError):
        process.kill()


def _remaining(deadline: float) -> float:
    return max(0.0, float(deadline) - time.monotonic())


__all__ = ("ScopedArtifactReadGrant", "artifact_records")
