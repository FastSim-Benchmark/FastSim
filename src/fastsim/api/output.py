"""Public trusted policy and capability contracts for ``run.output@1``."""

from __future__ import annotations

import math
import os
import stat
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

from .recording import RUN_OUTPUT_SERVICE_ID, RUN_OUTPUT_SERVICE_KEY

_DEFAULT_PRIMARY_BYTES = 1 << 40
_DEFAULT_DERIVED_BYTES = 1 << 40
_DEFAULT_TOTAL_BYTES = 1 << 40
_MIN_FINALIZE_SECONDS = 0.001
_MAX_FINALIZE_SECONDS = 86_400.0
_SHA256 = frozenset("0123456789abcdef")
_INTEGRITY_PROFILES = frozenset({"structural", "sha256"})


class RunOutputError(RuntimeError):
    """Stable fail-closed error raised by the output capability."""

    __slots__ = ("code", "message")

    def __init__(self, code: str, message: str) -> None:
        if type(code) is not str or not code or type(message) is not str or not message:
            raise TypeError("RunOutputError requires non-empty exact code and message")
        self.code = code
        self.message = message[:4096]
        super().__init__(self.message)
        self.__cause__ = None
        self.__context__ = None


class RunOutputPolicy:
    """Trusted deployment policy with a pre-opened canonical local root.

    The descriptor is private and never enters a Run document, ExecutionPlan,
    lockfile, manifest, or plugin grant.  Each composed Run duplicates the pinned
    descriptor, so the caller may close its policy after ``open_plan`` returns.
    """

    __slots__ = (
        "_closed",
        "_identity",
        "_lock",
        "_root_fd",
        "allowed_suffixes",
        "durability",
        "file_mode",
        "integrity",
        "max_derived_bytes",
        "max_primary_bytes",
        "max_total_bytes",
        "per_data_consumer_finalize_cap_s",
        "preserve_incomplete",
    )

    def __init__(
        self,
        root: str | Path,
        *,
        allowed_suffixes: tuple[str, ...] = (".fsr",),
        max_primary_bytes: int = _DEFAULT_PRIMARY_BYTES,
        max_derived_bytes: int = _DEFAULT_DERIVED_BYTES,
        max_total_bytes: int = _DEFAULT_TOTAL_BYTES,
        file_mode: int = 0o600,
        per_data_consumer_finalize_cap_s: float = 60.0,
        durability: str = "required",
        preserve_incomplete: bool = False,
        integrity: str = "structural",
    ) -> None:
        if type(root) is not str and not isinstance(root, Path):
            raise TypeError("output root must be an exact string or pathlib.Path")
        if allowed_suffixes != (".fsr",):
            raise ValueError("run.output v1 permits exactly the .fsr logical suffix")
        for label, value in (
            ("max_primary_bytes", max_primary_bytes),
            ("max_derived_bytes", max_derived_bytes),
            ("max_total_bytes", max_total_bytes),
        ):
            if type(value) is not int or value <= 0:
                raise ValueError(f"output {label} must be a positive exact integer")
        if max_total_bytes < max_primary_bytes or max_total_bytes < max_derived_bytes:
            raise ValueError("output max_total_bytes must cover each individual byte cap")
        if (
            type(file_mode) is not int
            or file_mode < 0
            or file_mode > 0o777
            or file_mode & ~0o666
            or file_mode & 0o600 != 0o600
            or file_mode & 0o022
        ):
            raise ValueError(
                "output file_mode must be non-executable, owner-readable/writable, and not group/world-writable"
            )
        if (
            not isinstance(per_data_consumer_finalize_cap_s, (int, float))
            or isinstance(per_data_consumer_finalize_cap_s, bool)
            or not math.isfinite(per_data_consumer_finalize_cap_s)
            or not _MIN_FINALIZE_SECONDS <= float(per_data_consumer_finalize_cap_s) <= _MAX_FINALIZE_SECONDS
        ):
            raise ValueError("output finalize cap must be finite and between 0.001 and 86400 seconds")
        if durability != "required":
            raise ValueError("run.output v1 supports only required local POSIX durability")
        if type(preserve_incomplete) is not bool:
            raise TypeError("output preserve_incomplete must be boolean")
        _validate_integrity(integrity, "output policy integrity")

        canonical = Path(root).expanduser().resolve(strict=True)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            root_fd = os.open(canonical, flags)
        except OSError as error:
            raise RunOutputError("OUTPUT_ROOT_OPEN_FAILED", "trusted output root cannot be pinned") from error
        try:
            root_stat = os.fstat(root_fd)
            if not stat.S_ISDIR(root_stat.st_mode):
                raise RunOutputError("OUTPUT_ROOT_NOT_DIRECTORY", "trusted output root must be a directory")
            os.set_inheritable(root_fd, False)
        except BaseException:
            os.close(root_fd)
            raise

        self.allowed_suffixes = allowed_suffixes
        self.max_primary_bytes = max_primary_bytes
        self.max_derived_bytes = max_derived_bytes
        self.max_total_bytes = max_total_bytes
        self.file_mode = file_mode
        self.per_data_consumer_finalize_cap_s = float(per_data_consumer_finalize_cap_s)
        self.durability = durability
        self.preserve_incomplete = preserve_incomplete
        self.integrity = integrity
        self._root_fd = root_fd
        self._identity = (root_stat.st_dev, root_stat.st_ino)
        self._closed = False
        self._lock = threading.Lock()

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            root_fd = self._root_fd
            self._root_fd = -1
        os.close(root_fd)

    def _duplicate_root_fd(self) -> int:
        """Duplicate the pinned descriptor for the application composition root."""

        with self._lock:
            if self._closed:
                raise RunOutputError("OUTPUT_POLICY_CLOSED", "trusted output policy is closed")
            duplicate = os.dup(self._root_fd)
            os.set_inheritable(duplicate, False)
            duplicate_stat = os.fstat(duplicate)
            if (duplicate_stat.st_dev, duplicate_stat.st_ino) != self._identity:
                os.close(duplicate)
                raise RunOutputError("OUTPUT_ROOT_CHANGED", "trusted output root identity changed")
            return duplicate

    def __enter__(self) -> RunOutputPolicy:
        if self.closed:
            raise RunOutputError("OUTPUT_POLICY_CLOSED", "trusted output policy is closed")
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def __reduce__(self):
        raise TypeError("RunOutputPolicy is a process-local capability and cannot be pickled")

    def __reduce_ex__(self, protocol: int):
        del protocol
        raise TypeError("RunOutputPolicy is a process-local capability and cannot be pickled")

    def __repr__(self) -> str:
        return (
            "RunOutputPolicy(root=<pinned>, allowed_suffixes=('.fsr',), "
            f"max_primary_bytes={self.max_primary_bytes}, max_total_bytes={self.max_total_bytes}, "
            f"durability={self.durability!r}, integrity={self.integrity!r}, closed={self.closed})"
        )


