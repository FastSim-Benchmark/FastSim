"""Authority-side one-shot planning submission records.

The public handle is intentionally path-free and contains no secret.  This
module binds its object identity to one in-process authority record and
consumes that record before the executor creates queue/controller/backend
side effects.  The lookup is absent only from legacy submissions; both
planning-capture profiles use it because they share a separate observation
publication plane.
"""

from __future__ import annotations

import threading
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass

from fastsim.api.planning import PlanningMotionContract, PlanningSubmissionHandle, _motion_contract

from .contracts import ControlChunk
from .errors import ControlValidationError


@dataclass(slots=True)
class _Record:
    reference: weakref.ReferenceType[PlanningSubmissionHandle]
    plan_digest: str
    validate: Callable[[ControlChunk], None]
    motion_contract: PlanningMotionContract
    identity: tuple[str, int, str, str, str]
    expires_at_monotonic_ns: int


_LOCK = threading.Lock()
_RECORDS: dict[int, _Record] = {}


def register_planning_submission(
    handle: PlanningSubmissionHandle,
    plan_digest: str,
    validate: Callable[[ControlChunk], None],
) -> None:
    """Register one live handle; called only by the capture authority."""

    if type(handle) is not PlanningSubmissionHandle:
        raise TypeError("planning submission registration requires an exact handle")
    if (
        type(plan_digest) is not str
        or len(plan_digest) != 64
        or any(character not in "0123456789abcdef" for character in plan_digest)
    ):
        raise TypeError("planning submission registration requires a lowercase SHA-256 plan digest")
    if not callable(validate):
        raise TypeError("planning submission registration requires a validator")
    motion_contract = _motion_contract(handle.motion_contract)
    identity = id(handle)

    def discard(reference: weakref.ReferenceType[PlanningSubmissionHandle]) -> None:
        with _LOCK:
            record = _RECORDS.get(identity)
            if record is not None and record.reference is reference:
                _RECORDS.pop(identity, None)

    reference = weakref.ref(handle, discard)
    with _LOCK:
        if identity in _RECORDS:
            raise RuntimeError("planning submission handle identity is already registered")
        _RECORDS[identity] = _Record(
            reference, plan_digest, validate, motion_contract,
            (handle.run_id, handle.generation, handle.session_id, handle.plugin_instance_id, handle.handle_id),
            handle.expires_at_monotonic_ns,
        )


def revoke_planning_submission(handle: PlanningSubmissionHandle) -> None:
    """Idempotently revoke an unconsumed handle."""

    if type(handle) is not PlanningSubmissionHandle:
        return
    with _LOCK:
        record = _RECORDS.get(id(handle))
        if record is not None and record.reference() is handle:
            _RECORDS.pop(id(handle), None)


def consume_planning_submission(
    handle: PlanningSubmissionHandle,
    chunk: ControlChunk,
    *,
    plan_digest: str,
) -> PlanningMotionContract:
    """Consume and validate one handle before executor admission side effects."""

    if type(handle) is not PlanningSubmissionHandle:
        raise ControlValidationError("planning submission handle is invalid")
    if not isinstance(chunk, ControlChunk):
        raise TypeError("planning submission validation requires ControlChunk")
    if type(plan_digest) is not str:
        raise TypeError("planning submission validation requires an ExecutionPlan digest")
    with _LOCK:
        record = _RECORDS.get(id(handle))
        if record is None or record.reference() is not handle:
            raise ControlValidationError("planning submission handle is unknown or already consumed")
        _RECORDS.pop(id(handle), None)
    if (
        handle.motion_contract != record.motion_contract
        or (handle.run_id, handle.generation, handle.session_id, handle.plugin_instance_id, handle.handle_id)
        != record.identity
        or handle.expires_at_monotonic_ns != record.expires_at_monotonic_ns
    ):
        raise ControlValidationError("planning submission handle contract or identity was altered")
    if time.monotonic_ns() >= record.expires_at_monotonic_ns:
        raise ControlValidationError("planning submission handle expired")
    if record.plan_digest != plan_digest:
        raise ControlValidationError("planning submission belongs to a different ExecutionPlan")
    if (chunk.run_id, chunk.generation, chunk.session_id) != (
        *record.identity[:3],
    ):
        raise ControlValidationError("planning submission does not match chunk authority identity")
    try:
        record.validate(chunk)
    except ControlValidationError:
        raise
    except Exception:
        # The authority callback is deliberately private.  Never allow its
        # implementation-specific exception type or traceback to pierce the
        # portable control boundary.
        raise ControlValidationError("planning submission validation failed") from None
    return record.motion_contract


def planning_submission_record_count() -> int:
    """Trusted acceptance counter; it is not exported by :mod:`fastsim.control`."""

    with _LOCK:
        stale = tuple(key for key, record in _RECORDS.items() if record.reference() is None)
        for key in stale:
            _RECORDS.pop(key, None)
        return len(_RECORDS)


__all__ = ()
