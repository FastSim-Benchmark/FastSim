from __future__ import annotations

import asyncio
import hashlib
import os
import pickle
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

import fastsim.application.output as output_module
from fastsim.api.output import (
    RunOutputCommitReceipt,
    RunOutputError,
    RunOutputPolicy,
    RunOutputValidationReceipt,
)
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


def _readback_validate_and_confirm(transaction, expected: bytes):
    lease = transaction.open_readback()
    receipts: list[RunOutputValidationReceipt] = []
    errors: list[BaseException] = []

    def validate() -> None:
        try:
            lease.handoff_to_worker(threading.get_ident())
            assert lease.size_bytes == len(expected)
            digest = hashlib.sha256() if transaction.integrity == "sha256" else None
            validated = 0
            buffer = bytearray(3)
            while True:
                count = lease.readinto(memoryview(buffer))
                if count == 0:
                    break
                if digest is not None:
                    digest.update(buffer[:count])
                validated += count
            assert lease.tell() == len(expected)
            assert lease.seek(0) == 0
            assert lease.tell() == 0
            lease.close()
            receipts.append(
                RunOutputValidationReceipt(
                    validator_schema="test-validator/1",
                    validation_profile=(
                        "full-file-and-inventory" if transaction.integrity == "sha256" else "structural-container"
                    ),
                    integrity=transaction.integrity,
                    validated_bytes=validated,
                    content_sha256=None if digest is None else digest.hexdigest(),
                    footer_identity="test-footer-v1",
                )
            )
        except BaseException as error:
            errors.append(error)

    worker = threading.Thread(target=validate, name="record-validator")
    worker.start()
    worker.join(2.0)
    assert not worker.is_alive()
    assert errors == []
    assert len(receipts) == 1
    transaction.confirm_validation(lease, receipts[0])
    return lease, receipts[0]


def _sealed_output(
    tmp_path: Path,
    payload: bytes,
    *,
    logical_name: str = "sealed.fsr",
    integrity: str = "structural",
):
    policy, manager, token, grant = _output(tmp_path, integrity=integrity)
    transaction = grant.begin_primary(logical_name, "fastsim-recording/1", "sealed-primary")
    writer = transaction.open_stream()
    errors: list[BaseException] = []
    worker = threading.Thread(target=_write_and_close, args=(writer, payload, errors))
    worker.start()
    worker.join(2.0)
    assert not worker.is_alive()
    assert errors == []
    transaction.seal(writer)
    return policy, manager, token, grant, transaction, writer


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
    _readback_validate_and_confirm(transaction, b"FSR payload")
    receipt = transaction.commit()

    assert (tmp_path / "records" / "demo.fsr").read_bytes() == b"FSR payload"
    assert receipt.logical_name == "records/demo.fsr"
    assert receipt.bytes_written == len(b"FSR payload")
    assert receipt.integrity == "structural"
    assert receipt.sha256 is None
    assert receipt.schema == "fastsim-run-output-commit/2"
    assert not tuple((tmp_path / "records").glob("*.part"))
    manager.close()
    policy.close()


