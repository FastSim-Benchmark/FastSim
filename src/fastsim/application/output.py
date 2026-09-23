"""Secure local-POSIX implementation of the scoped ``run.output@1`` service."""

from __future__ import annotations

import errno
import hashlib
import math
import os
import re
import secrets
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Protocol

from fastsim.api.output import (
    RUN_OUTPUT_SERVICE_ID,
    RunOutputAbortReceipt,
    RunOutputCommitReceipt,
    RunOutputError,
    RunOutputFileLease,
    RunOutputPolicy,
    RunOutputReadbackLease,
    RunOutputValidationReceipt,
)

_FORMAT = "fastsim-recording/1"
_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_REASON_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_IDENTITY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$")
_MAX_LOGICAL_NAME_BYTES = 4096


class _RevocationPort(Protocol):
    def require_active(self, service_id: str) -> None: ...

    def revoked_error(self, service_id: str) -> Exception: ...


class _TransactionState(StrEnum):
    NEW = "new"
    OPEN = "open"
    SEALED = "sealed"
    READBACK_OPEN = "readback_open"
    VALIDATED = "validated"
    COMMITTING = "committing"
    COMMITTED = "committed"
    ABORTING = "aborting"
    ABORTED = "aborted"
    FAILED = "failed"


class RunOutputManager:
    """Application-owned output root and aggregate byte-accounting owner."""

    __slots__ = (
        "_cleanup_complete",
        "_closed",
        "_lock",
        "_policy",
        "_reserved_bytes",
        "_root_fd",
        "_run_id",
        "_run_name",
        "_transactions",
    )

    def __init__(self, policy: RunOutputPolicy, *, run_id: str, run_name: str) -> None:
        if type(policy) is not RunOutputPolicy:
            raise TypeError("RunOutputManager requires an exact RunOutputPolicy")
        _validate_identity(run_id, "run_id")
        if type(run_name) is not str or not run_name:
            raise TypeError("output run_name must be an exact non-empty string")
        self._root_fd = policy._duplicate_root_fd()
        self._policy = policy
        self._run_id = run_id
        self._run_name = run_name
        self._transactions: dict[str, _PrimaryTransaction] = {}
        self._reserved_bytes = 0
        self._closed = False
        self._cleanup_complete = False
        self._lock = threading.RLock()

    @property
    def run_id(self) -> str:
        return self._run_id

    def scoped_grant(self, instance: str, token: _RevocationPort) -> ScopedRunOutputGrant:
        _validate_identity(instance, "plugin instance")
        with self._lock:
            if self._closed:
                raise RunOutputError("OUTPUT_MANAGER_CLOSED", "run output manager is closed")
        return ScopedRunOutputGrant(self, token, instance)

    def begin_primary(
        self,
        *,
        instance: str,
        token: _RevocationPort,
        owner_thread_id: int,
        logical_name: str,
        format: str,
        idempotency_key: str,
    ) -> _PrimaryTransaction:
        token.require_active(RUN_OUTPUT_SERVICE_ID)
        if threading.get_ident() != owner_thread_id:
            raise RunOutputError("OUTPUT_THREAD_AFFINITY", "begin_primary must run on the application thread")
        if format != _FORMAT:
            raise RunOutputError("OUTPUT_FORMAT_UNSUPPORTED", f"run.output v1 requires format {_FORMAT!r}")
        if type(idempotency_key) is not str or _IDEMPOTENCY_KEY.fullmatch(idempotency_key) is None:
            raise RunOutputError(
                "OUTPUT_IDEMPOTENCY_KEY_INVALID",
                "output idempotency_key must be a stable bounded ASCII identifier",
            )
        automatic = logical_name == "auto"
        canonical_name = None if automatic else _validate_logical_name(logical_name, self._policy.allowed_suffixes)
        with self._lock:
            if self._closed:
                raise RunOutputError("OUTPUT_MANAGER_CLOSED", "run output manager is closed")
            current = self._transactions.get(instance)
            if current is not None:
                if current.idempotency_key != idempotency_key:
                    raise RunOutputError(
                        "OUTPUT_PRIMARY_ALREADY_BEGUN",
                        "one primary output transaction already belongs to this plugin instance",
                    )
                if (
                    current._automatic != automatic
                    or (not automatic and current.logical_name != canonical_name)
                    or current.format != format
                ):
                    raise RunOutputError(
                        "OUTPUT_IDEMPOTENCY_CONFLICT",
                        "output idempotency retry changed transaction arguments",
                    )
                return current
            reservation = None
            if automatic:
                # Capture once, when recording opens its transaction, rather than
                # at Run construction, idempotent retry, or final publication.
                started = datetime.now(timezone(timedelta(hours=8)))
                stem = started.strftime("%Y%m%d_%H%M%S_") + f"{started.microsecond // 1000:03d}"
                parent_fd, _ = _open_final_parent(self._root_fd, f"{stem}.fsr")
            else:
                assert canonical_name is not None
                parent_fd, basename = _open_final_parent(self._root_fd, canonical_name)
            try:
                if automatic:
                    basename, reservation = _reserve_auto_name(parent_fd, stem)
                    canonical_name = basename
                assert canonical_name is not None
                _require_final_absent(parent_fd, basename)
                transaction = _PrimaryTransaction(
                    manager=self,
                    policy=self._policy,
                    token=token,
                    owner_thread_id=owner_thread_id,
                    run_id=self._run_id,
                    instance=instance,
                    logical_name=canonical_name,
                    basename=basename,
                    parent_fd=parent_fd,
                    format=format,
                    idempotency_key=idempotency_key,
                    automatic=automatic,
                    reservation=reservation,
                )
            except BaseException:
                try:
                    _remove_name_reservation(parent_fd, reservation)
                finally:
                    os.close(parent_fd)
                raise
            self._transactions[instance] = transaction
            return transaction

    def _reserve(self, amount: int) -> None:
        with self._lock:
            if self._closed:
                raise RunOutputError("OUTPUT_MANAGER_CLOSED", "run output manager is closed")
            if self._reserved_bytes + amount > self._policy.max_total_bytes:
                raise RunOutputError("OUTPUT_TOTAL_BYTE_CAP", "write would exceed the Run total output byte cap")
            self._reserved_bytes += amount

    def _release(self, amount: int) -> None:
        if amount <= 0:
            return
        with self._lock:
            self._reserved_bytes -= amount
            if self._reserved_bytes < 0:  # pragma: no cover - internal invariant defense
                self._reserved_bytes = 0
                raise RuntimeError("run output byte accounting underflow")

    def revoke_instance(self, instance: str, deadline: float) -> None:
        with self._lock:
            transaction = self._transactions.get(instance)
        if transaction is not None:
            transaction._abort_if_open("SERVICE_REVOKED", deadline=deadline)

    def close(self, *, deadline: float = math.inf) -> None:
        if type(deadline) is not float or (not math.isinf(deadline) and not math.isfinite(deadline)):
            raise TypeError("output close deadline must be a finite monotonic float or math.inf")
        with self._lock:
            if self._cleanup_complete:
                return
            # Close admission immediately, but let subsequent close calls retry
            # transactions whose namespace or worker cleanup has not settled.
            self._closed = True
            transactions = tuple(self._transactions.values())
        failures: list[Exception] = []
        for transaction in transactions:
            try:
                transaction._abort_if_open("OUTPUT_MANAGER_CLOSED", deadline=deadline)
            except Exception as error:
                failures.append(error)
        with self._lock:
            root_fd = self._root_fd
            self._root_fd = -1
        if root_fd >= 0:
            os.close(root_fd)
        if failures:
            raise ExceptionGroup("one or more output transactions could not be closed", failures)
        with self._lock:
            self._cleanup_complete = True

    def __reduce__(self):
        raise TypeError("RunOutputManager is a process-local capability and cannot be pickled")

    def __reduce_ex__(self, protocol: int):
        del protocol
        raise TypeError("RunOutputManager is a process-local capability and cannot be pickled")


