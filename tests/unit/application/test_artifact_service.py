from __future__ import annotations

import asyncio
import hashlib
import sys
import time
from pathlib import Path

import pytest

from fastsim.api import (
    ARTIFACT_READ_SERVICE_ID,
    ArtifactDescriptor,
    ResolvedArtifact,
    ScopedArtifactReadService,
)
from fastsim.application import artifacts as artifact_module
from fastsim.application.artifacts import ScopedArtifactReadGrant, artifact_records
from fastsim.plan import ExecutionPlan, FrozenDict, ScenarioPlan, content_digest, freeze
from fastsim.plugins import PluginServiceAccessError, PluginServiceRevokedError


class _Token:
    def __init__(self, instance: str = "policy") -> None:
        self.instance = instance
        self.active = True

    def require_active(self, service_id: str) -> None:
        if not self.active:
            raise self.revoked_error(service_id)

    def revoked_error(self, service_id: str) -> PluginServiceRevokedError:
        return PluginServiceRevokedError(
            service_id=service_id,
            instance=self.instance,
            reason="test grant revoked",
        )


def _plan(
    path: Path,
    digest: str,
    *,
    include_artifact: bool = True,
    requested_uri: str | None = None,
    resolved_uri: str | None = None,
) -> ExecutionPlan:
    artifacts = (
        {
            "model": {
                "cache_hit": True,
                "format": "onnx",
                "local_path": str(path),
                "requested_uri": requested_uri or "models/model.onnx",
                "resolved_uri": resolved_uri or path.as_uri(),
                "sha256": digest,
            }
        }
        if include_artifact
        else {}
    )
    plugins = freeze(
        {
            "policy": {
                "component": {
                    "identity": "plugin://fastsim/model",
                    "manifest_sha256": "a" * 64,
                    "variant": "*",
                    "version": "0.1.0",
                },
                "role": "control_producer",
                "requirements": {
                    "artifacts": artifacts,
                    "bindings": {},
                    "control_groups": {},
                    "observation_channels": [],
                    "services": [],
                },
                "bindings": {},
                "access": {"control": {}, "observe": [], "services": []},
                "session": {},
                "config": {},
            }
        }
    )
    assert isinstance(plugins, FrozenDict)
    scenario = ScenarioPlan(
        schema="fastsim-scenario-plan/1",
        source=FrozenDict({"authoring_path": "scenario", "kind": "inline"}),
        scene=FrozenDict(),
        behavior=None,
        evaluation=None,
        digest=content_digest(
            {
                "behavior": None,
                "evaluation": None,
                "scene": {},
                "schema": "fastsim-scenario-plan/1",
            }
        ),
    )
    return ExecutionPlan(
        schema="fastsim-execution-plan/2",
        name="artifact-service-test",
        backend="oracle",
        runtime=FrozenDict(),
        scenario=scenario,
        entities=FrozenDict(),
        control=FrozenDict(),
        plugins=plugins,
        components=(),
        provenance=FrozenDict(),
        authoring_sha256="b" * 64,
        effective_sha256="c" * 64,
        digest="d" * 64,
    )


def test_scoped_artifact_resolve_revalidates_digest_and_revokes(tmp_path: Path) -> None:
    async def scenario() -> None:
        model = tmp_path / "model.onnx"
        model.write_bytes(b"stable-model")
        digest = hashlib.sha256(model.read_bytes()).hexdigest()
        records = artifact_records(_plan(model, digest), "policy")
        token = _Token()
        grant = ScopedArtifactReadGrant(records, token, "policy")

        assert isinstance(grant, ScopedArtifactReadService)
        assert grant.service_id == ARTIFACT_READ_SERVICE_ID
        assert grant.descriptors == (records[0].descriptor,)
        for private_name in ("local_path", "requested_uri", "resolved_uri", "size_bytes"):
            assert not hasattr(grant.descriptors[0], private_name)
        assert str(model) not in repr(grant.descriptors)
        resolved = await grant.resolve("model")
        assert isinstance(resolved, ResolvedArtifact)
        assert resolved.local_path == str(model)
        assert resolved.sha256 == digest
        assert resolved.size_bytes == len(b"stable-model")

        model.write_bytes(b"tampered-model")
        with pytest.raises(PluginServiceAccessError, match="digest differs"):
            await grant.resolve("model")
        with pytest.raises(PluginServiceAccessError, match="outside the exact grant"):
            await grant.resolve("other")

        token.active = False
        await grant._revoke(0.0)
        with pytest.raises(PluginServiceRevokedError):
            _ = grant.descriptors
        with pytest.raises(PluginServiceRevokedError):
            await grant.resolve("model")

    asyncio.run(scenario())