@dataclass(frozen=True, slots=True)
class RunOutputCommitReceipt:
    run_id: str
    plugin_instance: str
    transaction_id: str
    logical_name: str
    format: str
    bytes_written: int
    integrity: str
    sha256: str | None
    committed_monotonic_ns: int
    schema: str = field(default="fastsim-run-output-commit/2", init=False)

    def __post_init__(self) -> None:
        for label in ("run_id", "plugin_instance", "transaction_id", "logical_name", "format"):
            value = getattr(self, label)
            if type(value) is not str or not value:
                raise TypeError(f"output receipt {label} must be an exact non-empty string")
        if type(self.bytes_written) is not int or self.bytes_written < 0:
            raise TypeError("output receipt bytes_written must be a non-negative exact integer")
        _validate_integrity(self.integrity, "output receipt integrity")
        _validate_optional_sha256(self.sha256, integrity=self.integrity, label="output receipt sha256")
        if type(self.committed_monotonic_ns) is not int or self.committed_monotonic_ns <= 0:
            raise TypeError("output receipt timestamp must be a positive exact integer")


@dataclass(frozen=True, slots=True)
class RunOutputAbortReceipt:
    run_id: str
    plugin_instance: str
    transaction_id: str
    reason_code: str
    bytes_written: int
    preserved_incomplete: bool
    incomplete_logical_name: str | None
    schema: str = field(default="fastsim-run-output-abort/1", init=False)

    def __post_init__(self) -> None:
        for label in ("run_id", "plugin_instance", "transaction_id", "reason_code"):
            value = getattr(self, label)
            if type(value) is not str or not value:
                raise TypeError(f"output abort receipt {label} must be an exact non-empty string")
        if type(self.bytes_written) is not int or self.bytes_written < 0:
            raise TypeError("output abort bytes_written must be a non-negative exact integer")
        if type(self.preserved_incomplete) is not bool:
            raise TypeError("output abort preserved_incomplete must be boolean")
        if self.preserved_incomplete != (self.incomplete_logical_name is not None):
            raise ValueError("output abort incomplete identity must match preservation state")