class ScopedRunOutputGrant:
    """One data-consumer's exact output capability."""

    __slots__ = ("_instance", "_manager", "_owner_thread_id", "_token")

    def __init__(self, manager: RunOutputManager, token: _RevocationPort, instance: str) -> None:
        self._manager: RunOutputManager | None = manager
        self._token = token
        self._instance = instance
        self._owner_thread_id = threading.get_ident()

    @property
    def service_id(self) -> str:
        return RUN_OUTPUT_SERVICE_ID

    def begin_primary(
        self,
        logical_name: str,
        format: str,
        idempotency_key: str,
    ) -> _PrimaryTransaction:
        self._token.require_active(self.service_id)
        manager = self._manager
        if manager is None:
            raise self._token.revoked_error(self.service_id) from None
        return manager.begin_primary(
            instance=self._instance,
            token=self._token,
            owner_thread_id=self._owner_thread_id,
            logical_name=logical_name,
            format=format,
            idempotency_key=idempotency_key,
        )

    async def _revoke(self, deadline: float) -> None:
        manager = self._manager
        self._manager = None
        if manager is not None:
            manager.revoke_instance(self._instance, deadline)

    def __reduce__(self):
        raise TypeError("run.output grants are process-local capabilities and cannot be pickled")

    def __reduce_ex__(self, protocol: int):
        del protocol
        raise TypeError("run.output grants are process-local capabilities and cannot be pickled")


