from __future__ import annotations

import errno
import os
import threading
from pathlib import Path

import pytest
from test_run_output import _output, _sealed_output, _write_and_close

from fastsim.api.output import RunOutputError


def test_abort_retry_finishes_staging_cleanup_after_unlink_failure(tmp_path: Path, monkeypatch) -> None:
    payload = b"abort-retry-payload"
    policy, manager, _, _, transaction, _ = _sealed_output(tmp_path, payload)
    part_path = tmp_path / transaction._part_name
    original_unlink = os.unlink
    failed = False

    def unlink(path, *args, **kwargs) -> None:
        nonlocal failed
        if path == transaction._part_name and not failed:
            failed = True
            raise OSError(errno.EIO, "injected transient unlink failure")
        original_unlink(path, *args, **kwargs)

    try:
        monkeypatch.setattr(os, "unlink", unlink)
        with pytest.raises(RunOutputError) as error:
            transaction.abort("TEST_ABORT")
        assert error.value.code == "OUTPUT_ABORT_FAILED"
        assert part_path.exists()
        receipt = transaction.abort("TEST_ABORT")
        assert receipt.bytes_written == len(payload)
        assert not receipt.preserved_incomplete
        assert not part_path.exists(), "successful abort retry left its private staging file behind"
        assert manager._reserved_bytes == 0
        assert transaction.abort("TEST_ABORT") == receipt
    finally:
        manager.close()
        policy.close()


@pytest.mark.parametrize(
    "preserve,stage",
    [
        (False, "unlink"),
        (False, "fsync_after_unlink"),
        (True, "unlink"),
        (True, "fsync_before_link"),
        (True, "link"),
        (True, "fsync_after_link"),
        (True, "fsync_after_unlink"),
    ],
)
def test_abort_retry_preserves_namespace_and_quota_progress(
    tmp_path: Path,
    monkeypatch,
    preserve: bool,
    stage: str,
) -> None:
    payload = b"bounded-incomplete-evidence"
    policy, manager, _, grant = _output(
        tmp_path,
        preserve_incomplete=preserve,
        max_total_bytes=len(payload),
        max_primary_bytes=len(payload),
        max_derived_bytes=len(payload),
    )
    transaction = grant.begin_primary("retry.fsr", "fastsim-recording/1", "primary")
    lease = transaction.open_stream()
    errors: list[BaseException] = []
    writer = threading.Thread(target=_write_and_close, args=(lease, payload, errors))
    writer.start()
    writer.join(2)
    assert not writer.is_alive() and not errors
    transaction.seal(lease)
    parent_fd = transaction._parent_fd
    original_unlink, original_fsync, original_link = os.unlink, os.fsync, os.link
    failed = False
    removed = False
    unlinks = links = releases = 0
    original_release = type(manager)._release

    def fail_once(current_stage: str) -> None:
        nonlocal failed
        if stage == current_stage and not failed:
            failed = True
            raise OSError(errno.EIO, f"injected {stage} failure")

    def unlink(path, *args, **kwargs) -> None:
        nonlocal removed, unlinks
        if path == transaction._part_name:
            fail_once("unlink")
            original_unlink(path, *args, **kwargs)
            removed = True
            unlinks += 1
        else:
            original_unlink(path, *args, **kwargs)

    def fsync(fd: int) -> None:
        if fd == parent_fd:
            fail_once("fsync_after_unlink" if removed else "fsync_after_link" if links else "fsync_before_link")
        original_fsync(fd)

    def link(path, *args, **kwargs) -> None:
        nonlocal links
        if path == transaction._part_name:
            fail_once("link")
        original_link(path, *args, **kwargs)
        links += 1

    def release(owner, amount: int) -> None:
        nonlocal releases
        original_release(owner, amount)
        if owner is manager:
            releases += 1

    try:
        monkeypatch.setattr(os, "unlink", unlink)
        monkeypatch.setattr(os, "fsync", fsync)
        monkeypatch.setattr(os, "link", link)
        monkeypatch.setattr(type(manager), "_release", release)
        with pytest.raises(RunOutputError) as error:
            transaction.abort("TEST_ABORT")
        assert error.value.code == "OUTPUT_ABORT_FAILED" and failed
        assert transaction._abort_receipt is None
        receipt = transaction.abort("TEST_ABORT")
        assert transaction.abort("TEST_ABORT") is receipt
        assert unlinks == 1
        assert links == int(preserve)
        assert releases == int(not preserve)
        assert manager._reserved_bytes == (len(payload) if preserve else 0)
        assert receipt.preserved_incomplete is preserve
        if preserve:
            assert receipt.incomplete_logical_name is not None
            assert (tmp_path / receipt.incomplete_logical_name).read_bytes() == payload
        else:
            assert not list(tmp_path.iterdir())
            manager._reserve(len(payload))
            manager._release(len(payload))
    finally:
        manager.close()
        policy.close()
