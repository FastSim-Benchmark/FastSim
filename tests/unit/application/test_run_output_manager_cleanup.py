from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest
from test_run_output import _sealed_output


@pytest.mark.parametrize("failure_count", [1, 2])
def test_manager_close_retries_unsettled_transaction_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_count: int,
) -> None:
    policy, manager, _, _, transaction, _ = _sealed_output(tmp_path, b"manager-close-retry")
    original_unlink = os.unlink
    failures = 0

    def unlink(path, *args, **kwargs) -> None:
        nonlocal failures
        if path == transaction._part_name and failures < failure_count:
            failures += 1
            raise OSError(errno.EIO, "injected transaction cleanup error")
        original_unlink(path, *args, **kwargs)

    try:
        monkeypatch.setattr(os, "unlink", unlink)
        for _ in range(failure_count):
            with pytest.raises(ExceptionGroup):
                manager.close()
            assert transaction._abort_receipt is None
        manager.close()
        assert failures == failure_count
        assert transaction._abort_receipt is not None, "close returned without settling its failed transaction"
        assert not list(tmp_path.iterdir())
        assert manager._reserved_bytes == 0
        assert manager._root_fd == -1
        manager.close()
    finally:
        monkeypatch.setattr(os, "unlink", original_unlink)
        transaction._abort_if_open("OUTPUT_MANAGER_CLOSED", deadline=float("inf"))
        manager.close()
        policy.close()