class _PrimaryTransaction:
    __slots__ = (
        "_abort_bytes_released",
        "_abort_incomplete_linked",
        "_abort_receipt",
        "_abort_staging_removed",
        "_automatic",
        "_basename",
        "_commit_receipt",
        "_core_fd",
        "_digest",
        "_integrity",
        "_lease",
        "_lock",
        "_manager",
        "_owner_thread_id",
        "_parent_fd",
        "_part_name",
        "_policy",
        "_published",
        "_readback_lease",
        "_reservation",
        "_staging_identity",
        "_state",
        "_token",
        "_validation_receipt",
        "_written",
        "format",
        "idempotency_key",
        "instance",
        "logical_name",
        "run_id",
        "transaction_id",
    )

    def __init__(
        self,
        *,
        manager: RunOutputManager,
        policy: RunOutputPolicy,
        token: _RevocationPort,
        owner_thread_id: int,
        run_id: str,
        instance: str,
        logical_name: str,
        basename: str,
        parent_fd: int,
        format: str,
        idempotency_key: str,
        automatic: bool,
        reservation: tuple[str, tuple[int, int]] | None,
    ) -> None:
        self._manager = manager
        self._automatic = automatic
        self._reservation = reservation
        self._policy = policy
        self._token = token
        self._owner_thread_id = owner_thread_id
        self.run_id = run_id
        self.instance = instance
        self.logical_name = logical_name
        self._basename = basename
        self._parent_fd = parent_fd
        self.format = format
        self.idempotency_key = idempotency_key
        self._integrity = policy.integrity
        self.transaction_id = secrets.token_hex(16)
        self._part_name = f".{basename}.{self.transaction_id}.part"
        self._core_fd: int | None = None
        self._lease: _RunOutputFileLease | None = None
        self._readback_lease: _RunOutputReadbackLease | None = None
        self._state = _TransactionState.NEW
        self._staging_identity: tuple[int, int] | None = None
        self._written = 0
        self._digest = hashlib.sha256() if self._integrity == "sha256" else None
        self._published = False
        self._commit_receipt: RunOutputCommitReceipt | None = None
        self._abort_receipt: RunOutputAbortReceipt | None = None
        self._abort_bytes_released = False
        self._abort_incomplete_linked = False
        self._abort_staging_removed = False
        self._validation_receipt: RunOutputValidationReceipt | None = None
        self._lock = threading.RLock()

    @property
    def integrity(self) -> str:
        """Integrity work requested for this transaction."""

        return self._integrity

    def open_stream(self) -> _RunOutputFileLease:
        self._require_active_owner()
        with self._lock:
            if self._state is not _TransactionState.NEW:
                raise RunOutputError("OUTPUT_STREAM_ALREADY_OPENED", "primary output stream can be opened exactly once")
            _require_final_absent(self._parent_fd, self._basename)
            flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            try:
                core_fd = os.open(self._part_name, flags, 0o600, dir_fd=self._parent_fd)
            except OSError as error:
                raise RunOutputError(
                    "OUTPUT_STAGING_CREATE_FAILED",
                    "private staging file cannot be created",
                ) from error
            try:
                os.set_inheritable(core_fd, False)
                staging_stat = os.fstat(core_fd)
                if not stat.S_ISREG(staging_stat.st_mode) or staging_stat.st_nlink != 1:
                    raise RunOutputError(
                        "OUTPUT_STAGING_UNSAFE",
                        "private staging inode must be a singly linked regular file",
                    )
                worker_fd = os.dup(core_fd)
                os.set_inheritable(worker_fd, False)
            except BaseException:
                os.close(core_fd)
                with _suppress_os_error():
                    os.unlink(self._part_name, dir_fd=self._parent_fd)
                raise
            lease = _RunOutputFileLease(self, worker_fd, self._token, self._owner_thread_id)
            self._core_fd = core_fd
            self._staging_identity = (staging_stat.st_dev, staging_stat.st_ino)
            self._lease = lease
            self._state = _TransactionState.OPEN
            return lease

    def seal(self, lease: RunOutputFileLease) -> None:
        self._require_active_owner()
        with self._lock:
            if lease is not self._lease:
                raise RunOutputError("OUTPUT_LEASE_MISMATCH", "seal requires this transaction's exact stream lease")
            if self._state is _TransactionState.SEALED:
                return
            if self._state is not _TransactionState.OPEN:
                raise RunOutputError("OUTPUT_TRANSACTION_STATE", "only an open primary transaction can be sealed")
            assert self._lease is not None
            if not self._lease.closed:
                raise RunOutputError("OUTPUT_LEASE_STILL_OPEN", "writer lease must be closed before seal")
            core_fd = self._core_fd
            parent_fd = self._parent_fd
            if core_fd is None or parent_fd < 0:
                raise RunOutputError("OUTPUT_TRANSACTION_STATE", "primary output descriptors are unavailable")
            _require_staging_identity(
                parent_fd,
                self._part_name,
                self._staging_identity,
                expected_links=1,
                expected_size=self._written,
            )
            _require_open_file_identity(
                core_fd,
                self._staging_identity,
                expected_links=1,
                expected_size=self._written,
            )
            self._state = _TransactionState.SEALED

    def open_readback(self) -> _RunOutputReadbackLease:
        self._require_active_owner()
        with self._lock:
            if (
                self._state in {_TransactionState.READBACK_OPEN, _TransactionState.VALIDATED}
                and self._readback_lease is not None
            ):
                raise RunOutputError(
                    "OUTPUT_READBACK_ALREADY_OPENED",
                    "primary output readback can be opened exactly once",
                )
            if self._state is not _TransactionState.SEALED:
                raise RunOutputError(
                    "OUTPUT_READBACK_NOT_SEALED",
                    "readback requires an exact closed writer lease and sealed output",
                )
            if self._readback_lease is not None:  # pragma: no cover - state invariant defense
                raise RuntimeError("sealed transaction retained an unexpected readback lease")
            core_fd = self._core_fd
            parent_fd = self._parent_fd
            if core_fd is None or parent_fd < 0:
                raise RunOutputError("OUTPUT_TRANSACTION_STATE", "primary output descriptors are unavailable")
            _require_staging_identity(
                parent_fd,
                self._part_name,
                self._staging_identity,
                expected_links=1,
                expected_size=self._written,
            )
            _require_open_file_identity(
                core_fd,
                self._staging_identity,
                expected_links=1,
                expected_size=self._written,
            )
            assert self._staging_identity is not None
            worker_fd = os.dup(core_fd)
            try:
                os.set_inheritable(worker_fd, False)
                os.lseek(worker_fd, 0, os.SEEK_SET)
                readback = _RunOutputReadbackLease(
                    self,
                    worker_fd,
                    self._token,
                    self._owner_thread_id,
                    staging_identity=self._staging_identity,
                    size_bytes=self._written,
                )
            except BaseException:
                os.close(worker_fd)
                raise
            self._readback_lease = readback
            self._state = _TransactionState.READBACK_OPEN
            return readback

    def confirm_validation(
        self,
        readback_lease: RunOutputReadbackLease,
        validation_receipt: RunOutputValidationReceipt,
    ) -> None:
        self._require_active_owner()
        if type(validation_receipt) is not RunOutputValidationReceipt:
            raise TypeError("validation_receipt must be an exact RunOutputValidationReceipt")
        with self._lock:
            if readback_lease is not self._readback_lease:
                raise RunOutputError(
                    "OUTPUT_READBACK_LEASE_MISMATCH",
                    "validation confirmation requires this transaction's exact readback lease",
                )
            if self._state is _TransactionState.VALIDATED:
                if validation_receipt != self._validation_receipt:
                    raise RunOutputError(
                        "OUTPUT_IDEMPOTENCY_CONFLICT",
                        "validation confirmation retry changed its receipt",
                    )
                return
            if self._state is not _TransactionState.READBACK_OPEN:
                raise RunOutputError(
                    "OUTPUT_TRANSACTION_STATE",
                    "validation confirmation requires one opened readback lease",
                )
            assert self._readback_lease is not None
            if not self._readback_lease.closed:
                raise RunOutputError(
                    "OUTPUT_READBACK_STILL_OPEN",
                    "readback lease must be closed before validation confirmation",
                )
            if not self._readback_lease._closed_successfully:
                raise RunOutputError(
                    "OUTPUT_READBACK_FORCED_CLOSED",
                    "forced readback closure cannot confirm validation",
                )
            if validation_receipt.validated_bytes != self._written:
                raise RunOutputError(
                    "OUTPUT_VALIDATION_SIZE_MISMATCH",
                    "validation receipt byte count does not match sealed output",
                )
            if validation_receipt.integrity != self._integrity:
                raise RunOutputError(
                    "OUTPUT_VALIDATION_INTEGRITY_MISMATCH",
                    "validation receipt integrity does not match the transaction",
                )
            if self._integrity == "sha256" and (
                self._digest is None or validation_receipt.content_sha256 != self._digest.hexdigest()
            ):
                raise RunOutputError(
                    "OUTPUT_VALIDATION_DIGEST_MISMATCH",
                    "validation receipt digest does not match sealed output",
                )
            core_fd = self._core_fd
            parent_fd = self._parent_fd
            if core_fd is None or parent_fd < 0:
                raise RunOutputError("OUTPUT_TRANSACTION_STATE", "primary output descriptors are unavailable")
            _require_staging_identity(
                parent_fd,
                self._part_name,
                self._staging_identity,
                expected_links=1,
                expected_size=self._written,
            )
            _require_open_file_identity(
                core_fd,
                self._staging_identity,
                expected_links=1,
                expected_size=self._written,
            )
            self._validation_receipt = validation_receipt
            self._state = _TransactionState.VALIDATED

    def commit(self) -> RunOutputCommitReceipt:
        self._require_active_owner()
        with self._lock:
            if self._commit_receipt is not None:
                return self._commit_receipt
            if self._state is not _TransactionState.VALIDATED:
                raise RunOutputError(
                    "OUTPUT_VALIDATION_REQUIRED",
                    "primary output requires exact closed readback validation before commit",
                )
            self._state = _TransactionState.COMMITTING
            core_fd = self._core_fd
            parent_fd = self._parent_fd
            validation_receipt = self._validation_receipt
        if core_fd is None or parent_fd < 0:
            raise RunOutputError("OUTPUT_TRANSACTION_STATE", "primary output descriptors are unavailable")
        if validation_receipt is None:  # pragma: no cover - state invariant defense
            raise RuntimeError("validated output has no retained validation receipt")

        try:
            _require_staging_identity(
                parent_fd,
                self._part_name,
                self._staging_identity,
                expected_links=1,
                expected_size=self._written,
            )
            _require_open_file_identity(
                core_fd,
                self._staging_identity,
                expected_links=1,
                expected_size=self._written,
            )
            actual_digest: str | None = None
            if self._integrity == "sha256":
                actual_digest = _hash_open_file(core_fd)
                if (
                    self._digest is None
                    or actual_digest != validation_receipt.content_sha256
                    or actual_digest != self._digest.hexdigest()
                ):
                    raise RunOutputError(
                        "OUTPUT_VALIDATION_DIGEST_MISMATCH",
                        "staging content changed after validation",
                    )
            _require_staging_identity(
                parent_fd,
                self._part_name,
                self._staging_identity,
                expected_links=1,
                expected_size=self._written,
            )
            _require_open_file_identity(
                core_fd,
                self._staging_identity,
                expected_links=1,
                expected_size=self._written,
            )
            os.fchmod(core_fd, self._policy.file_mode)
            os.fdatasync(core_fd)
            os.close(core_fd)
            with self._lock:
                self._core_fd = None
            os.fsync(parent_fd)
            _require_staging_identity(
                parent_fd,
                self._part_name,
                self._staging_identity,
                expected_links=1,
            )
            os.link(
                self._part_name,
                self._basename,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
                follow_symlinks=False,
            )
            with self._lock:
                self._published = True
            _require_published_identity(
                parent_fd,
                self._part_name,
                self._basename,
                self._staging_identity,
                expected_size=self._written,
            )
            os.fsync(parent_fd)
            os.unlink(self._part_name, dir_fd=parent_fd)
            self._remove_reservation()
            os.fsync(parent_fd)
            os.close(parent_fd)
            with self._lock:
                self._parent_fd = -1
                self._state = _TransactionState.COMMITTED
                receipt = RunOutputCommitReceipt(
                    run_id=self.run_id,
                    plugin_instance=self.instance,
                    transaction_id=self.transaction_id,
                    logical_name=self.logical_name,
                    format=self.format,
                    bytes_written=self._written,
                    integrity=self._integrity,
                    sha256=actual_digest,
                    committed_monotonic_ns=time.monotonic_ns(),
                )
                self._commit_receipt = receipt
                return receipt
        except OSError as error:
            code = "OUTPUT_FINAL_EXISTS" if error.errno == errno.EEXIST else "OUTPUT_COMMIT_FAILED"
            self._cleanup_after_commit_failure()
            raise RunOutputError(code, "primary output could not be published durably") from error
        except BaseException:
            self._cleanup_after_commit_failure()
            raise

    def abort(self, reason_code: str = "PLUGIN_ABORTED") -> RunOutputAbortReceipt:
        self._require_owner()
        self._token.require_active(RUN_OUTPUT_SERVICE_ID)
        return self._abort_from_owner(reason_code, deadline=math.inf)

    def _reserve_write(self, amount: int) -> None:
        with self._lock:
            if self._state is not _TransactionState.OPEN:
                raise RunOutputError("OUTPUT_TRANSACTION_STATE", "writes require one open transaction")
            if self._written + amount > self._policy.max_primary_bytes:
                raise RunOutputError("OUTPUT_PRIMARY_BYTE_CAP", "write would exceed the primary output byte cap")
        self._manager._reserve(amount)
        with self._lock:
            if self._state is not _TransactionState.OPEN:
                self._manager._release(amount)
                raise RunOutputError("OUTPUT_TRANSACTION_STATE", "output transaction stopped accepting writes")

    def _record_written(self, data: memoryview, count: int) -> None:
        with self._lock:
            self._written += count
            if self._digest is not None:
                self._digest.update(data[:count])

    def _release_unwritten(self, amount: int) -> None:
        self._manager._release(amount)

    def _abort_from_owner(self, reason_code: str, *, deadline: float) -> RunOutputAbortReceipt:
        if type(reason_code) is not str or _REASON_CODE.fullmatch(reason_code) is None:
            raise RunOutputError(
                "OUTPUT_ABORT_REASON_INVALID",
                "abort reason_code must be a stable uppercase identifier",
            )
        with self._lock:
            if self._abort_receipt is not None:
                if self._abort_receipt.reason_code != reason_code:
                    raise RunOutputError("OUTPUT_IDEMPOTENCY_CONFLICT", "abort retry changed reason_code")
                return self._abort_receipt
            if self._state is _TransactionState.COMMITTED:
                raise RunOutputError("OUTPUT_ALREADY_COMMITTED", "committed primary output cannot be aborted")
            if self._state is _TransactionState.COMMITTING or self._published:
                raise RunOutputError("OUTPUT_COMMIT_IN_PROGRESS", "published primary output cannot be aborted")
            self._state = _TransactionState.ABORTING
            lease = self._lease
            readback_lease = self._readback_lease
        if lease is not None and not lease._force_close(deadline):
            raise TimeoutError("output writer lease did not close before the revocation deadline")
        if readback_lease is not None and not readback_lease._force_close(deadline):
            raise TimeoutError("output readback lease did not close before the revocation deadline")
        with self._lock:
            core_fd = self._core_fd
            parent_fd = self._parent_fd
            # Closing the inode handle does not settle its directory entry.
            # Keep successful namespace and accounting steps across retries.
            had_staging = self._staging_identity is not None
        incomplete_name = f".{self._basename}.{self.transaction_id}.incomplete"
        try:
            if core_fd is not None:
                if self._policy.preserve_incomplete:
                    os.fdatasync(core_fd)
                os.close(core_fd)
                with self._lock:
                    self._core_fd = None
            if parent_fd >= 0 and had_staging:
                if self._policy.preserve_incomplete:
                    if not self._abort_incomplete_linked:
                        os.fsync(parent_fd)
                        os.link(
                            self._part_name,
                            incomplete_name,
                            src_dir_fd=parent_fd,
                            dst_dir_fd=parent_fd,
                            follow_symlinks=False,
                        )
                        self._abort_incomplete_linked = True
                    os.fsync(parent_fd)
                if not self._abort_staging_removed:
                    os.unlink(self._part_name, dir_fd=parent_fd)
                    self._abort_staging_removed = True
                os.fsync(parent_fd)
                if not self._policy.preserve_incomplete and not self._abort_bytes_released:
                    self._manager._release(self._written)
                    self._abort_bytes_released = True
            if parent_fd >= 0:
                self._remove_reservation()
                os.close(parent_fd)
                with self._lock:
                    self._parent_fd = -1
        except OSError as error:
            with self._lock:
                self._state = _TransactionState.FAILED
            raise RunOutputError("OUTPUT_ABORT_FAILED", "primary staging cleanup failed") from error
        with self._lock:
            self._state = _TransactionState.ABORTED
            receipt = RunOutputAbortReceipt(
                run_id=self.run_id,
                plugin_instance=self.instance,
                transaction_id=self.transaction_id,
                reason_code=reason_code,
                bytes_written=self._written,
                preserved_incomplete=self._abort_incomplete_linked,
                incomplete_logical_name=incomplete_name if self._abort_incomplete_linked else None,
            )
            self._abort_receipt = receipt
            return receipt

    def _abort_if_open(self, reason_code: str, *, deadline: float) -> None:
        with self._lock:
            if self._state in {_TransactionState.COMMITTED, _TransactionState.ABORTED}:
                return
        self._abort_from_owner(reason_code, deadline=deadline)

    def _cleanup_after_commit_failure(self) -> None:
        with self._lock:
            core_fd = self._core_fd
            parent_fd = self._parent_fd
            published = self._published
            self._core_fd = None
            self._state = _TransactionState.FAILED
        if core_fd is not None:
            with _suppress_os_error():
                os.close(core_fd)
        if parent_fd >= 0 and not published:
            with _suppress_os_error():
                os.unlink(self._part_name, dir_fd=parent_fd)
            with _suppress_os_error():
                os.fsync(parent_fd)
            self._manager._release(self._written)
        if parent_fd >= 0:
            with _suppress_os_error():
                self._remove_reservation()
            with _suppress_os_error():
                os.close(parent_fd)
            with self._lock:
                self._parent_fd = -1

    def _remove_reservation(self) -> None:
        _remove_name_reservation(self._parent_fd, self._reservation)
        self._reservation = None

    def _require_owner(self) -> None:
        if threading.get_ident() != self._owner_thread_id:
            raise RunOutputError("OUTPUT_THREAD_AFFINITY", "transaction operation requires the application thread")

    def _require_active_owner(self) -> None:
        self._require_owner()
        self._token.require_active(RUN_OUTPUT_SERVICE_ID)

    def __reduce__(self):
        raise TypeError("run.output transactions are process-local capabilities and cannot be pickled")

    def __reduce_ex__(self, protocol: int):
        del protocol
        raise TypeError("run.output transactions are process-local capabilities and cannot be pickled")