@dataclass(frozen=True, slots=True)
class RunOutputValidationReceipt:
    """Small format-neutral proof produced by an independent validator worker."""

    validator_schema: str
    validation_profile: str
    integrity: str
    validated_bytes: int
    content_sha256: str | None
    footer_identity: str
    schema: str = field(default="fastsim-run-output-validation/2", init=False)

    def __post_init__(self) -> None:
        for label in ("validator_schema", "validation_profile", "footer_identity"):
            value = getattr(self, label)
            if type(value) is not str or not value:
                raise TypeError(f"output validation {label} must be a bounded non-empty exact string")
            try:
                encoded = value.encode("utf-8", "strict")
            except UnicodeError as error:
                raise TypeError(f"output validation {label} must be a bounded non-empty exact string") from error
            if len(encoded) > 256:
                raise TypeError(f"output validation {label} must be a bounded non-empty exact string")
        if type(self.validated_bytes) is not int or self.validated_bytes < 0:
            raise TypeError("output validation validated_bytes must be a non-negative exact integer")
        _validate_integrity(self.integrity, "output validation integrity")
        _validate_optional_sha256(
            self.content_sha256,
            integrity=self.integrity,
            label="output validation content_sha256",
        )


@runtime_checkable
class RunOutputFileLease(Protocol):
    @property
    def closed(self) -> bool: ...

    @property
    def bytes_written(self) -> int: ...

    def handoff_to_worker(self, worker_identity: int) -> None: ...

    def write(self, data: memoryview) -> int: ...

    def flush(self) -> None: ...

    def close(self) -> None: ...


@runtime_checkable
class RunOutputReadbackLease(Protocol):
    @property
    def closed(self) -> bool: ...

    @property
    def size_bytes(self) -> int: ...

    def handoff_to_worker(self, worker_identity: int) -> None: ...

    def readinto(self, buffer: memoryview) -> int: ...

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int: ...

    def tell(self) -> int: ...

    def close(self) -> None: ...


@runtime_checkable
class RunOutputTransaction(Protocol):
    @property
    def integrity(self) -> str: ...

    @property
    def transaction_id(self) -> str: ...

    @property
    def logical_name(self) -> str: ...

    def open_stream(self) -> RunOutputFileLease: ...

    def seal(self, lease: RunOutputFileLease) -> None: ...

    def open_readback(self) -> RunOutputReadbackLease: ...

    def confirm_validation(
        self,
        readback_lease: RunOutputReadbackLease,
        validation_receipt: RunOutputValidationReceipt,
    ) -> None: ...

    def commit(self) -> RunOutputCommitReceipt: ...

    def abort(self, reason_code: str = "PLUGIN_ABORTED") -> RunOutputAbortReceipt: ...


@runtime_checkable
class RunOutputService(Protocol):
    @property
    def service_id(self) -> str: ...

    def begin_primary(
        self,
        logical_name: str,
        format: str,
        idempotency_key: str,
    ) -> RunOutputTransaction: ...


def _validate_integrity(value: object, label: str) -> None:
    if type(value) is not str:
        raise TypeError(f"{label} must be an exact string")
    if value not in _INTEGRITY_PROFILES:
        raise ValueError(f"{label} must be 'structural' or 'sha256'")


def _validate_optional_sha256(value: object, *, integrity: str, label: str) -> None:
    if integrity == "structural":
        if value is not None:
            raise TypeError(f"{label} must be None for structural integrity")
        return
    if type(value) is not str or len(value) != 64 or any(item not in _SHA256 for item in value):
        raise TypeError(f"{label} must be a lowercase SHA-256 string for sha256 integrity")


__all__ = (
    "RUN_OUTPUT_SERVICE_ID",
    "RUN_OUTPUT_SERVICE_KEY",
    "RunOutputAbortReceipt",
    "RunOutputCommitReceipt",
    "RunOutputError",
    "RunOutputFileLease",
    "RunOutputPolicy",
    "RunOutputReadbackLease",
    "RunOutputService",
    "RunOutputTransaction",
    "RunOutputValidationReceipt",
)