def test_hash_worker_launches_isolated_with_bytecode_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        model = tmp_path / "model.onnx"
        model.write_bytes(b"bytecode-policy")
        digest = hashlib.sha256(model.read_bytes()).hexdigest()
        observed_commands: list[tuple[object, ...]] = []
        original_create_subprocess_exec = asyncio.create_subprocess_exec

        async def capture_command(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
            observed_commands.append(args)
            return await original_create_subprocess_exec(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(artifact_module.asyncio, "create_subprocess_exec", capture_command)
        grant = ScopedArtifactReadGrant(artifact_records(_plan(model, digest), "policy"), _Token(), "policy")

        resolved = await grant.resolve("model")

        assert resolved.sha256 == digest
        assert len(observed_commands) == 1
        command = observed_commands[0]
        assert command[:5] == (sys.executable, "-I", "-B", "-S", "-c")
        assert command[5] == artifact_module._HASH_WORKER_SOURCE

    asyncio.run(scenario())


def test_resolved_artifact_rejects_credentials_and_relative_local_path() -> None:
    common = {
        "artifact_id": "model",
        "format": "onnx",
        "sha256": "a" * 64,
        "cache_hit": True,
        "size_bytes": 1,
    }
    with pytest.raises(ValueError, match="credentials"):
        ResolvedArtifact(
            **common,
            requested_uri="https://token@example.invalid/model.onnx",
            resolved_uri="https://example.invalid/model.onnx",
            local_path="/cache/model.onnx",
        )
    with pytest.raises(ValueError, match="absolute"):
        ResolvedArtifact(
            **common,
            requested_uri="model.onnx",
            resolved_uri="file:///cache/model.onnx",
            local_path="cache/model.onnx",
        )
    with pytest.raises(ValueError, match="valid sanitized URI"):
        ResolvedArtifact(
            **common,
            requested_uri="https://example.invalid:invalid/model.onnx",
            resolved_uri="https://example.invalid/model.onnx",
            local_path="/cache/model.onnx",
        )


@pytest.mark.parametrize(
    ("uri_field", "uri"),
    (
        ("requested_uri", "https://example.invalid:invalid/model.onnx"),
        ("resolved_uri", "https://example.invalid:65536/model.onnx"),
    ),
)
def test_artifact_catalog_rejects_malformed_private_uri_ports(
    tmp_path: Path,
    uri_field: str,
    uri: str,
) -> None:
    options = {uri_field: uri}
    with pytest.raises(PluginServiceAccessError, match="invalid: ValueError"):
        artifact_records(_plan(tmp_path / "model.onnx", "a" * 64, **options), "policy")


def test_missing_artifact_requirements_produce_no_service_descriptors() -> None:
    assert artifact_records(_plan(Path("/missing"), "a" * 64, include_artifact=False), "policy") == ()


def test_artifact_catalog_construction_performs_no_filesystem_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = tmp_path / "model.onnx"
    digest = "a" * 64

    def forbidden_probe(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("artifact catalog construction must not probe the filesystem")

    monkeypatch.setattr(Path, "is_file", forbidden_probe)
    monkeypatch.setattr(Path, "stat", forbidden_probe)
    records = artifact_records(_plan(model, digest), "policy")

    assert records[0].descriptor == ArtifactDescriptor(
        artifact_id="model",
        format="onnx",
        sha256=digest,
        cache_hit=True,
    )


def test_missing_artifact_fails_closed_only_when_resolved(tmp_path: Path) -> None:
    async def scenario() -> None:
        model = tmp_path / "missing.onnx"
        records = artifact_records(_plan(model, "a" * 64), "policy")
        grant = ScopedArtifactReadGrant(records, _Token(), "policy")

        with pytest.raises(PluginServiceAccessError, match="cannot be verified: FileNotFoundError"):
            await grant.resolve("model")

    asyncio.run(scenario())


def test_hash_worker_keeps_application_loop_responsive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        model = tmp_path / "model.onnx"
        model.write_bytes(b"responsive-model")
        digest = hashlib.sha256(model.read_bytes()).hexdigest()
        original_worker = artifact_module._HASH_WORKER_SOURCE
        monkeypatch.setattr(
            artifact_module,
            "_HASH_WORKER_SOURCE",
            "import time\ntime.sleep(0.25)\n" + original_worker,
        )
        records = artifact_records(_plan(model, digest), "policy")
        grant = ScopedArtifactReadGrant(records, _Token(), "policy")
        resolve_task = asyncio.create_task(grant.resolve("model"))

        ticks = 0
        while not resolve_task.done():
            ticks += 1
            await asyncio.sleep(0.01)

        resolved = await resolve_task
        assert resolved.sha256 == digest
        assert ticks >= 10

    asyncio.run(scenario())


def test_revocation_terminates_slow_hash_worker_within_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        model = tmp_path / "model.onnx"
        model.write_bytes(b"slow-model")
        digest = hashlib.sha256(model.read_bytes()).hexdigest()
        marker = tmp_path / "hash-worker-ready"
        slow_worker = f"""
import json
import signal
import sys
import time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open({str(marker)!r}, "w", encoding="utf-8") as marker_stream:
    marker_stream.write("ready")
json.loads(sys.stdin.buffer.readline().decode("utf-8"))
while True:
    time.sleep(1.0)
"""
        monkeypatch.setattr(artifact_module, "_HASH_WORKER_SOURCE", slow_worker)
        records = artifact_records(_plan(model, digest), "policy")
        token = _Token()
        grant = ScopedArtifactReadGrant(records, token, "policy")
        resolve_task = asyncio.create_task(grant.resolve("model"))

        ready_deadline = time.monotonic() + 2.0
        while not marker.exists() and time.monotonic() < ready_deadline:
            await asyncio.sleep(0.01)
        assert marker.exists(), "slow hash worker did not start"
        with grant._lock:
            process = next(job.process for job in grant._jobs.values())
        assert process is not None and process.returncode is None

        token.active = False
        started = time.monotonic()
        await grant._revoke(time.monotonic() + 1.0)
        elapsed = time.monotonic() - started

        with pytest.raises(PluginServiceRevokedError):
            await resolve_task
        assert elapsed < 1.0
        assert process.returncode is not None
        with grant._lock:
            assert grant._jobs == {}

    asyncio.run(scenario())


def test_cancelled_resolve_does_not_leave_hash_worker_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        model = tmp_path / "model.onnx"
        model.write_bytes(b"cancelled-model")
        digest = hashlib.sha256(model.read_bytes()).hexdigest()
        marker = tmp_path / "cancel-worker-ready"
        slow_worker = f"""
import json
import signal
import sys
import time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open({str(marker)!r}, "w", encoding="utf-8") as marker_stream:
    marker_stream.write("ready")
json.loads(sys.stdin.buffer.readline().decode("utf-8"))
while True:
    time.sleep(1.0)
"""
        monkeypatch.setattr(artifact_module, "_HASH_WORKER_SOURCE", slow_worker)
        records = artifact_records(_plan(model, digest), "policy")
        grant = ScopedArtifactReadGrant(records, _Token(), "policy")
        resolve_task = asyncio.create_task(grant.resolve("model"))

        ready_deadline = time.monotonic() + 2.0
        while not marker.exists() and time.monotonic() < ready_deadline:
            await asyncio.sleep(0.01)
        assert marker.exists(), "slow hash worker did not start"
        with grant._lock:
            process = next(job.process for job in grant._jobs.values())
        assert process is not None and process.returncode is None

        resolve_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await resolve_task

        assert process.returncode is not None
        with grant._lock:
            assert grant._jobs == {}

    asyncio.run(scenario())


def test_slow_cancellation_cleanup_remains_tracked_until_worker_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        model = tmp_path / "model.onnx"
        model.write_bytes(b"tracked-model")
        digest = hashlib.sha256(model.read_bytes()).hexdigest()
        marker = tmp_path / "tracked-worker-ready"
        slow_worker = f"""
import json
import signal
import sys
import time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open({str(marker)!r}, "w", encoding="utf-8") as marker_stream:
    marker_stream.write("ready")
json.loads(sys.stdin.buffer.readline().decode("utf-8"))
while True:
    time.sleep(1.0)
"""
        release_cleanup = asyncio.Event()

        async def delayed_stop(process: asyncio.subprocess.Process, deadline: float) -> None:
            del deadline
            artifact_module._kill_now(process)
            await release_cleanup.wait()
            await process.wait()

        monkeypatch.setattr(artifact_module, "_HASH_WORKER_SOURCE", slow_worker)
        monkeypatch.setattr(artifact_module, "_HASH_CANCEL_TIMEOUT_SECONDS", 0.02)
        monkeypatch.setattr(artifact_module, "_stop_process", delayed_stop)
        records = artifact_records(_plan(model, digest), "policy")
        grant = ScopedArtifactReadGrant(records, _Token(), "policy")
        resolve_task = asyncio.create_task(grant.resolve("model"))

        ready_deadline = time.monotonic() + 2.0
        while not marker.exists() and time.monotonic() < ready_deadline:
            await asyncio.sleep(0.01)
        assert marker.exists(), "slow hash worker did not start"
        with grant._lock:
            job_key, job = next(iter(grant._jobs.items()))
            process = job.process
            hash_task = job.task
        assert process is not None and hash_task is not None

        resolve_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await resolve_task
        with grant._lock:
            assert grant._jobs[job_key] is job

        release_cleanup.set()
        await asyncio.gather(hash_task, return_exceptions=True)
        await asyncio.sleep(0)

        assert process.returncode is not None
        with grant._lock:
            assert grant._jobs == {}

    asyncio.run(scenario())