class _RunOutputFileLease:
    __slots__ = (
        "_application_thread_id",
        "_closed",
        "_fd",
        "_forced",
        "_lock",
        "_token",
        "_transaction",
        "_worker_identity",
        "_worker_native_id",
        "_worker_thread",
    )

    def __init__(
        self,
        transaction: _PrimaryTransaction,
        worker_fd: int,
        token: _RevocationPort,
        application_thread_id: int,
    ) -> None:
        self._transaction = transaction
        self._fd = worker_fd
        self._token = token
        self._application_thread_id = application_thread_id
        self._worker_identity: int | None = None
        self._worker_native_id: int | None = None
        self._worker_thread: threading.Thread | None = None
        self._closed = False
        self._forced = False
        self._lock = threading.Lock()

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def bytes_written(self) -> int:
        with self._transaction._lock:
            return self._transaction._written

    def handoff_to_worker(self, worker_identity: int) -> None:
        self._token.require_active(RUN_OUTPUT_SERVICE_ID)
        if type(worker_identity) is not int or worker_identity <= 0:
            raise RunOutputError("OUTPUT_WORKER_IDENTITY_INVALID", "worker identity must be a positive exact integer")
        current = threading.get_ident()
        if worker_identity != current or current == self._application_thread_id:
            raise RunOutputError(
                "OUTPUT_WORKER_IDENTITY_MISMATCH",
                "handoff must be claimed by the dedicated worker thread itself",
            )
        with self._lock:
            if self._closed:
                raise RunOutputError("OUTPUT_LEASE_CLOSED", "output lease is closed")
            if self._worker_identity is not None:
                raise RunOutputError("OUTPUT_LEASE_ALREADY_HANDED_OFF", "output lease handoff is allowed exactly once")
            self._worker_identity = worker_identity
            self._worker_native_id = threading.get_native_id()
            self._worker_thread = threading.current_thread()

    def write(self, data: memoryview) -> int:
        self._token.require_active(RUN_OUTPUT_SERVICE_ID)
        if type(data) is not memoryview:
            raise TypeError("output lease write requires an exact memoryview")
        try:
            if not data.c_contiguous:
                raise ValueError("output lease memoryview must be C-contiguous")
            payload = data.cast("B")
            amount = payload.nbytes
        except (TypeError, ValueError) as error:
            raise ValueError("output lease requires a live contiguous byte-compatible memoryview") from error
        if amount == 0:
            return 0
        with self._lock:
            self._require_worker_locked()
            self._transaction._reserve_write(amount)
            written = 0
            try:
                while written < amount:
                    count = os.write(self._fd, payload[written:])
                    if count <= 0:
                        raise OSError(errno.EIO, "zero-length output write")
                    self._transaction._record_written(payload[written : written + count], count)
                    written += count
            except BaseException:
                self._transaction._release_unwritten(amount - written)
                raise
            return written

    def flush(self) -> None:
        self._token.require_active(RUN_OUTPUT_SERVICE_ID)
        with self._lock:
            self._require_worker_locked()
            os.fdatasync(self._fd)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._token.require_active(RUN_OUTPUT_SERVICE_ID)
            self._require_worker_locked()
            os.close(self._fd)
            self._fd = -1
            self._closed = True

    def _force_close(self, deadline: float) -> bool:
        timeout = None if math.isinf(deadline) else max(0.0, deadline - time.monotonic())
        acquired = self._lock.acquire(timeout=timeout) if timeout is not None else self._lock.acquire()
        if not acquired:
            return False
        try:
            if not self._closed:
                os.close(self._fd)
                self._fd = -1
                self._closed = True
                self._forced = True
            return True
        finally:
            self._lock.release()

    def _require_worker_locked(self) -> None:
        if self._closed:
            raise RunOutputError("OUTPUT_LEASE_CLOSED", "output lease is closed")
        if self._worker_identity is None:
            raise RunOutputError("OUTPUT_LEASE_NOT_HANDED_OFF", "output lease has not been handed to a worker")
        if (
            threading.get_ident() != self._worker_identity
            or threading.get_native_id() != self._worker_native_id
            or threading.current_thread() is not self._worker_thread
        ):
            raise RunOutputError("OUTPUT_WORKER_THREAD_MISMATCH", "output lease operation requires its worker thread")

    def __reduce__(self):
        raise TypeError("run.output file leases are process-local capabilities and cannot be pickled")

    def __reduce_ex__(self, protocol: int):
        del protocol
        raise TypeError("run.output file leases are process-local capabilities and cannot be pickled")


