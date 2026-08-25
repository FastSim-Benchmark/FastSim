from __future__ import annotations

import asyncio
import os
import pickle
import threading
import time
from pathlib import Path

import pytest

import fastsim.application.output as output_module
from fastsim.api.output import RunOutputError, RunOutputPolicy
from fastsim.application.output import RunOutputManager
from fastsim.plugins.errors import PluginServiceRevokedError


class _Token:
    def __init__(self, instance: str = "record") -> None:
        self.instance = instance
        self.active = True
        self.reason = "revoked"

    def require_active(self, service_id: str) -> None:
        if not self.active:
            raise self.revoked_error(service_id)

    def revoked_error(self, service_id: str) -> PluginServiceRevokedError:
        return PluginServiceRevokedError(service_id=service_id, instance=self.instance, reason=self.reason)


def _output(tmp_path: Path, **policy_options):
    policy = RunOutputPolicy(tmp_path, **policy_options)
    manager = RunOutputManager(policy, run_id="run-1", run_name="output-test")
    token = _Token()
    grant = manager.scoped_grant("record", token)
    return policy, manager, token, grant


def _write_and_close(lease, payload: bytes, errors: list[BaseException] | None = None) -> None:
    try:
        lease.handoff_to_worker(threading.get_ident())
        assert lease.write(memoryview(payload)) == len(payload)
        lease.close()
    except BaseException as error:
        if errors is None:
            raise
        errors.append(error)


def test_successful_primary_transaction_publishes_exact_bytes(tmp_path: Path) -> None:
    policy, manager, _, grant = _output(tmp_path)
    # Parent traversal is intentionally existing-only.
    (tmp_path / "records").mkdir(mode=0o700)
    transaction = grant.begin_primary("records/demo.fsr", "fastsim-recording/1", "primary-1")
    lease = transaction.open_stream()
    worker = threading.Thread(target=_write_and_close, args=(lease, b"FSR payload"))
    worker.start()
    worker.join(2.0)
    assert not worker.is_alive()
    transaction.seal(lease)
    receipt = transaction.commit()

    assert (tmp_path / "records" / "demo.fsr").read_bytes() == b"FSR payload"
    assert receipt.logical_name == "records/demo.fsr"
    assert receipt.bytes_written == len(b"FSR payload")
    assert not tuple((tmp_path / "records").glob("*.part"))
    manager.close()
    policy.close()


@pytest.mark.parametrize(
    "logical_name",
    (
        "../escape.fsr",
        "a/../escape.fsr",
        "a/./escape.fsr",
        "/absolute.fsr",
        "a\\escape.fsr",
        "a//escape.fsr",
        "bad\x00name.fsr",
        "wrong.bin",
    ),
)
def test_logical_name_rejects_traversal_absolute_backslash_nul_and_bad_suffix(
    tmp_path: Path,
    logical_name: str,
) -> None:
    policy, manager, _, grant = _output(tmp_path)
    with pytest.raises(RunOutputError, match="logical output name"):
        grant.begin_primary(logical_name, "fastsim-recording/1", "primary-1")
    manager.close()
    policy.close()


def test_parent_and_final_symlinks_are_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "parent-link").symlink_to(outside, target_is_directory=True)
    (tmp_path / "final-link.fsr").symlink_to(outside / "target")
    policy, manager, _, grant = _output(tmp_path)

    with pytest.raises(RunOutputError, match="parent"):
        grant.begin_primary("parent-link/result.fsr", "fastsim-recording/1", "parent-link")
    with pytest.raises(RunOutputError, match="already exists"):
        grant.begin_primary("final-link.fsr", "fastsim-recording/1", "final-link")
    manager.close()
    policy.close()


def test_write_rejects_primary_and_total_byte_cap_before_writing(tmp_path: Path) -> None:
    policy, manager, _, grant = _output(
        tmp_path,
        max_primary_bytes=4,
        max_derived_bytes=4,
        max_total_bytes=4,
    )
    transaction = grant.begin_primary("cap.fsr", "fastsim-recording/1", "cap")
    lease = transaction.open_stream()
    errors: list[BaseException] = []
    worker = threading.Thread(target=_write_and_close, args=(lease, b"12345", errors))
    worker.start()
    worker.join(2.0)
    assert len(errors) == 1
    assert isinstance(errors[0], RunOutputError)
    assert errors[0].code == "OUTPUT_PRIMARY_BYTE_CAP"
    transaction.abort("BYTE_CAP_TEST")
    assert not (tmp_path / "cap.fsr").exists()
    manager.close()
    policy.close()


def test_lease_handoff_and_worker_thread_are_exact(tmp_path: Path) -> None:
    policy, manager, _, grant = _output(tmp_path)
    transaction = grant.begin_primary("thread.fsr", "fastsim-recording/1", "thread")
    lease = transaction.open_stream()
    with pytest.raises(RunOutputError, match="dedicated worker"):
        lease.handoff_to_worker(threading.get_ident())

    ready = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    def owner() -> None:
        try:
            lease.handoff_to_worker(threading.get_ident())
            ready.set()
            release.wait(2.0)
            lease.close()
        except BaseException as error:
            errors.append(error)

    worker = threading.Thread(target=owner)
    worker.start()
    assert ready.wait(1.0)
    with pytest.raises(RunOutputError, match="worker thread"):
        lease.write(memoryview(b"wrong thread"))
    release.set()
    worker.join(2.0)
    assert errors == []
    transaction.abort("THREAD_TEST")
    manager.close()
    policy.close()