def _freeze_output_time(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> list[object]:
    calls: list[object] = []

    class FrozenDatetime:
        @staticmethod
        def now(tz):
            calls.append(tz)
            return moment.astimezone(tz)

    monkeypatch.setattr(output_module, "datetime", FrozenDatetime)
    return calls


def test_auto_name_uses_recording_start_in_beijing_and_stays_fixed_through_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Manager creation must not choose the recording timestamp.
    calls = _freeze_output_time(monkeypatch, datetime(2026, 9, 11, 15, 59, 59, 999999, tzinfo=UTC))
    policy, manager, _, grant = _output(tmp_path)
    assert calls == []
    calls = _freeze_output_time(monkeypatch, datetime(2026, 9, 11, 16, 0, 0, 123999, tzinfo=UTC))
    transaction = grant.begin_primary("auto", "fastsim-recording/1", "primary")
    assert transaction.logical_name == "20260912_000000_123.fsr"
    assert len(calls) == 1
    calls = _freeze_output_time(monkeypatch, datetime(2026, 9, 12, 9, 30, 0, tzinfo=UTC))
    assert grant.begin_primary("auto", "fastsim-recording/1", "primary") is transaction
    assert calls == []
    assert list(tmp_path.glob("*.fsr")) == []
    lease = transaction.open_stream()
    worker = threading.Thread(target=_write_and_close, args=(lease, b"FSR payload"))
    worker.start()
    worker.join(2.0)
    assert not worker.is_alive()
    transaction.seal(lease)
    _readback_validate_and_confirm(transaction, b"FSR payload")
    receipt = transaction.commit()
    assert transaction.commit() is receipt
    assert grant.begin_primary("auto", "fastsim-recording/1", "primary") is transaction
    assert receipt.logical_name == "20260912_000000_123.fsr"
    assert (tmp_path / receipt.logical_name).read_bytes() == b"FSR payload"
    assert sorted(path.name for path in tmp_path.iterdir()) == [receipt.logical_name]
    assert calls == []
    manager.close()
    policy.close()


def test_auto_name_allocates_millisecond_collisions_across_managers_and_instances(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_output_time(monkeypatch, datetime(2026, 9, 11, 1, 2, 3, 4000, tzinfo=UTC))
    stem = "20260911_090203_004"
    (tmp_path / f"{stem}.fsr").write_bytes(b"existing recording")
    # Even a dangling symlink counts as an occupied final filename.
    (tmp_path / f"{stem}_01.fsr").symlink_to("absent")
    policy, manager, token, grant = _output(tmp_path)
    second_policy, second_manager, _, second_grant = _output(tmp_path)
    try:
        first = grant.begin_primary("auto", "fastsim-recording/1", "primary")
        second = second_grant.begin_primary("auto", "fastsim-recording/1", "primary")
        third = manager.scoped_grant("record-other", token).begin_primary(
            "auto",
            "fastsim-recording/1",
            "primary",
        )
        assert [first.logical_name, second.logical_name, third.logical_name] == [
            f"{stem}_02.fsr",
            f"{stem}_03.fsr",
            f"{stem}_04.fsr",
        ]
        assert grant.begin_primary("auto", "fastsim-recording/1", "primary") is first
        assert len(list(tmp_path.glob(".*.reserved"))) == 3
        first.abort()
        assert len(list(tmp_path.glob(".*.reserved"))) == 2
        assert (tmp_path / f"{stem}.fsr").read_bytes() == b"existing recording"
    finally:
        manager.close()
        second_manager.close()
        policy.close()
        second_policy.close()
    assert list(tmp_path.glob(".*.reserved")) == []


def test_auto_name_exclusive_reservation_resolves_concurrent_managers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_output_time(monkeypatch, datetime(2026, 9, 11, tzinfo=UTC))
    # Keep every reservation alive until all contenders have selected a name.
    barrier = threading.Barrier(8)
    names: list[str] = []
    errors: list[BaseException] = []

    def record() -> None:
        policy, manager, _, grant = _output(tmp_path)
        try:
            barrier.wait(timeout=5)
            names.append(grant.begin_primary("auto", "fastsim-recording/1", "primary").logical_name)
            barrier.wait(timeout=5)
        except BaseException as error:
            errors.append(error)
        finally:
            manager.close()
            policy.close()

    workers = [threading.Thread(target=record) for _ in range(8)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(10)
        assert not worker.is_alive()
    assert errors == []
    assert sorted(names) == ["20260911_080000_000.fsr"] + [
        f"20260911_080000_000_{index:02d}.fsr" for index in range(1, 8)
    ]
    assert list(tmp_path.iterdir()) == []


def test_auto_reservation_cleanup_preserves_replaced_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_output_time(monkeypatch, datetime(2026, 9, 11, tzinfo=UTC))
    policy, manager, _, grant = _output(tmp_path)
    try:
        transaction = grant.begin_primary("auto", "fastsim-recording/1", "primary")
        reservation = tmp_path / f".{transaction.logical_name}.reserved"
        # Keep the original inode alive so the replacement cannot reuse it.
        reservation.rename(tmp_path / "original-reservation")
        reservation.write_bytes(b"belongs to another caller")
        transaction.abort()
        assert reservation.read_bytes() == b"belongs to another caller"
    finally:
        manager.close()
        policy.close()


def test_explicit_output_name_does_not_read_clock_or_acquire_auto_reservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _freeze_output_time(monkeypatch, datetime(2026, 9, 11, tzinfo=UTC))
    policy, manager, _, grant, transaction, _ = _sealed_output(
        tmp_path,
        b"manual recording",
        logical_name="user-chosen.fsr",
    )
    try:
        assert calls == []
        assert list(tmp_path.glob(".*.reserved")) == []
        assert grant.begin_primary("user-chosen.fsr", "fastsim-recording/1", "sealed-primary") is transaction
        with pytest.raises(RunOutputError) as error:
            grant.begin_primary("auto", "fastsim-recording/1", "sealed-primary")
        assert error.value.code == "OUTPUT_IDEMPOTENCY_CONFLICT"
        _readback_validate_and_confirm(transaction, b"manual recording")
        assert transaction.commit().logical_name == "user-chosen.fsr"
        assert (tmp_path / "user-chosen.fsr").read_bytes() == b"manual recording"
    finally:
        manager.close()
        policy.close()


def test_auto_reservation_is_removed_when_transaction_construction_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy, manager, _, grant = _output(tmp_path)

    def fail_construction(**kwargs):
        raise RuntimeError("transaction construction failed")

    monkeypatch.setattr(output_module, "_PrimaryTransaction", fail_construction)
    try:
        with pytest.raises(RuntimeError, match="transaction construction failed"):
            grant.begin_primary("auto", "fastsim-recording/1", "primary")
        assert list(tmp_path.iterdir()) == []
    finally:
        manager.close()
        policy.close()


def test_auto_reservation_abort_cleanup_retries_without_leaking_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy, manager, _, grant = _output(tmp_path)
    transaction = grant.begin_primary("auto", "fastsim-recording/1", "primary")
    reservation = f".{transaction.logical_name}.reserved"
    original_unlink = os.unlink
    failures = 0

    def fail_once(path, *, dir_fd=None):
        nonlocal failures
        if path == reservation and failures == 0:
            failures += 1
            raise OSError("temporary reservation cleanup failure")
        return original_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(output_module.os, "unlink", fail_once)
    try:
        with pytest.raises(RunOutputError) as error:
            transaction.abort()
        assert error.value.code == "OUTPUT_ABORT_FAILED"
        assert (tmp_path / reservation).exists()
        transaction.abort()
        assert list(tmp_path.iterdir()) == []
    finally:
        manager.close()
        policy.close()


def test_auto_commit_collision_preserves_existing_file_and_removes_reservation(tmp_path: Path) -> None:
    policy, manager, _, _, transaction, _ = _sealed_output(tmp_path, b"recording", logical_name="auto")
    try:
        _readback_validate_and_confirm(transaction, b"recording")
        (tmp_path / transaction.logical_name).write_bytes(b"external file")
        with pytest.raises(RunOutputError) as error:
            transaction.commit()
        assert error.value.code == "OUTPUT_FINAL_EXISTS"
        assert (tmp_path / transaction.logical_name).read_bytes() == b"external file"
        assert sorted(path.name for path in tmp_path.iterdir()) == [transaction.logical_name]
    finally:
        manager.close()
        policy.close()


@pytest.mark.parametrize("preserve_incomplete", [False, True])
def test_auto_manager_close_removes_reservation_after_stream_open(tmp_path: Path, preserve_incomplete: bool) -> None:
    policy, manager, _, grant = _output(tmp_path, preserve_incomplete=preserve_incomplete)
    transaction = grant.begin_primary("auto", "fastsim-recording/1", "primary")
    transaction.open_stream()
    manager.close()
    policy.close()
    assert list(tmp_path.glob(".*.reserved")) == []
    assert list(tmp_path.glob("*.fsr")) == []
    assert len(list(tmp_path.glob(".*.incomplete"))) == int(preserve_incomplete)


def test_structural_default_performs_zero_payload_hashes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy, manager, _, grant = _output(tmp_path)
    transaction = grant.begin_primary("zero-hash.fsr", "fastsim-recording/1", "zero-hash")
    assert transaction.integrity == "structural"

    def unexpected_sha256(*args, **kwargs):
        del args, kwargs
        raise AssertionError("structural output must not construct a SHA-256 digest")

    def unexpected_full_file_hash(file_fd: int) -> str:
        del file_fd
        raise AssertionError("structural output must not hash the committed file")

    monkeypatch.setattr(output_module.hashlib, "sha256", unexpected_sha256)
    monkeypatch.setattr(output_module, "_hash_open_file", unexpected_full_file_hash)
    writer = transaction.open_stream()
    worker = threading.Thread(target=_write_and_close, args=(writer, b"structural-payload"))
    worker.start()
    worker.join(2.0)
    assert not worker.is_alive()
    transaction.seal(writer)
    _, validation = _readback_validate_and_confirm(transaction, b"structural-payload")
    receipt = transaction.commit()

    assert validation.integrity == "structural"
    assert validation.content_sha256 is None
    assert validation.schema == "fastsim-run-output-validation/2"
    assert receipt.integrity == "structural"
    assert receipt.sha256 is None
    manager.close()
    policy.close()


def test_explicit_sha256_preserves_end_to_end_digest_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = b"strict-payload"
    policy, manager, _, _, transaction, _ = _sealed_output(tmp_path, payload, integrity="sha256")
    _, validation = _readback_validate_and_confirm(transaction, payload)
    full_file_hashes = 0
    original = output_module._hash_open_file

    def counted_hash(file_fd: int) -> str:
        nonlocal full_file_hashes
        full_file_hashes += 1
        return original(file_fd)

    monkeypatch.setattr(output_module, "_hash_open_file", counted_hash)
    receipt = transaction.commit()
    expected = hashlib.sha256(payload).hexdigest()

    assert full_file_hashes == 1
    assert validation.integrity == "sha256"
    assert validation.content_sha256 == expected
    assert receipt.integrity == "sha256"
    assert receipt.sha256 == expected
    manager.close()
    policy.close()


def test_readback_requires_seal_validation_and_exact_closed_lease(tmp_path: Path) -> None:
    policy, manager, _, grant = _output(tmp_path)
    transaction = grant.begin_primary("order-gate.fsr", "fastsim-recording/1", "order-gate")
    writer = transaction.open_stream()
    errors: list[BaseException] = []
    worker = threading.Thread(target=_write_and_close, args=(writer, b"validated", errors))
    worker.start()
    worker.join(2.0)
    assert errors == []

    with pytest.raises(RunOutputError) as before_seal:
        transaction.open_readback()
    assert before_seal.value.code == "OUTPUT_READBACK_NOT_SEALED"
    with pytest.raises(RunOutputError) as wrong_writer:
        transaction.seal(object())
    assert wrong_writer.value.code == "OUTPUT_LEASE_MISMATCH"
    transaction.seal(writer)
    with pytest.raises(RunOutputError) as before_readback:
        transaction.commit()
    assert before_readback.value.code == "OUTPUT_VALIDATION_REQUIRED"

    readback = transaction.open_readback()
    with pytest.raises(RunOutputError) as duplicate:
        transaction.open_readback()
    assert duplicate.value.code == "OUTPUT_READBACK_ALREADY_OPENED"
    receipt = RunOutputValidationReceipt(
        validator_schema="test-validator/1",
        validation_profile="structural-container",
        integrity="structural",
        validated_bytes=len(b"validated"),
        content_sha256=None,
        footer_identity="footer-v1",
    )
    with pytest.raises(RunOutputError) as still_open:
        transaction.confirm_validation(readback, receipt)
    assert still_open.value.code == "OUTPUT_READBACK_STILL_OPEN"
    with pytest.raises(RunOutputError) as wrong_identity:
        transaction.confirm_validation(object(), receipt)
    assert wrong_identity.value.code == "OUTPUT_READBACK_LEASE_MISMATCH"

    read_errors: list[BaseException] = []

    def close_readback() -> None:
        try:
            readback.handoff_to_worker(threading.get_ident())
            readback.close()
        except BaseException as error:
            read_errors.append(error)

    validator = threading.Thread(target=close_readback)
    validator.start()
    validator.join(2.0)
    assert read_errors == []
    transaction.confirm_validation(readback, receipt)
    transaction.confirm_validation(readback, receipt)
    committed = transaction.commit()
    assert transaction.commit() is committed
    with pytest.raises(RunOutputError) as after_commit:
        transaction.open_readback()
    assert after_commit.value.code == "OUTPUT_READBACK_NOT_SEALED"
    manager.close()
    policy.close()


def test_readback_is_opaque_non_picklable_worker_affine_and_bounded(tmp_path: Path) -> None:
    payload = b"0123456789"
    policy, manager, _, _, transaction, _ = _sealed_output(tmp_path, payload)
    readback = transaction.open_readback()
    assert readback.size_bytes == len(payload)
    for forbidden in ("fileno", "name", "path", "read", "write", "truncate"):
        assert not hasattr(readback, forbidden)
    with pytest.raises(TypeError, match="cannot be pickled"):
        pickle.dumps(readback)
    with pytest.raises(RunOutputError, match="dedicated worker"):
        readback.handoff_to_worker(threading.get_ident())
    with pytest.raises(RunOutputError) as before_handoff:
        readback.readinto(memoryview(bytearray()))
    assert before_handoff.value.code == "OUTPUT_READBACK_NOT_HANDED_OFF"

    ready = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []
    observed: list[bytes] = []

    def validate() -> None:
        try:
            readback.handoff_to_worker(threading.get_ident())
            with pytest.raises(RunOutputError) as duplicate_handoff:
                readback.handoff_to_worker(threading.get_ident())
            assert duplicate_handoff.value.code == "OUTPUT_READBACK_ALREADY_HANDED_OFF"
            first = bytearray(4)
            assert readback.readinto(memoryview(first)) == 4
            assert readback.tell() == 4
            assert readback.seek(-2, os.SEEK_CUR) == 2
            second = bytearray(32)
            assert readback.readinto(memoryview(second)) == 8
            observed.append(bytes(first) + bytes(second[:8]))
            assert readback.readinto(memoryview(bytearray(1))) == 0
            with pytest.raises(RunOutputError) as before_start:
                readback.seek(-1, os.SEEK_SET)
            assert before_start.value.code == "OUTPUT_READBACK_SEEK_BOUNDS"
            with pytest.raises(RunOutputError) as beyond_end:
                readback.seek(1, os.SEEK_END)
            assert beyond_end.value.code == "OUTPUT_READBACK_SEEK_BOUNDS"
            with pytest.raises(ValueError, match="writable"):
                readback.readinto(memoryview(b"readonly"))
            with pytest.raises(ValueError, match="contiguous"):
                readback.readinto(memoryview(bytearray(4))[::2])
            assert readback.seek(0) == 0
            ready.set()
            release.wait(2.0)
            readback.close()
        except BaseException as error:
            errors.append(error)

    validator = threading.Thread(target=validate, name="bounded-validator")
    validator.start()
    assert ready.wait(1.0)
    with pytest.raises(RunOutputError, match="worker thread"):
        readback.tell()
    release.set()
    validator.join(2.0)
    assert errors == []
    assert observed == [b"012323456789"]
    transaction.confirm_validation(
        readback,
        RunOutputValidationReceipt(
            validator_schema="test-validator/1",
            validation_profile="structural-container",
            integrity="structural",
            validated_bytes=len(payload),
            content_sha256=None,
            footer_identity="footer-v1",
        ),
    )
    transaction.abort("BOUNDED_READ_TEST")
    manager.close()
    policy.close()


@pytest.mark.parametrize("mismatch", ["bytes", "digest"])
def test_validation_receipt_must_match_sealed_bytes(
    tmp_path: Path,
    mismatch: str,
) -> None:
    payload = b"receipt-check"
    policy, manager, _, _, transaction, _ = _sealed_output(tmp_path, payload, integrity="sha256")
    readback = transaction.open_readback()

    def close_readback() -> None:
        readback.handoff_to_worker(threading.get_ident())
        readback.close()

    worker = threading.Thread(target=close_readback)
    worker.start()
    worker.join(2.0)
    receipt = RunOutputValidationReceipt(
        validator_schema="test-validator/1",
        validation_profile="full-file-and-inventory",
        integrity="sha256",
        validated_bytes=len(payload) + (1 if mismatch == "bytes" else 0),
        content_sha256=("0" * 64 if mismatch == "digest" else hashlib.sha256(payload).hexdigest()),
        footer_identity="footer-v1",
    )
    with pytest.raises(RunOutputError) as rejected:
        transaction.confirm_validation(readback, receipt)
    assert rejected.value.code == (
        "OUTPUT_VALIDATION_SIZE_MISMATCH" if mismatch == "bytes" else "OUTPUT_VALIDATION_DIGEST_MISMATCH"
    )
    with pytest.raises(RunOutputError) as commit_rejected:
        transaction.commit()
    assert commit_rejected.value.code == "OUTPUT_VALIDATION_REQUIRED"
    transaction.abort("RECEIPT_MISMATCH")
    manager.close()
    policy.close()


@pytest.mark.parametrize("mutation", ["size", "inode", "symlink"])
def test_readback_open_fails_closed_when_staging_identity_or_size_changes(
    tmp_path: Path,
    mutation: str,
) -> None:
    payload = b"sealed-staging"
    policy, manager, _, _, transaction, _ = _sealed_output(tmp_path, payload)
    (part_path,) = tuple(tmp_path.glob("*.part"))
    if mutation == "size":
        with part_path.open("ab") as stream:
            stream.write(b"x")
    else:
        part_path.unlink()
        if mutation == "inode":
            part_path.write_bytes(payload)
        else:
            target = tmp_path / "outside"
            target.write_bytes(payload)
            part_path.symlink_to(target)
    with pytest.raises(RunOutputError) as unsafe:
        transaction.open_readback()
    assert unsafe.value.code == "OUTPUT_STAGING_UNSAFE"
    transaction.abort("STAGING_MUTATION")
    manager.close()
    policy.close()


def test_same_size_corruption_after_validation_fails_explicit_sha256_commit_recheck(tmp_path: Path) -> None:
    payload = b"valid-footer-v1"
    policy, manager, _, _, transaction, _ = _sealed_output(tmp_path, payload, integrity="sha256")
    _readback_validate_and_confirm(transaction, payload)
    (part_path,) = tuple(tmp_path.glob("*.part"))
    part_path.write_bytes(b"broken-footer!!")
    assert len(part_path.read_bytes()) == len(payload)
    with pytest.raises(RunOutputError) as corrupted:
        transaction.commit()
    assert corrupted.value.code == "OUTPUT_VALIDATION_DIGEST_MISMATCH"
    assert not (tmp_path / "sealed.fsr").exists()
    manager.close()
    policy.close()


def test_structural_mode_does_not_claim_same_size_post_validation_tamper_detection(tmp_path: Path) -> None:
    payload = b"valid-footer-v1"
    replacement = b"other-footer-v1"
    assert len(replacement) == len(payload)
    policy, manager, _, _, transaction, _ = _sealed_output(tmp_path, payload)
    _readback_validate_and_confirm(transaction, payload)
    (part_path,) = tuple(tmp_path.glob("*.part"))
    part_path.write_bytes(replacement)

    receipt = transaction.commit()

    assert receipt.integrity == "structural"
    assert receipt.sha256 is None
    assert (tmp_path / "sealed.fsr").read_bytes() == replacement
    manager.close()
    policy.close()


def test_structural_validator_rejection_leaves_damaged_container_unpublishable(tmp_path: Path) -> None:
    payload = b"FSR-body-corrupt-footer"
    policy, manager, _, _, transaction, _ = _sealed_output(tmp_path, payload)
    readback = transaction.open_readback()
    validator_errors: list[str] = []

    def reject_corrupt_footer() -> None:
        readback.handoff_to_worker(threading.get_ident())
        buffer = bytearray(readback.size_bytes)
        assert readback.readinto(memoryview(buffer)) == len(buffer)
        if not bytes(buffer).endswith(b"valid-footer"):
            validator_errors.append("footer rejected")
        readback.close()

    worker = threading.Thread(target=reject_corrupt_footer)
    worker.start()
    worker.join(2.0)
    assert validator_errors == ["footer rejected"]
    with pytest.raises(RunOutputError) as unconfirmed:
        transaction.commit()
    assert unconfirmed.value.code == "OUTPUT_VALIDATION_REQUIRED"
    transaction.abort("SEMANTIC_VALIDATION_FAILED")
    assert not (tmp_path / "sealed.fsr").exists()
    manager.close()
    policy.close()


def test_integrity_profiles_require_explicit_digest_combinations(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="must be None"):
        RunOutputValidationReceipt(
            validator_schema="test-validator/1",
            validation_profile="structural-container",
            integrity="structural",
            validated_bytes=1,
            content_sha256="0" * 64,
            footer_identity="footer-v1",
        )
    with pytest.raises(TypeError, match="lowercase SHA-256"):
        RunOutputValidationReceipt(
            validator_schema="test-validator/1",
            validation_profile="full-file-and-inventory",
            integrity="sha256",
            validated_bytes=1,
            content_sha256=None,
            footer_identity="footer-v1",
        )
    with pytest.raises(ValueError, match=r"structural.*sha256"):
        RunOutputPolicy(tmp_path, integrity="unknown")
    with pytest.raises(TypeError, match="must be None"):
        RunOutputCommitReceipt(
            run_id="run-1",
            plugin_instance="record",
            transaction_id="tx-1",
            logical_name="record.fsr",
            format="fastsim-recording/1",
            bytes_written=1,
            integrity="structural",
            sha256="",
            committed_monotonic_ns=1,
        )
    with pytest.raises(TypeError, match="lowercase SHA-256"):
        RunOutputCommitReceipt(
            run_id="run-1",
            plugin_instance="record",
            transaction_id="tx-1",
            logical_name="record.fsr",
            format="fastsim-recording/1",
            bytes_written=1,
            integrity="sha256",
            sha256=None,
            committed_monotonic_ns=1,
        )


def test_validation_integrity_must_match_transaction(tmp_path: Path) -> None:
    payload = b"profile-mismatch"
    policy, manager, _, _, transaction, _ = _sealed_output(tmp_path, payload)
    readback = transaction.open_readback()

    def close_readback() -> None:
        readback.handoff_to_worker(threading.get_ident())
        readback.close()

    worker = threading.Thread(target=close_readback)
    worker.start()
    worker.join(2.0)
    receipt = RunOutputValidationReceipt(
        validator_schema="test-validator/1",
        validation_profile="full-file-and-inventory",
        integrity="sha256",
        validated_bytes=len(payload),
        content_sha256=hashlib.sha256(payload).hexdigest(),
        footer_identity="footer-v1",
    )
    with pytest.raises(RunOutputError) as mismatch:
        transaction.confirm_validation(readback, receipt)
    assert mismatch.value.code == "OUTPUT_VALIDATION_INTEGRITY_MISMATCH"
    transaction.abort("INTEGRITY_MISMATCH")
    manager.close()
    policy.close()


def test_abort_rejects_future_readback_and_force_closes_an_open_readback(tmp_path: Path) -> None:
    payload = b"abort-readback"
    policy, manager, _, _, transaction, _ = _sealed_output(tmp_path, payload)
    readback = transaction.open_readback()
    receipt = transaction.abort("READBACK_ABORTED")
    assert receipt.reason_code == "READBACK_ABORTED"
    assert readback.closed
    with pytest.raises(RunOutputError) as after_abort:
        transaction.open_readback()
    assert after_abort.value.code == "OUTPUT_READBACK_NOT_SEALED"
    manager.close()
    policy.close()


def test_readback_revocation_race_obeys_one_bounded_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = b"slow-readback"
    policy, manager, _, grant, transaction, _ = _sealed_output(tmp_path, payload)
    readback = transaction.open_readback()
    entered = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []
    original_readv = output_module.os.readv

    def slow_readv(fd, buffers):
        entered.set()
        release.wait(2.0)
        return original_readv(fd, buffers)

    monkeypatch.setattr(output_module.os, "readv", slow_readv)

    def validate() -> None:
        try:
            readback.handoff_to_worker(threading.get_ident())
            readback.readinto(memoryview(bytearray(len(payload))))
            readback.close()
        except BaseException as error:
            errors.append(error)

    worker = threading.Thread(target=validate, name="slow-validator")
    worker.start()
    assert entered.wait(1.0)
    with pytest.raises(TimeoutError, match="readback lease"):
        asyncio.run(grant._revoke(time.monotonic() + 0.01))
    release.set()
    worker.join(2.0)
    assert not worker.is_alive()
    assert errors == []
    manager.close(deadline=time.monotonic() + 1.0)
    assert not tuple(tmp_path.glob("*.part"))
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
    _readback_validate_and_confirm(transaction, b"ours")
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
    _readback_validate_and_confirm(transaction, b"ordered")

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