class _RunOutputReadbackLease:
    """Opaque read-only view pinned to one sealed staging inode and size."""

    __slots__ = (
        "_application_thread_id",
        "_closed",
        "_fd",
        "_forced",
        "_identity",
        "_lock",
        "_size_bytes",
        "_token",
        "_transaction",
        "_worker_identity",
        "_worker_native_id",
        "_worker_thread",
    )

    def __init__(
        self,
        transaction: _PrimaryTransaction,
        worker_fd: int,
        token: _RevocationPort,
        application_thread_id: int,
        *,
        staging_identity: tuple[int, int],
        size_bytes: int,
    ) -> None:
        self._transaction = transaction
        self._fd = worker_fd
        self._token = token
        self._application_thread_id = application_thread_id
        self._identity = staging_identity
        self._size_bytes = size_bytes
        self._worker_identity: int | None = None
        self._worker_native_id: int | None = None
        self._worker_thread: threading.Thread | None = None
        self._closed = False
        self._forced = False
        self._lock = threading.Lock()

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def size_bytes(self) -> int:
        return self._size_bytes

    @property
    def _closed_successfully(self) -> bool:
        with self._lock:
            return self._closed and not self._forced

    def handoff_to_worker(self, worker_identity: int) -> None:
        self._token.require_active(RUN_OUTPUT_SERVICE_ID)
        if type(worker_identity) is not int or worker_identity <= 0:
            raise RunOutputError("OUTPUT_WORKER_IDENTITY_INVALID", "worker identity must be a positive exact integer")
        current = threading.get_ident()
        if worker_identity != current or current == self._application_thread_id:
            raise RunOutputError(
                "OUTPUT_WORKER_IDENTITY_MISMATCH",
                "readback handoff must be claimed by the dedicated worker thread itself",
            )
        with self._lock:
            if self._closed:
                raise RunOutputError("OUTPUT_READBACK_CLOSED", "output readback lease is closed")
            if self._worker_identity is not None:
                raise RunOutputError(
                    "OUTPUT_READBACK_ALREADY_HANDED_OFF",
                    "output readback handoff is allowed exactly once",
                )
            self._worker_identity = worker_identity
            self._worker_native_id = threading.get_native_id()
            self._worker_thread = threading.current_thread()

    def readinto(self, buffer: memoryview) -> int:
        self._token.require_active(RUN_OUTPUT_SERVICE_ID)
        if type(buffer) is not memoryview:
            raise TypeError("output readback readinto requires an exact memoryview")
        try:
            if buffer.readonly or not buffer.c_contiguous:
                raise ValueError("output readback buffer must be writable and C-contiguous")
            target = buffer.cast("B")
        except (TypeError, ValueError) as error:
            raise ValueError(
                "output readback requires a live writable contiguous byte-compatible memoryview"
            ) from error
        with self._lock:
            self._require_worker_locked()
            self._require_pinned_locked()
            if target.nbytes == 0:
                return 0
            position = os.lseek(self._fd, 0, os.SEEK_CUR)
            remaining = self._size_bytes - position
            if remaining <= 0:
                return 0
            return os.readv(self._fd, (target[: min(target.nbytes, remaining)],))

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        self._token.require_active(RUN_OUTPUT_SERVICE_ID)
        if type(offset) is not int or type(whence) is not int:
            raise TypeError("output readback seek offset and whence must be exact integers")
        if whence not in {os.SEEK_SET, os.SEEK_CUR, os.SEEK_END}:
            raise ValueError("output readback whence must be SEEK_SET, SEEK_CUR or SEEK_END")
        with self._lock:
            self._require_worker_locked()
            self._require_pinned_locked()
            current = os.lseek(self._fd, 0, os.SEEK_CUR)
            base = 0 if whence == os.SEEK_SET else current if whence == os.SEEK_CUR else self._size_bytes
            target = base + offset
            if target < 0 or target > self._size_bytes:
                raise RunOutputError(
                    "OUTPUT_READBACK_SEEK_BOUNDS",
                    "output readback seek must remain within the sealed byte range",
                )
            return os.lseek(self._fd, target, os.SEEK_SET)

    def tell(self) -> int:
        self._token.require_active(RUN_OUTPUT_SERVICE_ID)
        with self._lock:
            self._require_worker_locked()
            self._require_pinned_locked()
            return os.lseek(self._fd, 0, os.SEEK_CUR)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._token.require_active(RUN_OUTPUT_SERVICE_ID)
            self._require_worker_locked()
            self._require_pinned_locked()
            os.close(self._fd)
            self._fd = -1
            self._closed = True

    def _force_close(self, deadline: float) -> bool:
        timeout = None if math.isinf(deadline) else max(0.0, deadline - time.monotonic())
        acquired = self._lock.acquire(timeout=timeout) if timeout is not None else self._lock.acquire()
        if not acquired:
            return False
        try:
            if not self._closed:
                os.close(self._fd)
                self._fd = -1
                self._closed = True
                self._forced = True
            return True
        finally:
            self._lock.release()

    def _require_worker_locked(self) -> None:
        if self._closed:
            raise RunOutputError("OUTPUT_READBACK_CLOSED", "output readback lease is closed")
        if self._worker_identity is None:
            raise RunOutputError(
                "OUTPUT_READBACK_NOT_HANDED_OFF",
                "output readback lease has not been handed to a worker",
            )
        if (
            threading.get_ident() != self._worker_identity
            or threading.get_native_id() != self._worker_native_id
            or threading.current_thread() is not self._worker_thread
        ):
            raise RunOutputError(
                "OUTPUT_WORKER_THREAD_MISMATCH",
                "output readback operation requires its worker thread",
            )

    def _require_pinned_locked(self) -> None:
        _require_open_file_identity(
            self._fd,
            self._identity,
            expected_links=1,
            expected_size=self._size_bytes,
        )

    def __reduce__(self):
        raise TypeError("run.output readback leases are process-local capabilities and cannot be pickled")

    def __reduce_ex__(self, protocol: int):
        del protocol
        raise TypeError("run.output readback leases are process-local capabilities and cannot be pickled")