def test_capabilities_are_not_picklable(tmp_path: Path) -> None:
    policy, manager, _, grant = _output(tmp_path)
    transaction = grant.begin_primary("pickle.fsr", "fastsim-recording/1", "pickle")
    lease = transaction.open_stream()
    for value in (policy, manager, grant, transaction, lease):
        with pytest.raises(TypeError, match="cannot be pickled"):
            pickle.dumps(value)
    transaction.abort("PICKLE_TEST")
    manager.close()
    policy.close()


def test_begin_primary_is_idempotent_but_conflicting_retries_fail(tmp_path: Path) -> None:
    policy, manager, _, grant = _output(tmp_path)
    first = grant.begin_primary("idempotent.fsr", "fastsim-recording/1", "same-key")
    assert grant.begin_primary("idempotent.fsr", "fastsim-recording/1", "same-key") is first
    with pytest.raises(RunOutputError) as changed_arguments:
        grant.begin_primary("changed.fsr", "fastsim-recording/1", "same-key")
    assert changed_arguments.value.code == "OUTPUT_IDEMPOTENCY_CONFLICT"
    with pytest.raises(RunOutputError) as second_primary:
        grant.begin_primary("second.fsr", "fastsim-recording/1", "different-key")
    assert second_primary.value.code == "OUTPUT_PRIMARY_ALREADY_BEGUN"
    first.abort("IDEMPOTENCY_TEST")
    manager.close()
    policy.close()


def test_existing_and_racing_final_never_get_overwritten(tmp_path: Path) -> None:
    (tmp_path / "existing.fsr").write_bytes(b"existing")
    policy, manager, _, grant = _output(tmp_path)
    with pytest.raises(RunOutputError) as existing:
        grant.begin_primary("existing.fsr", "fastsim-recording/1", "existing")
    assert existing.value.code == "OUTPUT_FINAL_EXISTS"
    assert (tmp_path / "existing.fsr").read_bytes() == b"existing"

    transaction = grant.begin_primary("race.fsr", "fastsim-recording/1", "race")
    lease = transaction.open_stream()
    worker = threading.Thread(target=_write_and_close, args=(lease, b"ours"))
    worker.start()
    worker.join(2.0)
    transaction.seal(lease)
    (tmp_path / "race.fsr").write_bytes(b"competitor")
    with pytest.raises(RunOutputError) as raced:
        transaction.commit()
    assert raced.value.code == "OUTPUT_FINAL_EXISTS"
    assert (tmp_path / "race.fsr").read_bytes() == b"competitor"
    manager.close()
    policy.close()


def test_commit_durability_order_is_fdatasync_dirsync_link_dirsync_unlink_dirsync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy, manager, _, grant = _output(tmp_path)
    transaction = grant.begin_primary("order.fsr", "fastsim-recording/1", "order")
    lease = transaction.open_stream()
    worker = threading.Thread(target=_write_and_close, args=(lease, b"ordered"))
    worker.start()
    worker.join(2.0)
    transaction.seal(lease)

    trace: list[str] = []
    fdatasync, fsync, link, unlink = os.fdatasync, os.fsync, os.link, os.unlink

    def traced_fdatasync(fd):
        trace.append("fdatasync")
        return fdatasync(fd)

    def traced_fsync(fd):
        trace.append("fsync")
        return fsync(fd)

    def traced_link(*args, **kwargs):
        trace.append("link")
        return link(*args, **kwargs)

    def traced_unlink(*args, **kwargs):
        trace.append("unlink")
        return unlink(*args, **kwargs)

    monkeypatch.setattr(output_module.os, "fdatasync", traced_fdatasync)
    monkeypatch.setattr(output_module.os, "fsync", traced_fsync)
    monkeypatch.setattr(output_module.os, "link", traced_link)
    monkeypatch.setattr(output_module.os, "unlink", traced_unlink)
    transaction.commit()
    assert trace == ["fdatasync", "fsync", "link", "fsync", "unlink", "fsync"]
    manager.close()
    policy.close()


def test_abort_can_preserve_bounded_incomplete_evidence(tmp_path: Path) -> None:
    policy, manager, _, grant = _output(tmp_path, preserve_incomplete=True)
    transaction = grant.begin_primary("failed.fsr", "fastsim-recording/1", "failed")
    lease = transaction.open_stream()
    worker = threading.Thread(target=_write_and_close, args=(lease, b"partial"))
    worker.start()
    worker.join(2.0)
    receipt = transaction.abort("INJECTED_FAILURE")
    assert receipt.preserved_incomplete
    assert receipt.incomplete_logical_name is not None
    assert (tmp_path / receipt.incomplete_logical_name).read_bytes() == b"partial"
    assert not tuple(tmp_path.glob("*.part"))
    manager.close()
    policy.close()


def test_revocation_force_closes_lease_and_removes_staging(tmp_path: Path) -> None:
    policy, manager, token, grant = _output(tmp_path)
    transaction = grant.begin_primary("revoked.fsr", "fastsim-recording/1", "revoked")
    lease = transaction.open_stream()
    token.active = False
    token.reason = "test revoke"
    asyncio.run(grant._revoke(time.monotonic() + 1.0))
    assert lease.closed
    assert not tuple(tmp_path.glob("*.part"))
    with pytest.raises(PluginServiceRevokedError, match="test revoke"):
        grant.begin_primary("later.fsr", "fastsim-recording/1", "later")
    manager.close()
    policy.close()