class _suppress_os_error:
    def __enter__(self) -> None:
        return None

    def __exit__(self, exception_type: object, exception: object, traceback: object) -> bool:
        del traceback
        return isinstance(exception, OSError)


def _open_final_parent(root_fd: int, logical_name: str) -> tuple[int, str]:
    parts = logical_name.split("/")
    parent_fd = os.dup(root_fd)
    os.set_inheritable(parent_fd, False)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        _require_trusted_directory(parent_fd)
        for segment in parts[:-1]:
            try:
                child_fd = os.open(segment, flags, dir_fd=parent_fd)
            except OSError as error:
                raise RunOutputError(
                    "OUTPUT_PARENT_UNSAFE",
                    "logical output parent is missing, not a directory, or a symlink",
                ) from error
            os.close(parent_fd)
            parent_fd = child_fd
            os.set_inheritable(parent_fd, False)
            _require_trusted_directory(parent_fd)
        return parent_fd, parts[-1]
    except BaseException:
        os.close(parent_fd)
        raise


def _require_final_absent(parent_fd: int, basename: str) -> None:
    try:
        os.stat(basename, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError as error:
        raise RunOutputError(
            "OUTPUT_FINAL_INSPECTION_FAILED",
            "final output name cannot be inspected safely",
        ) from error
    raise RunOutputError("OUTPUT_FINAL_EXISTS", "final output name already exists")


def _require_trusted_directory(directory_fd: int) -> None:
    directory_stat = os.fstat(directory_fd)
    if not stat.S_ISDIR(directory_stat.st_mode) or directory_stat.st_mode & 0o022:
        raise RunOutputError(
            "OUTPUT_PARENT_UNSAFE",
            "trusted output directories must not be group/world writable",
        )


def _require_staging_identity(
    parent_fd: int,
    staging_name: str,
    identity: tuple[int, int] | None,
    *,
    expected_links: int,
    expected_size: int | None = None,
) -> None:
    if identity is None:
        raise RunOutputError("OUTPUT_STAGING_UNSAFE", "private staging identity is unavailable")
    staging_stat = os.stat(staging_name, dir_fd=parent_fd, follow_symlinks=False)
    if (
        not stat.S_ISREG(staging_stat.st_mode)
        or (staging_stat.st_dev, staging_stat.st_ino) != identity
        or staging_stat.st_nlink != expected_links
        or (expected_size is not None and staging_stat.st_size != expected_size)
    ):
        raise RunOutputError("OUTPUT_STAGING_UNSAFE", "private staging inode identity changed")


def _require_open_file_identity(
    file_fd: int,
    identity: tuple[int, int] | None,
    *,
    expected_links: int,
    expected_size: int,
) -> None:
    if identity is None:
        raise RunOutputError("OUTPUT_STAGING_UNSAFE", "private staging identity is unavailable")
    opened_stat = os.fstat(file_fd)
    if (
        not stat.S_ISREG(opened_stat.st_mode)
        or (opened_stat.st_dev, opened_stat.st_ino) != identity
        or opened_stat.st_nlink != expected_links
        or opened_stat.st_size != expected_size
    ):
        raise RunOutputError("OUTPUT_STAGING_UNSAFE", "private staging inode identity or size changed")


def _require_published_identity(
    parent_fd: int,
    staging_name: str,
    final_name: str,
    identity: tuple[int, int] | None,
    *,
    expected_size: int,
) -> None:
    _require_staging_identity(
        parent_fd,
        staging_name,
        identity,
        expected_links=2,
        expected_size=expected_size,
    )
    assert identity is not None
    final_stat = os.stat(final_name, dir_fd=parent_fd, follow_symlinks=False)
    if (
        not stat.S_ISREG(final_stat.st_mode)
        or (final_stat.st_dev, final_stat.st_ino) != identity
        or final_stat.st_size != expected_size
    ):
        raise RunOutputError("OUTPUT_PUBLISH_IDENTITY_MISMATCH", "published output inode differs from staging")


def _hash_open_file(file_fd: int) -> str:
    digest = hashlib.sha256()
    os.lseek(file_fd, 0, os.SEEK_SET)
    while True:
        block = os.read(file_fd, 1024 * 1024)
        if not block:
            break
        digest.update(block)
    return digest.hexdigest()


def _validate_logical_name(value: object, suffixes: tuple[str, ...]) -> str:
    if type(value) is not str or not value:
        raise RunOutputError("OUTPUT_LOGICAL_NAME_INVALID", "logical output name must be a non-empty exact string")
    if "\x00" in value or "\\" in value or value.startswith("/"):
        raise RunOutputError(
            "OUTPUT_LOGICAL_NAME_INVALID",
            "logical output names reject NUL, backslash and absolute paths",
        )
    try:
        encoded = value.encode("utf-8", "strict")
    except UnicodeError as error:
        raise RunOutputError("OUTPUT_LOGICAL_NAME_INVALID", "logical output name must be valid UTF-8") from error
    parts = value.split("/")
    if (
        len(encoded) > _MAX_LOGICAL_NAME_BYTES
        or any(part in {"", ".", ".."} or _SEGMENT.fullmatch(part) is None for part in parts)
        or not any(parts[-1].endswith(suffix) for suffix in suffixes)
    ):
        raise RunOutputError(
            "OUTPUT_LOGICAL_NAME_INVALID",
            "logical output name has an unsafe segment or unsupported suffix",
        )
    return value


def _reserve_auto_name(parent_fd: int, stem: str) -> tuple[str, tuple[str, tuple[int, int]]]:
    """Reserve a final name across managers/processes before any writer opens."""

    index = 0
    while True:
        basename = f"{stem}{f'_{index:02d}' if index else ''}.fsr"
        index += 1
        try:
            _require_final_absent(parent_fd, basename)
        except RunOutputError as error:
            if error.code == "OUTPUT_FINAL_EXISTS":
                continue
            raise
        name = f".{basename}.reserved"
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600, dir_fd=parent_fd)
        except FileExistsError:
            continue
        try:
            reserved_stat = os.fstat(fd)
            reservation = (name, (reserved_stat.st_dev, reserved_stat.st_ino))
        finally:
            os.close(fd)
        # Another recording can publish and release its reservation between the
        # first final-name check and our exclusive reservation creation.
        try:
            _require_final_absent(parent_fd, basename)
        except BaseException as error:
            _remove_name_reservation(parent_fd, reservation)
            if isinstance(error, RunOutputError) and error.code == "OUTPUT_FINAL_EXISTS":
                continue
            raise
        return basename, reservation


def _remove_name_reservation(parent_fd: int, reservation: tuple[str, tuple[int, int]] | None) -> None:
    if reservation is None:
        return
    name, identity = reservation
    try:
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    # Never remove a replacement belonging to another transaction or caller.
    if (current.st_dev, current.st_ino) == identity:
        os.unlink(name, dir_fd=parent_fd)


def _validate_identity(value: object, label: str) -> None:
    if type(value) is not str or _IDENTITY.fullmatch(value) is None:
        raise TypeError(f"output {label} must be a stable bounded exact identifier")


__all__ = ("RunOutputManager", "ScopedRunOutputGrant")
