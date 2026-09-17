"""Demand-only publication of detached UniRoboSim planning values."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from importlib import import_module
from typing import Any, ClassVar, NoReturn, cast

from fastsim.runtime import (
    AuthorityGenerationEnding,
    AuthorityGenerationStarted,
    AuthorityGenerationStartReason,
    AuthorityParticipantClose,
    AuthorityParticipantSpec,
    AuthorityPrepareContext,
    AuthorityTickCommit,
    AuthorityTickStart,
    RuntimeInvariantError,
    RuntimeSnapshot,
)
from fastsim.runtime._authority_reads import (
    _AuthorityReadFailure,
    _AuthorityReadFailureKind,
    _AuthorityReadOutcome,
    _AuthorityReadSuccess,
    _ExpectedAuthorityReadFailure,
)
from fastsim.runtime.contracts import RuntimeBackend

from .adapter import (
    _PlanningChangedUnsupported,
    _PlanningDeltaContinuityFault,
    _PlanningResourceFault,
    _PlanningResourceOpen,
    _PlanningResourceOpenBatch,
    _PlanningResourceReadRequest,
    _PlanningResourceRequest,
    _PlanningSceneCapture,
    _PlanningSceneChangedCapture,
    _PlanningSceneDeltaCapture,
    _UniRoboSimAdapter,
)

_PARTICIPANT_ID = "fastsim.unirobosim.planning_raw"
_PARTICIPANT_ORDER = 200
_CAPTURE_FAILURE = "unirobosim.planning_raw: PLANNING_SCENE_INCOMPLETE"
_RESOURCE_FAILURE = "unirobosim.planning_raw: PLANNING_RESOURCE_UNAVAILABLE"
_MAX_COUNTER = 2**63 - 1
_MAX_SUBSCRIPTION_CAPACITY = 65_536
_MAX_RESOURCE_BYTES = 8 * 1024 * 1024 * 1024
_MAX_RESOURCE_READ_BYTES = 64 * 1024 * 1024
_MAX_RESOURCE_BATCH_READ_BYTES = 512 * 1024 * 1024
_LOWER_HEX = frozenset("0123456789abcdef")


class _RawPlanningUnavailableError(RuntimeError):
    """The detached raw publication is absent, stale, or permanently closed."""


class _RawPlanningSubscriptionClosedError(RuntimeError):
    """A raw planning subscription has no further values."""


class _RawPlanningResourceError(RuntimeError):
    """One stable, bounded resource failure released to the private mapper."""

    __slots__ = ("kind",)

    def __init__(self, kind: str, message: str) -> None:
        self.kind = kind
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class _RawPlanningSnapshot:
    """The most recent complete immutable Uni catalog/state checkpoint."""

    run_id: str
    plan_digest: str
    provider_id: str
    world_id: str
    environment_index: int
    generation: int
    sim_tick: int
    sim_time_s: float
    sequence: int
    catalog_revision: int
    catalog_content_sha256: str
    world_revision: int
    geometry_revision: int
    transform_revision: int
    attachment_revision: int
    catalog: object
    state: object


@dataclass(frozen=True, slots=True)
class _RawPlanningUpdate:
    """One subscription item or one terminal resynchronization marker."""

    publication: _RawPlanningSnapshot | None
    generation: int
    sequence: int
    resync_required: bool
    terminal: bool
    reason: str


@dataclass(frozen=True, slots=True)
class _RawPlanningUpdateEnvelope:
    """Detached identity and revision cursor for one changed-only update."""

    run_id: str
    plan_digest: str
    provider_id: str
    world_id: str
    environment_index: int
    generation: int
    sim_tick: int
    sim_time_s: float
    base_sequence: int
    sequence: int
    previous_world_revision: int
    world_revision: int
    previous_catalog_revision: int
    catalog_revision: int
    previous_catalog_content_sha256: str | None
    catalog_content_sha256: str | None
    previous_geometry_revision: int
    geometry_revision: int
    previous_transform_revision: int
    transform_revision: int
    previous_attachment_revision: int
    attachment_revision: int


@dataclass(frozen=True, slots=True)
class _RawPlanningStatePatch:
    """Changed records only, already canonical and unique at the Uni boundary."""

    entities: tuple[object, ...] = ()
    links: tuple[object, ...] = ()
    frames: tuple[object, ...] = ()
    articulations: tuple[object, ...] = ()
    geometry_transforms: tuple[object, ...] = ()

    @property
    def count(self) -> int:
        return sum(
            map(
                len,
                (
                    self.entities,
                    self.links,
                    self.frames,
                    self.articulations,
                    self.geometry_transforms,
                ),
            )
        )


@dataclass(frozen=True, slots=True)
class _RawPlanningAttachmentPatch:
    """Changed attachment records and canonical removal identities."""

    upserted: tuple[object, ...] = ()
    removed_ids: tuple[str, ...] = ()

    @property
    def count(self) -> int:
        return len(self.upserted) + len(self.removed_ids)


@dataclass(frozen=True, slots=True)
class _RawPlanningChangedUpdate:
    """One detached native or legacy-normalized changed-only publication."""

    envelope: _RawPlanningUpdateEnvelope
    kind: str
    state_patch: _RawPlanningStatePatch | None = None
    attachment_patch: _RawPlanningAttachmentPatch | None = None
    catalog: object | None = None
    state: object | None = None
    publication: _RawPlanningSnapshot | None = None
    resync_required: bool = False
    native_change_only: bool = False
    terminal: bool = False
    reason: str = ""

    @property
    def changed_record_count(self) -> int:
        return (0 if self.state_patch is None else self.state_patch.count) + (
            0 if self.attachment_patch is None else self.attachment_patch.count
        )


@dataclass(frozen=True, slots=True)
class _RawPlanningResource:
    """Detached metadata keyed by an opaque adapter-owned lease token."""

    token: str
    generation: int
    catalog_revision: int
    catalog_content_sha256: str
    geometry_revision: int
    geometry_id: str
    representation: object
    sha256: str
    descriptor: object


@dataclass(frozen=True, slots=True)
class _RawPlanningResourceRequest:
    """One cold resource request accepted by the private raw batch port."""

    geometry_id: str
    representation: object
    sha256: str


@dataclass(frozen=True, slots=True)
class _RawPlanningResourceBatch:
    """One ordered, generation-pinned group of raw resource handles."""

    generation: int
    catalog_revision: int
    catalog_content_sha256: str
    geometry_revision: int
    resources: tuple[_RawPlanningResource, ...]


@dataclass(frozen=True, slots=True)
class _RawPlanningResourceSpan:
    """One ordered span in a bounded raw resource read batch."""

    resource: _RawPlanningResource | str
    offset: int = 0
    length: int | None = None


class _RawPlanningSubscription:
    """A bounded synchronous stream consumed outside simulation authority."""

    __slots__ = ("__capacity", "__condition", "__discard", "__generation", "__items", "__terminal")

    def __init__(
        self,
        *,
        capacity: int,
        initial: _RawPlanningSnapshot,
        discard: Callable[[_RawPlanningSubscription], None],
    ) -> None:
        self.__capacity = capacity
        self.__condition = threading.Condition()
        self.__generation = initial.generation
        self.__items = deque((_publication_update(initial),), maxlen=capacity)
        self.__terminal = False
        self.__discard = discard

    @property
    def capacity(self) -> int:
        return self.__capacity

    @property
    def generation(self) -> int:
        return self.__generation

    @property
    def closed(self) -> bool:
        with self.__condition:
            return self.__terminal

    @property
    def pending(self) -> int:
        with self.__condition:
            return len(self.__items)

    def next(self, timeout: float | None = None) -> _RawPlanningUpdate:
        """Return the next item, waiting at most ``timeout`` seconds."""

        timeout = _subscription_timeout(timeout)
        deadline = None if timeout is None else time.monotonic() + timeout
        with self.__condition:
            while not self.__items:
                if self.__terminal:
                    raise _RawPlanningSubscriptionClosedError("raw planning subscription is closed")
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0.0:
                    raise TimeoutError("raw planning subscription wait timed out")
                self.__condition.wait(remaining)
            return self.__items.popleft()

    def close(self) -> None:
        self._terminate(resync_required=False, reason="closed")

    def _offer(self, snapshot: _RawPlanningSnapshot) -> bool:
        with self.__condition:
            if self.__terminal:
                return False
            if snapshot.generation != self.__generation:
                self.__items.clear()
                self.__items.append(_terminal_update(self.__generation, snapshot.sequence, "stale_generation"))
                self.__terminal = True
                self.__condition.notify_all()
                active = False
            elif len(self.__items) >= self.__capacity:
                self.__items.clear()
                self.__items.append(_terminal_update(self.__generation, snapshot.sequence, "overflow"))
                self.__terminal = True
                self.__condition.notify_all()
                active = False
            else:
                self.__items.append(_publication_update(snapshot))
                self.__condition.notify()
                return True
        self.__discard(self)
        return active

    def _terminate(self, *, resync_required: bool, reason: str, sequence: int = 0) -> None:
        with self.__condition:
            if self.__terminal:
                return
            self.__items.clear()
            if resync_required:
                self.__items.append(_terminal_update(self.__generation, sequence, reason))
            self.__terminal = True
            self.__condition.notify_all()
        self.__discard(self)


class _RawPlanningChangedSubscription:
    """Bounded K-record stream that never reconstructs a full dynamic state."""

    __slots__ = ("__capacity", "__condition", "__discard", "__generation", "__items", "__terminal")

    def __init__(
        self,
        *,
        capacity: int,
        initial: _RawPlanningChangedUpdate,
        discard: Callable[[_RawPlanningChangedSubscription], None],
    ) -> None:
        self.__capacity = capacity
        self.__generation = initial.envelope.generation
        self.__condition = threading.Condition()
        self.__items: deque[_RawPlanningChangedUpdate] = deque((initial,))
        self.__terminal = False
        self.__discard = discard

    @property
    def capacity(self) -> int:
        return self.__capacity

    @property
    def generation(self) -> int:
        return self.__generation

    @property
    def closed(self) -> bool:
        with self.__condition:
            return self.__terminal

    @property
    def pending(self) -> int:
        with self.__condition:
            return len(self.__items)

    def next(self, timeout: float | None = None) -> _RawPlanningChangedUpdate:
        timeout = _subscription_timeout(timeout)
        deadline = None if timeout is None else time.monotonic() + timeout
        with self.__condition:
            while not self.__items:
                if self.__terminal:
                    raise _RawPlanningSubscriptionClosedError("raw planning subscription is closed")
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0.0:
                    raise TimeoutError("raw planning subscription wait timed out")
                self.__condition.wait(remaining)
            return self.__items.popleft()

    def close(self) -> None:
        self._terminate(cursor=None, resync_required=False, reason="closed")

    def _offer(self, update: _RawPlanningChangedUpdate) -> bool:
        with self.__condition:
            if self.__terminal:
                return False
            if update.envelope.generation != self.__generation:
                self.__items.clear()
                self.__items.append(_terminal_changed_update(update.envelope, "stale_generation"))
                self.__terminal = True
                self.__condition.notify_all()
                active = False
            elif len(self.__items) >= self.__capacity:
                self.__items.clear()
                self.__items.append(_terminal_changed_update(update.envelope, "overflow"))
                self.__terminal = True
                self.__condition.notify_all()
                active = False
            else:
                self.__items.append(update)
                self.__condition.notify()
                return True
        self.__discard(self)
        return active

    def _terminate(
        self,
        *,
        cursor: _RawPlanningUpdateEnvelope | None,
        resync_required: bool,
        reason: str,
    ) -> None:
        with self.__condition:
            if self.__terminal:
                return
            self.__items.clear()
            if resync_required and cursor is not None:
                self.__items.append(_terminal_changed_update(cursor, reason))
            self.__terminal = True
            self.__condition.notify_all()
        self.__discard(self)


class _RawPlanningRoot:
    """Thread-safe detached publications plus private authority-read requests."""

    __slots__ = (
        "__changed_cursor",
        "__changed_subscriptions",
        "__closed",
        "__current",
        "__last_generation",
        "__last_read_batch",
        "__lock",
        "__native_change_only_supported",
        "__plan_digest",
        "__resources",
        "__run_id",
        "__runtime_snapshot",
        "__same_tick_dirty",
        "__submit_read",
        "__subscriptions",
    )

    def __init__(self, *, run_id: str, plan_digest: str) -> None:
        if type(run_id) is not str or not run_id or type(plan_digest) is not str or not plan_digest:
            raise RuntimeInvariantError("raw planning root identity is invalid")
        self.__run_id = run_id
        self.__plan_digest = plan_digest
        self.__lock = threading.Lock()
        self.__current: _RawPlanningSnapshot | None = None
        self.__changed_cursor: _RawPlanningUpdateEnvelope | None = None
        self.__changed_subscriptions: set[_RawPlanningChangedSubscription] = set()
        self.__last_generation = 0
        self.__last_read_batch: (
            tuple[tuple[_RawPlanningResourceSpan, ...], int, tuple[bytes, ...]] | None
        ) = None
        self.__native_change_only_supported: bool | None = None
        self.__same_tick_dirty = False
        self.__subscriptions: set[_RawPlanningSubscription] = set()
        self.__resources: dict[str, _RawPlanningResource] = {}
        self.__submit_read: Callable[..., object] | None = None
        self.__runtime_snapshot: Callable[[], RuntimeSnapshot] | None = None
        self.__closed = False

    @property
    def run_id(self) -> str:
        return self.__run_id

    @property
    def plan_digest(self) -> str:
        return self.__plan_digest

    @property
    def generation(self) -> int:
        with self.__lock:
            current = self.__current
            return 0 if current is None else current.generation

    @property
    def closed(self) -> bool:
        with self.__lock:
            return self.__closed

    def snapshot(self, *, generation: int | None = None) -> _RawPlanningSnapshot:
        """Return one immutable reference without touching the native World."""

        if generation is not None and (type(generation) is not int or generation <= 0):
            raise TypeError("raw planning generation must be a positive integer or None")
        with self.__lock:
            current = self.__current
            closed = self.__closed
        if closed or current is None or (generation is not None and current.generation != generation):
            raise _RawPlanningUnavailableError("raw planning snapshot is unavailable")
        return current

    def capture(
        self,
        *,
        generation: int | None = None,
        timeout: float | None = None,
    ) -> _RawPlanningSnapshot:
        """Refresh once on authority, reusing an already-current committed tick."""

        if generation is not None and (type(generation) is not int or generation <= 0):
            raise TypeError("raw planning generation must be a positive integer or None")
        timeout = _subscription_timeout(timeout)
        with self.__lock:
            current = self.__current
            runtime_snapshot = self.__runtime_snapshot
            closed = self.__closed
            same_tick_dirty = self.__same_tick_dirty
        if (
            closed
            or current is None
            or runtime_snapshot is None
            or (generation is not None and current.generation != generation)
        ):
            raise _RawPlanningUnavailableError("raw planning snapshot is unavailable")
        try:
            runtime = runtime_snapshot()
        except BaseException as error:
            _scrub(error)
            raise _RawPlanningUnavailableError("raw planning authority mailbox is unavailable") from None
        if (
            type(runtime) is RuntimeSnapshot
            and runtime.run_id == self.__run_id
            and runtime.generation == current.generation
            and runtime.tick == current.sim_tick
            and runtime.sim_time_seconds == current.sim_time_s
            and not same_tick_dirty
        ):
            return current
        request = _CapturePlanningSnapshotRequest(
            root=self,
            run_id=self.__run_id,
            plan_digest=self.__plan_digest,
            provider_id=current.provider_id,
            world_id=current.world_id,
            generation=current.generation,
        )
        captured = self._capture_authority_call(request, timeout=timeout)
        if type(captured) is not _RawPlanningSnapshot:
            raise _RawPlanningUnavailableError(_CAPTURE_FAILURE) from None
        if generation is not None and captured.generation != generation:
            raise _RawPlanningUnavailableError("raw planning snapshot generation is stale") from None
        return captured

    def capture_poses(self, *, generation: int, timeout: float | None = None) -> _RawScenePoseSnapshot:
        """Always read authority, including same-tick scene mutations."""
        current = self.snapshot(generation=generation)
        request = _CaptureScenePosesRequest(self, self.__run_id, self.__plan_digest,
                                           current.provider_id, current.world_id, generation)
        result = self._capture_authority_call(request, timeout=_subscription_timeout(timeout))
        if type(result) is not _RawScenePoseSnapshot or result.generation != generation:
            raise _RawPlanningUnavailableError("scene poses are invalid or stale")
        return result

    def _mark_scene_mutated(self, generation: int) -> None:
        """Force the next on-demand capture after a same-tick scene mutation."""

        if type(generation) is not int or generation <= 0:
            raise TypeError("scene mutation generation must be a positive integer")
        with self.__lock:
            current = self.__current
            if not self.__closed and current is not None and current.generation == generation:
                self.__same_tick_dirty = True

    def capture_update(
        self,
        base_sequence: int,
        *,
        generation: int | None = None,
        timeout: float | None = None,
    ) -> _RawPlanningChangedUpdate:
        """Capture one changed-only update without flattening K records to N."""

        if type(base_sequence) is not int or base_sequence <= 0:
            raise TypeError("raw planning update base_sequence must be a positive integer")
        if generation is not None and (type(generation) is not int or generation <= 0):
            raise TypeError("raw planning generation must be a positive integer or None")
        timeout = _subscription_timeout(timeout)
        with self.__lock:
            current = self.__current
            cursor = self.__changed_cursor
            native_supported = self.__native_change_only_supported
            runtime_snapshot = self.__runtime_snapshot
            closed = self.__closed
            same_tick_dirty = self.__same_tick_dirty
        if (
            closed
            or current is None
            or cursor is None
            or runtime_snapshot is None
            or (generation is not None and cursor.generation != generation)
        ):
            raise _RawPlanningUnavailableError("raw planning update is unavailable")
        if native_supported is False:
            self.capture(generation=cursor.generation, timeout=timeout)
            with self.__lock:
                refreshed = self.__changed_cursor
            if refreshed is None:
                raise _RawPlanningUnavailableError("raw planning update is unavailable")
            return _raw_resync_update(
                refreshed,
                base_sequence=base_sequence,
                native_change_only=False,
            )
        try:
            runtime = runtime_snapshot()
        except BaseException as error:
            _scrub(error)
            raise _RawPlanningUnavailableError("raw planning authority mailbox is unavailable") from None
        if (
            type(runtime) is RuntimeSnapshot
            and runtime.run_id == self.__run_id
            and runtime.generation == cursor.generation
            and runtime.tick == cursor.sim_tick
            and runtime.sim_time_seconds == cursor.sim_time_s
            and base_sequence == cursor.sequence
            and native_supported is True
            and not same_tick_dirty
        ):
            return _raw_unchanged_update(cursor, native_change_only=True)
        request = _CapturePlanningChangedRequest(
            root=self,
            run_id=self.__run_id,
            plan_digest=self.__plan_digest,
            provider_id=cursor.provider_id,
            world_id=cursor.world_id,
            generation=cursor.generation,
            base_sequence=base_sequence,
        )
        captured = self._capture_changed_authority_call(request, timeout=timeout)
        if type(captured) is not _RawPlanningChangedUpdate:
            raise _RawPlanningUnavailableError(_CAPTURE_FAILURE) from None
        if generation is not None and captured.envelope.generation != generation:
            raise _RawPlanningUnavailableError("raw planning update generation is stale") from None
        with self.__lock:
            self.__native_change_only_supported = captured.native_change_only
        if captured.kind == "structural":
            checkpoint = _raw_structural_checkpoint(captured)
            captured = replace(captured, publication=checkpoint)
            self._publish_changed(captured)
            self._publish(checkpoint)
        elif captured.kind == "resync":
            self._publish_changed(captured)
            self.capture(generation=captured.envelope.generation, timeout=timeout)
        else:
            self._publish_changed(captured)
        return captured

    def subscribe(self, *, capacity: int) -> _RawPlanningSubscription:
        """Create one bounded stream seeded with the current publication."""

        if type(capacity) is not int or not 1 <= capacity <= _MAX_SUBSCRIPTION_CAPACITY:
            raise ValueError(f"raw planning subscription capacity must be in [1, {_MAX_SUBSCRIPTION_CAPACITY}]")
        with self.__lock:
            if self.__closed or self.__current is None:
                raise _RawPlanningUnavailableError("raw planning snapshot is unavailable")
            subscription = _RawPlanningSubscription(
                capacity=capacity,
                initial=self.__current,
                discard=self._discard_subscription,
            )
            self.__subscriptions.add(subscription)
            return subscription

    def subscribe_updates(self, *, capacity: int) -> _RawPlanningChangedSubscription:
        """Create a bounded changed-record stream seeded at the current cursor."""

        if type(capacity) is not int or not 1 <= capacity <= _MAX_SUBSCRIPTION_CAPACITY:
            raise ValueError(f"raw planning subscription capacity must be in [1, {_MAX_SUBSCRIPTION_CAPACITY}]")
        with self.__lock:
            if self.__closed or self.__current is None or self.__changed_cursor is None:
                raise _RawPlanningUnavailableError("raw planning update is unavailable")
            initial = _raw_unchanged_update(
                self.__changed_cursor,
                native_change_only=self.__native_change_only_supported is True,
            )
            subscription = _RawPlanningChangedSubscription(
                capacity=capacity,
                initial=initial,
                discard=self._discard_changed_subscription,
            )
            self.__changed_subscriptions.add(subscription)
            return subscription

    def open_resource(
        self,
        geometry_id: str,
        representation: object,
        *,
        generation: int,
        catalog_revision: int,
        sha256: str,
        timeout: float | None = None,
    ) -> _RawPlanningResource:
        """Compatibility wrapper over the single-mailbox batch path."""

        batch = self.open_resources(
            (_RawPlanningResourceRequest(geometry_id, representation, sha256),),
            generation=generation,
            catalog_revision=catalog_revision,
            timeout=timeout,
        )
        return batch.resources[0]

    def open_resources(
        self,
        requests: tuple[_RawPlanningResourceRequest, ...],
        *,
        generation: int,
        catalog_revision: int,
        timeout: float | None = None,
    ) -> _RawPlanningResourceBatch:
        """Open an ordered cold-miss batch with one authority submission."""

        if (
            type(requests) is not tuple
            or type(generation) is not int
            or generation <= 0
            or type(catalog_revision) is not int
            or catalog_revision <= 0
        ):
            raise _RawPlanningResourceError(
                "integrity", "raw planning resource batch request is invalid"
            ) from None
        for request in requests:
            if (
                type(request) is not _RawPlanningResourceRequest
                or type(request.geometry_id) is not str
                or not request.geometry_id
                or type(request.sha256) is not str
            ):
                raise _RawPlanningResourceError(
                    "integrity", "raw planning resource batch item is invalid"
                ) from None
        with self.__lock:
            current = self.__current
            if (
                self.__closed
                or current is None
                or current.generation != generation
                or current.catalog_revision != catalog_revision
            ):
                raise _RawPlanningResourceError("stale_generation", "raw planning resource catalog is stale") from None
            catalog = current.catalog
            catalog_digest = current.catalog_content_sha256
            geometry_revision = current.geometry_revision
        if not requests:
            return _RawPlanningResourceBatch(
                generation=generation,
                catalog_revision=catalog_revision,
                catalog_content_sha256=catalog_digest,
                geometry_revision=geometry_revision,
                resources=(),
            )
        opened = self._authority_call(
            _OpenPlanningResourcesRequest(
                requests=tuple(
                    _PlanningResourceRequest(
                        request.geometry_id,
                        request.representation,
                        request.sha256,
                    )
                    for request in requests
                ),
                catalog=catalog,
                generation=generation,
                catalog_revision=catalog_revision,
            ),
            timeout=timeout,
        )
        if type(opened) is not _PlanningResourceOpenBatch or len(opened.items) != len(requests):
            raise _RawPlanningResourceError("integrity", _RESOURCE_FAILURE) from None
        opened = cast(_PlanningResourceOpenBatch, opened)
        api: Any = import_module("unirobosim.api")
        resources: list[_RawPlanningResource] = []
        by_token: dict[str, _RawPlanningResource] = {}
        opened_tokens: list[str] = []
        try:
            for request, item in zip(requests, opened.items, strict=True):
                if type(item) is not _PlanningResourceOpen:
                    raise RuntimeInvariantError("planning resource batch item is invalid")
                descriptor = cast(Any, item.descriptor)
                if type(item.token) is not str or not item.token:
                    raise RuntimeInvariantError("planning resource token is invalid")
                opened_tokens.append(item.token)
                if type(descriptor) is not api.PlanningGeometryResourceDescriptor:
                    raise RuntimeInvariantError("planning resource descriptor is invalid")
                if (
                    descriptor.generation != generation
                    or descriptor.catalog_revision != catalog_revision
                    or descriptor.catalog_content_sha256 != catalog_digest
                    or descriptor.geometry_revision != geometry_revision
                    or descriptor.geometry_id != request.geometry_id
                    or descriptor.representation is not request.representation
                    or descriptor.sha256 != request.sha256
                    or descriptor.byte_size > _MAX_RESOURCE_BYTES
                ):
                    raise RuntimeInvariantError("planning resource descriptor closure failed")
                resource = by_token.get(item.token)
                if resource is None:
                    resource = _RawPlanningResource(
                        token=item.token,
                        generation=generation,
                        catalog_revision=catalog_revision,
                        catalog_content_sha256=catalog_digest,
                        geometry_revision=geometry_revision,
                        geometry_id=request.geometry_id,
                        representation=request.representation,
                        sha256=request.sha256,
                        descriptor=descriptor,
                    )
                    by_token[item.token] = resource
                elif (
                    resource.geometry_id != request.geometry_id
                    or resource.representation is not request.representation
                    or resource.sha256 != request.sha256
                ):
                    raise RuntimeInvariantError("planning resource token aliases different requests")
                resources.append(resource)
        except BaseException as error:
            _scrub(error)
            self._best_effort_close_resources(
                tuple(dict.fromkeys(opened_tokens)),
                generation,
                timeout,
            )
            raise _RawPlanningResourceError("integrity", _RESOURCE_FAILURE) from None
        with self.__lock:
            latest = self.__current
            stale = (
                self.__closed
                or latest is None
                or latest.generation != generation
                or latest.catalog_revision != catalog_revision
                or latest.catalog_content_sha256 != catalog_digest
                or latest.geometry_revision != geometry_revision
            )
            if not stale:
                self.__resources.update(by_token)
        if stale:
            self._best_effort_close_resources(tuple(by_token), generation, timeout)
            raise _RawPlanningResourceError("stale_generation", "raw planning resource catalog changed") from None
        return _RawPlanningResourceBatch(
            generation=generation,
            catalog_revision=catalog_revision,
            catalog_content_sha256=catalog_digest,
            geometry_revision=geometry_revision,
            resources=tuple(resources),
        )

    def validate_resources(
        self,
        resources: tuple[_RawPlanningResource, ...],
        *,
        generation: int,
    ) -> None:
        """Validate retained handles without authority work or payload reads.

        Provider result caches must perform this check before returning bytes:
        their detached catalog can lag a reset or native token revocation.
        Identity checks prevent a copied or replaced token descriptor from
        borrowing the validity of another retained handle.
        """

        if (
            type(resources) is not tuple
            or type(generation) is not int
            or generation <= 0
            or any(type(resource) is not _RawPlanningResource for resource in resources)
        ):
            raise _RawPlanningResourceError("lookup", "raw planning resource batch is invalid") from None
        with self.__lock:
            current = self.__current
            if (
                self.__closed
                or current is None
                or current.generation != generation
                or any(
                    self.__resources.get(resource.token) is not resource
                    or resource.generation != generation
                    or current.catalog_revision != resource.catalog_revision
                    or current.catalog_content_sha256 != resource.catalog_content_sha256
                    or current.geometry_revision != resource.geometry_revision
                    for resource in resources
                )
            ):
                raise _RawPlanningResourceError("stale_generation", "raw planning resource is stale") from None

    def read_resource(
        self,
        resource: _RawPlanningResource | str,
        offset: int = 0,
        length: int | None = None,
        *,
        generation: int,
        timeout: float | None = None,
    ) -> bytes:
        """Read one exact, at-most-64-MiB span through simulation authority."""

        retained = self._resource(resource, generation=generation)
        descriptor = cast(Any, retained.descriptor)
        if type(offset) is not int or type(generation) is not int:
            raise _RawPlanningResourceError("integrity", "raw planning resource read is invalid") from None
        if length is not None and (type(length) is not int or not 0 <= length <= _MAX_RESOURCE_READ_BYTES):
            raise _RawPlanningResourceError("integrity", "raw planning resource read exceeds 64 MiB") from None
        try:
            span_offset, span_length = descriptor.read_span(offset, length)
        except BaseException as error:
            _scrub(error)
            raise _RawPlanningResourceError("integrity", "raw planning resource read span is invalid") from None
        if span_length > _MAX_RESOURCE_READ_BYTES:
            raise _RawPlanningResourceError("integrity", "raw planning resource read exceeds 64 MiB") from None
        payload = self._authority_call(
            _ReadPlanningResourceRequest(
                token=retained.token,
                offset=span_offset,
                length=span_length,
                generation=generation,
            ),
            timeout=timeout,
        )
        if type(payload) is not bytes or len(payload) != span_length:
            raise _RawPlanningResourceError("integrity", "raw planning resource read length differs") from None
        return payload

    def read_resources(
        self,
        spans: tuple[_RawPlanningResourceSpan, ...],
        *,
        generation: int,
        timeout: float | None = None,
    ) -> tuple[bytes, ...]:
        """Read ordered spans with one authority submission.

        Exact duplicate spans retain duplicate outputs while the adapter reads
        their native payload once.  The logical output size, including
        duplicates, must fit the 512-MiB raw aggregate budget.
        """

        if type(spans) is not tuple or type(generation) is not int or generation <= 0:
            raise _RawPlanningResourceError("integrity", "raw planning resource read batch is invalid") from None
        with self.__lock:
            cached = self.__last_read_batch
            current = self.__current
            if (
                cached is not None
                and cached[0] is spans
                and cached[1] == generation
                and current is not None
                and not self.__closed
                and current.generation == generation
            ):
                return cached[2]
        if len(spans) > 100_000 or any(type(span) is not _RawPlanningResourceSpan for span in spans):
            raise _RawPlanningResourceError("integrity", "raw planning resource read batch is invalid") from None
        if not spans:
            return ()
        tokens = tuple(
            span.resource.token if type(span.resource) is _RawPlanningResource else span.resource
            for span in spans
        )
        if any(type(token) is not str or not token for token in tokens):
            raise _RawPlanningResourceError("lookup", "raw planning resource token is invalid") from None
        with self.__lock:
            current = self.__current
            retained = tuple(self.__resources.get(cast(str, token)) for token in tokens)
            if (
                self.__closed
                or current is None
                or current.generation != generation
                or any(
                    item is None
                    or item.generation != generation
                    or current.catalog_revision != item.catalog_revision
                    or current.catalog_content_sha256 != item.catalog_content_sha256
                    or current.geometry_revision != item.geometry_revision
                    for item in retained
                )
            ):
                raise _RawPlanningResourceError(
                    "stale_generation", "raw planning resource is stale"
                ) from None
        requests: list[_PlanningResourceReadRequest] = []
        total = 0
        try:
            for span, item in zip(spans, retained, strict=True):
                assert item is not None
                if type(span.offset) is not int or (
                    span.length is not None
                    and (type(span.length) is not int or not 0 <= span.length <= _MAX_RESOURCE_READ_BYTES)
                ):
                    raise _RawPlanningResourceError(
                        "integrity", "raw planning resource read span is invalid"
                    ) from None
                descriptor = cast(Any, item.descriptor)
                span_offset, span_length = descriptor.read_span(span.offset, span.length)
                if span_length > _MAX_RESOURCE_READ_BYTES:
                    raise _RawPlanningResourceError(
                        "integrity", "raw planning resource read exceeds 64 MiB"
                    ) from None
                total += span_length
                requests.append(_PlanningResourceReadRequest(item.token, span_offset, span_length))
        except _RawPlanningResourceError:
            raise
        except BaseException as error:
            _scrub(error)
            raise _RawPlanningResourceError(
                "integrity", "raw planning resource read span is invalid"
            ) from None
        if total > _MAX_RESOURCE_BATCH_READ_BYTES:
            raise _RawPlanningResourceError(
                "integrity", "raw planning resource read batch exceeds 512 MiB"
            ) from None
        payloads = self._authority_call(
            _ReadPlanningResourcesRequest(tuple(requests), generation),
            timeout=timeout,
        )
        if (
            type(payloads) is not tuple
            or len(payloads) != len(requests)
            or any(
                type(payload) is not bytes or len(payload) != request.length
                for request, payload in zip(requests, payloads, strict=True)
            )
        ):
            raise _RawPlanningResourceError(
                "integrity", "raw planning resource read batch differs"
            ) from None
        payloads = cast(tuple[bytes, ...], payloads)
        with self.__lock:
            current = self.__current
            if current is not None and not self.__closed and current.generation == generation:
                self.__last_read_batch = spans, generation, payloads
        return payloads

    def close_resource(
        self,
        resource: _RawPlanningResource | str,
        *,
        generation: int,
        timeout: float | None = None,
    ) -> None:
        """Compatibility wrapper over the single-mailbox batch close path."""

        self.close_resources((resource,), generation=generation, timeout=timeout)

    def close_resources(
        self,
        resources: tuple[_RawPlanningResource | str, ...],
        *,
        generation: int,
        timeout: float | None = None,
    ) -> None:
        """Idempotently close an ordered resource batch in one authority call."""

        if type(resources) is not tuple or type(generation) is not int or generation <= 0:
            raise _RawPlanningResourceError("lookup", "raw planning resource batch is invalid") from None
        tokens = tuple(
            resource.token if type(resource) is _RawPlanningResource else resource for resource in resources
        )
        if any(type(token) is not str or not token for token in tokens):
            raise _RawPlanningResourceError("lookup", "raw planning resource token is invalid") from None
        unique_tokens = tuple(dict.fromkeys(cast(tuple[str, ...], tokens)))
        if not unique_tokens:
            return
        with self.__lock:
            retained = tuple(
                self.__resources[token] for token in unique_tokens if token in self.__resources
            )
            if not retained:
                return
            if any(item.generation != generation for item in retained):
                raise _RawPlanningResourceError(
                    "stale_generation", "raw planning resource generation is stale"
                ) from None
            retained_tokens = tuple(item.token for item in retained)
        self._authority_call(
            _ClosePlanningResourcesRequest(tokens=retained_tokens, generation=generation),
            timeout=timeout,
        )
        with self.__lock:
            for token in retained_tokens:
                self.__resources.pop(token, None)
            self.__last_read_batch = None

    def close(self, timeout: float | None = None) -> None:
        """Close detached state and make a bounded attempt to close native tokens."""

        with self.__lock:
            if self.__closed:
                return
            resources = tuple(self.__resources.values())
        failures: list[_RawPlanningResourceError] = []
        by_generation: dict[int, list[_RawPlanningResource]] = {}
        for resource in resources:
            by_generation.setdefault(resource.generation, []).append(resource)
        for generation, grouped in by_generation.items():
            try:
                self.close_resources(tuple(grouped), generation=generation, timeout=timeout)
            except _RawPlanningResourceError as error:
                failures.append(error)
        self._close()
        if failures:
            raise _RawPlanningResourceError("unavailable", _RESOURCE_FAILURE) from None

    def _bind_authority_reads(
        self,
        submit_read: Callable[..., object],
        runtime_snapshot: Callable[[], RuntimeSnapshot],
    ) -> None:
        if not callable(submit_read) or not callable(runtime_snapshot):
            raise RuntimeInvariantError("raw planning authority-read dependencies are invalid")
        with self.__lock:
            if self.__submit_read is not None or self.__runtime_snapshot is not None or self.__closed:
                raise RuntimeInvariantError("raw planning authority-read binding lifecycle is invalid")
            self.__submit_read = submit_read
            self.__runtime_snapshot = runtime_snapshot

    def _capture_poses_on_authority(
        self, backend: RuntimeBackend, context: RuntimeSnapshot, *, provider_id: str, world_id: str, generation: int,
    ) -> _RawScenePoseSnapshot:
        current = self.snapshot(generation=generation)
        if (context.run_id, context.generation, current.provider_id, current.world_id) != (
            self.__run_id, generation, provider_id, world_id,
        ):
            _raise_read_failure("stale_generation", "pose capture generation is stale")
        try:
            captured = _authority_adapter(backend)._planning_pose_capture()
            catalog = cast(Any, captured.catalog)
            tick = cast(Any, captured.tick)
            if (captured.provider_id, captured.world_id, captured.generation,
                tick.step_index, tick.sim_time_seconds,
                catalog.catalog_revision, catalog.content_sha256) != (
                provider_id, world_id, generation, context.tick, context.sim_time_seconds,
                current.catalog_revision, current.catalog_content_sha256,
            ):
                raise RuntimeInvariantError("scene pose capture identity changed")
            return _RawScenePoseSnapshot(self.__run_id, generation, context.tick, context.sim_time_seconds,
                                         time.monotonic_ns(), captured.state)
        except BaseException as error:
            _scrub(error)
            _raise_read_failure("unavailable", "scene pose capture is unavailable")

    def _capture_on_authority(
        self,
        backend: RuntimeBackend,
        context: RuntimeSnapshot,
        *,
        provider_id: str,
        world_id: str,
        generation: int,
    ) -> _RawPlanningSnapshot:
        """Capture and publish atomically with respect to authority tick work."""

        with self.__lock:
            current = self.__current
            closed = self.__closed
            same_tick_dirty = self.__same_tick_dirty
        if (
            closed
            or current is None
            or context.run_id != self.__run_id
            or context.generation != generation
            or current.generation != generation
            or current.provider_id != provider_id
            or current.world_id != world_id
        ):
            _raise_read_failure("stale_generation", "planning capture generation is stale")
        if (
            context.tick == current.sim_tick
            and context.sim_time_seconds == current.sim_time_s
            and not same_tick_dirty
        ):
            return current
        adapter = _authority_adapter(backend)
        try:
            captured = adapter._planning_capture()
            publication = _planning_snapshot(
                captured,
                context,
                run_id=self.__run_id,
                plan_digest=self.__plan_digest,
                provider_id=provider_id,
                world_id=world_id,
            )
            replace_resources = (
                publication.catalog_revision != current.catalog_revision
                or publication.catalog_content_sha256 != current.catalog_content_sha256
                or publication.geometry_revision != current.geometry_revision
            )
            if replace_resources:
                try:
                    adapter._planning_revoke_resources()
                finally:
                    self._revoke_resource_tokens()
        except BaseException as error:
            _scrub(error)
            _raise_read_failure("unavailable", _CAPTURE_FAILURE)
        return self._publish(publication)

    def _capture_update_on_authority(
        self,
        backend: RuntimeBackend,
        context: RuntimeSnapshot,
        *,
        provider_id: str,
        world_id: str,
        generation: int,
        base_sequence: int,
    ) -> _RawPlanningChangedUpdate:
        """Capture and detach K changed records without rebuilding a full state."""

        with self.__lock:
            checkpoint = self.__current
            cursor = self.__changed_cursor
            closed = self.__closed
        if (
            closed
            or checkpoint is None
            or cursor is None
            or context.run_id != self.__run_id
            or context.generation != generation
            or cursor.generation != generation
            or cursor.provider_id != provider_id
            or cursor.world_id != world_id
        ):
            _raise_read_failure("stale_generation", "planning update generation is stale")
        adapter = _authority_adapter(backend)
        try:
            captured = adapter._planning_update(base_sequence)
            update = _raw_changed_update(
                captured,
                context,
                checkpoint=checkpoint,
                cursor=cursor,
                expected_base_sequence=base_sequence,
                run_id=self.__run_id,
                plan_digest=self.__plan_digest,
                provider_id=provider_id,
                world_id=world_id,
            )
            if update.kind == "structural" and (
                update.envelope.catalog_revision != checkpoint.catalog_revision
                or update.envelope.catalog_content_sha256 != checkpoint.catalog_content_sha256
                or update.envelope.geometry_revision != checkpoint.geometry_revision
            ):
                try:
                    adapter._planning_revoke_resources()
                finally:
                    self._revoke_resource_tokens()
            return update
        except _PlanningChangedUnsupported:
            return _raw_resync_update(cursor, base_sequence=base_sequence, native_change_only=False)
        except _PlanningDeltaContinuityFault:
            return _raw_resync_update(cursor, base_sequence=base_sequence, native_change_only=False)
        except BaseException as error:
            _scrub(error)
            _raise_read_failure("unavailable", _CAPTURE_FAILURE)

    def _publish(self, snapshot: _RawPlanningSnapshot) -> _RawPlanningSnapshot:
        if type(snapshot) is not _RawPlanningSnapshot:
            raise RuntimeInvariantError("raw planning publication has an invalid type")
        if snapshot.run_id != self.__run_id or snapshot.plan_digest != self.__plan_digest:
            raise RuntimeInvariantError("raw planning publication identity differs from its root")
        with self.__lock:
            if self.__closed:
                raise RuntimeInvariantError("raw planning root is closed")
            current = self.__current
            if current is None:
                if snapshot.generation != self.__last_generation + 1:
                    raise RuntimeInvariantError("raw planning generation is not contiguous")
            elif snapshot.generation != current.generation or snapshot.sequence <= current.sequence:
                raise RuntimeInvariantError("raw planning publication sequence did not strictly advance")
            self.__current = snapshot
            self.__changed_cursor = _raw_update_envelope_from_snapshot(snapshot)
            self.__last_generation = snapshot.generation
            self.__same_tick_dirty = False
            subscriptions = tuple(self.__subscriptions)
        inactive = tuple(subscription for subscription in subscriptions if not subscription._offer(snapshot))
        if inactive:
            with self.__lock:
                self.__subscriptions.difference_update(inactive)
        return snapshot

    def _publish_changed(self, update: _RawPlanningChangedUpdate) -> _RawPlanningChangedUpdate:
        if type(update) is not _RawPlanningChangedUpdate:
            raise RuntimeInvariantError("raw planning changed publication has an invalid type")
        envelope = update.envelope
        if envelope.run_id != self.__run_id or envelope.plan_digest != self.__plan_digest:
            raise RuntimeInvariantError("raw planning changed publication identity differs from its root")
        with self.__lock:
            if self.__closed or self.__current is None or self.__changed_cursor is None:
                raise RuntimeInvariantError("raw planning root is closed")
            cursor = self.__changed_cursor
            if envelope.generation != cursor.generation:
                raise RuntimeInvariantError("raw planning changed publication generation differs")
            if update.kind != "resync" and (
                envelope.base_sequence != cursor.sequence
                or envelope.sequence < cursor.sequence
                or (envelope.sequence == cursor.sequence and update.kind != "unchanged")
            ):
                raise RuntimeInvariantError("raw planning changed publication is not contiguous")
            if update.kind != "resync":
                self.__changed_cursor = envelope
            self.__native_change_only_supported = update.native_change_only
            subscriptions = tuple(self.__changed_subscriptions)
        inactive = tuple(subscription for subscription in subscriptions if not subscription._offer(update))
        if inactive:
            with self.__lock:
                self.__changed_subscriptions.difference_update(inactive)
        return update

    def _has_live_interest(self) -> bool:
        with self.__lock:
            inactive = tuple(subscription for subscription in self.__subscriptions if subscription.closed)
            self.__subscriptions.difference_update(inactive)
            return bool(self.__subscriptions) and not self.__closed and self.__current is not None

    def _has_changed_interest(self) -> bool:
        with self.__lock:
            inactive = tuple(
                subscription for subscription in self.__changed_subscriptions if subscription.closed
            )
            self.__changed_subscriptions.difference_update(inactive)
            return (
                bool(self.__changed_subscriptions)
                and not self.__closed
                and self.__current is not None
                and self.__changed_cursor is not None
            )

    def _changed_envelope(self, *, generation: int) -> _RawPlanningUpdateEnvelope:
        with self.__lock:
            cursor = self.__changed_cursor
            if (
                self.__closed
                or cursor is None
                or type(generation) is not int
                or cursor.generation != generation
            ):
                raise _RawPlanningUnavailableError("raw planning update is unavailable")
            return cursor

    def _revoke(self, *, reason: str) -> None:
        with self.__lock:
            current = self.__current
            cursor = self.__changed_cursor
            self.__current = None
            self.__changed_cursor = None
            self.__native_change_only_supported = None
            self.__same_tick_dirty = False
            subscriptions = tuple(self.__subscriptions)
            changed_subscriptions = tuple(self.__changed_subscriptions)
            self.__subscriptions.clear()
            self.__changed_subscriptions.clear()
            self.__resources.clear()
            self.__last_read_batch = None
        sequence = 0 if current is None else current.sequence
        for subscription in subscriptions:
            subscription._terminate(resync_required=True, reason=reason, sequence=sequence)
        for subscription in changed_subscriptions:
            subscription._terminate(cursor=cursor, resync_required=True, reason=reason)

    def _revoke_resource_tokens(self) -> None:
        with self.__lock:
            self.__resources.clear()
            self.__last_read_batch = None

    def _close(self) -> None:
        with self.__lock:
            if self.__closed:
                return
            self.__closed = True
            self.__current = None
            self.__changed_cursor = None
            self.__native_change_only_supported = None
            self.__same_tick_dirty = False
            subscriptions = tuple(self.__subscriptions)
            changed_subscriptions = tuple(self.__changed_subscriptions)
            self.__subscriptions.clear()
            self.__changed_subscriptions.clear()
            self.__resources.clear()
            self.__last_read_batch = None
        for subscription in subscriptions:
            subscription._terminate(resync_required=False, reason="root_closed")
        for subscription in changed_subscriptions:
            subscription._terminate(cursor=None, resync_required=False, reason="root_closed")

    def _discard_subscription(self, subscription: _RawPlanningSubscription) -> None:
        with self.__lock:
            self.__subscriptions.discard(subscription)

    def _discard_changed_subscription(self, subscription: _RawPlanningChangedSubscription) -> None:
        with self.__lock:
            self.__changed_subscriptions.discard(subscription)

    def _resource(self, resource: _RawPlanningResource | str, *, generation: int) -> _RawPlanningResource:
        token = resource.token if type(resource) is _RawPlanningResource else resource
        if type(token) is not str or not token or type(generation) is not int or generation <= 0:
            raise _RawPlanningResourceError("lookup", "raw planning resource token is invalid") from None
        with self.__lock:
            retained = self.__resources.get(token)
            current = self.__current
            if (
                self.__closed
                or retained is None
                or current is None
                or retained.generation != generation
                or current.generation != generation
                or current.catalog_revision != retained.catalog_revision
                or current.catalog_content_sha256 != retained.catalog_content_sha256
                or current.geometry_revision != retained.geometry_revision
            ):
                raise _RawPlanningResourceError("stale_generation", "raw planning resource is stale") from None
            return retained

    def _authority_call(self, request: object, *, timeout: float | None) -> object:
        with self.__lock:
            submit = self.__submit_read
            snapshot = self.__runtime_snapshot
            closed = self.__closed
        if submit is None or snapshot is None or closed:
            raise _RawPlanningResourceError("unavailable", "raw planning authority mailbox is unavailable") from None
        try:
            ticket = cast(Any, submit)(request)
            outcome = ticket.result(timeout)
            if type(outcome) is not _AuthorityReadOutcome:
                raise RuntimeInvariantError("authority read returned an invalid outcome")
            current_runtime = snapshot()
            resolved = outcome.resolve(current_runtime)
        except _RawPlanningResourceError:
            raise
        except BaseException as error:
            _scrub(error)
            raise _RawPlanningResourceError("unavailable", _RESOURCE_FAILURE) from None
        if type(resolved) is _AuthorityReadFailure:
            raise _RawPlanningResourceError(resolved.kind.value, resolved.message) from None
        if type(resolved) is not _AuthorityReadSuccess:
            raise _RawPlanningResourceError("integrity", _RESOURCE_FAILURE) from None
        return resolved.value

    def _capture_authority_call(self, request: object, *, timeout: float | None) -> object:
        with self.__lock:
            submit = self.__submit_read
            snapshot = self.__runtime_snapshot
            closed = self.__closed
        if submit is None or snapshot is None or closed:
            raise _RawPlanningUnavailableError("raw planning authority mailbox is unavailable") from None
        try:
            ticket = cast(Any, submit)(request)
            outcome = ticket.result(timeout)
            if type(outcome) is not _AuthorityReadOutcome:
                raise RuntimeInvariantError("authority read returned an invalid outcome")
            current_runtime = snapshot()
            resolved = outcome.resolve(current_runtime)
        except BaseException as error:
            _scrub(error)
            raise _RawPlanningUnavailableError(_CAPTURE_FAILURE) from None
        if type(resolved) is _AuthorityReadFailure:
            raise _RawPlanningUnavailableError(_CAPTURE_FAILURE) from None
        if type(resolved) is not _AuthorityReadSuccess:
            raise _RawPlanningUnavailableError(_CAPTURE_FAILURE) from None
        return resolved.value

    def _capture_changed_authority_call(self, request: object, *, timeout: float | None) -> object:
        return self._capture_authority_call(request, timeout=timeout)

    def _best_effort_close_resources(
        self,
        tokens: tuple[str, ...],
        generation: int,
        timeout: float | None,
    ) -> None:
        if not tokens:
            return
        try:
            self._authority_call(
                _ClosePlanningResourcesRequest(tokens=tokens, generation=generation),
                timeout=timeout,
            )
        except BaseException as error:
            _scrub(error)


class _RawPlanningBridge:
    """Authority participant that alone owns the adapter planning ports."""

    __slots__ = (
        "__active",
        "__capture",
        "__closed",
        "__delta",
        "__last_generation",
        "__lock",
        "__pending",
        "__prepared",
        "__provider_id",
        "__revoke_resources",
        "__root",
        "__update",
        "__world_id",
    )

    def __init__(
        self,
        capture: Callable[[], _PlanningSceneCapture],
        delta: Callable[[int], _PlanningSceneDeltaCapture],
        revoke_resources: Callable[[], None],
        root: _RawPlanningRoot,
        *,
        provider_id: str,
        world_id: str,
        update: Callable[[int], _PlanningSceneChangedCapture] | None = None,
    ) -> None:
        if (
            not callable(capture)
            or not callable(delta)
            or not callable(revoke_resources)
            or type(root) is not _RawPlanningRoot
        ):
            raise RuntimeInvariantError("raw planning bridge dependencies are invalid")
        if update is None:
            owner = getattr(capture, "__self__", None)
            candidate = getattr(owner, "_planning_update", None)
            update = candidate if callable(candidate) else None
        if update is not None and not callable(update):
            raise RuntimeInvariantError("raw planning changed-update dependency is invalid")
        if type(provider_id) is not str or not provider_id or type(world_id) is not str or not world_id:
            raise RuntimeInvariantError("raw planning bridge identity is invalid")
        self.__capture = capture
        self.__delta = delta
        self.__revoke_resources = revoke_resources
        self.__root = root
        self.__update = update
        self.__provider_id = provider_id
        self.__world_id = world_id
        self.__lock = threading.Lock()
        self.__pending: _PlanningSceneCapture | None = None
        self.__prepared = False
        self.__active = False
        self.__closed = False
        self.__last_generation = 0

    def participant_spec(self) -> AuthorityParticipantSpec:
        return AuthorityParticipantSpec(_PARTICIPANT_ID, _PARTICIPANT_ORDER, self)

    def prepare(self, context: AuthorityPrepareContext) -> None:
        if context.run_id != self.__root.run_id:
            raise RuntimeInvariantError("raw planning prepare run identity mismatch")
        with self.__lock:
            if self.__prepared or self.__closed or self.__pending is not None or self.__active:
                raise RuntimeInvariantError("raw planning prepare lifecycle is invalid")
            self.__prepared = True
        captured = self._capture_bounded()
        with self.__lock:
            if self.__closed:
                raise RuntimeInvariantError("raw planning bridge closed during prepare")
            self.__pending = captured

    def generation_started(self, context: AuthorityGenerationStarted) -> None:
        with self.__lock:
            if not self.__prepared or self.__closed or self.__active:
                raise RuntimeInvariantError("raw planning generation-start lifecycle is invalid")
            pending = self.__pending
            self.__pending = None
            last_generation = self.__last_generation
        if context.reason is AuthorityGenerationStartReason.INITIAL:
            if pending is None or last_generation != 0:
                raise RuntimeInvariantError("raw planning initial capture is unavailable")
            captured = pending
        elif context.reason is AuthorityGenerationStartReason.RESET:
            if pending is not None or context.runtime.generation != last_generation + 1:
                raise RuntimeInvariantError("raw planning reset generation is not contiguous")
            captured = self._capture_bounded()
        else:
            raise RuntimeInvariantError("raw planning generation-start reason is invalid")
        snapshot = self._publication_bounded(captured, context.runtime)
        self.__root._publish(snapshot)
        with self.__lock:
            if self.__closed:
                self.__root._revoke(reason="closed")
                raise RuntimeInvariantError("raw planning bridge closed during publication")
            self.__last_generation = snapshot.generation
            self.__active = True

    def before_physics(self, context: AuthorityTickStart) -> None:
        return None

    def after_commit(self, context: AuthorityTickCommit) -> None:
        full_interest = self.__root._has_live_interest()
        changed_interest = self.__root._has_changed_interest()
        if not full_interest and not changed_interest:
            return None
        if changed_interest and self._publish_changed_tick(context.runtime):
            return None
        if not full_interest:
            return None
        previous = self.__root.snapshot(generation=context.runtime.generation)
        try:
            captured_delta = self._delta_bounded(previous.sequence)
        except _PlanningDeltaContinuityFault as error:
            _scrub(error)
            try:
                publication = self._publication_bounded(self._capture_bounded(), context.runtime)
                if publication.sequence <= previous.sequence:
                    raise RuntimeInvariantError(_CAPTURE_FAILURE) from None
                try:
                    self.__revoke_resources()
                finally:
                    self.__root._revoke_resource_tokens()
                self.__root._publish(publication)
            except BaseException as caught:
                _scrub(caught)
                raise RuntimeInvariantError(_CAPTURE_FAILURE) from None
            return None
        api: Any = import_module("unirobosim.api")
        try:
            delta = cast(Any, captured_delta.delta)
            if type(delta) is not api.PlanningSceneDelta:
                raise RuntimeInvariantError("planning delta port returned an invalid value")
            _validate_delta_capture(
                captured_delta,
                delta,
                context.runtime,
                previous,
                provider_id=self.__provider_id,
                world_id=self.__world_id,
            )
            applied = _apply_attested_delta(delta, previous, api)
            if applied is None:
                captured = self._capture_bounded()
                replace_resources = True
            else:
                catalog, state = applied
                captured = _PlanningSceneCapture(
                    catalog=catalog,
                    state=state,
                    provider_id=captured_delta.provider_id,
                    world_id=captured_delta.world_id,
                    generation=captured_delta.generation,
                    tick=captured_delta.tick,
                )
                replace_resources = delta.kind is api.PlanningSceneDeltaKind.STRUCTURAL
            publication = _planning_snapshot(
                captured,
                context.runtime,
                run_id=self.__root.run_id,
                plan_digest=self.__root.plan_digest,
                provider_id=self.__provider_id,
                world_id=self.__world_id,
            )
            if publication.sequence <= previous.sequence:
                raise RuntimeInvariantError("planning publication sequence did not advance")
            if replace_resources:
                try:
                    self.__revoke_resources()
                finally:
                    self.__root._revoke_resource_tokens()
            self.__root._publish(publication)
        except BaseException as error:
            _scrub(error)
            raise RuntimeInvariantError(_CAPTURE_FAILURE) from None
        return None

    def _publish_changed_tick(self, runtime: RuntimeSnapshot) -> bool:
        """Publish K records; return true when a full checkpoint was also published."""

        cursor = self.__root._changed_envelope(generation=runtime.generation)
        checkpoint = self.__root.snapshot(generation=runtime.generation)
        try:
            captured = self._update_bounded(cursor.sequence)
            update = _raw_changed_update(
                captured,
                runtime,
                checkpoint=checkpoint,
                cursor=cursor,
                expected_base_sequence=cursor.sequence,
                run_id=self.__root.run_id,
                plan_digest=self.__root.plan_digest,
                provider_id=self.__provider_id,
                world_id=self.__world_id,
            )
        except _PlanningChangedUnsupported:
            update = _raw_resync_update(
                cursor,
                base_sequence=cursor.sequence,
                native_change_only=False,
            )
        except _PlanningDeltaContinuityFault:
            update = _raw_resync_update(
                cursor,
                base_sequence=cursor.sequence,
                native_change_only=True,
            )

        if update.kind == "structural":
            publication = _raw_structural_checkpoint(update)
            update = replace(update, publication=publication)
            if (
                publication.catalog_revision != checkpoint.catalog_revision
                or publication.catalog_content_sha256 != checkpoint.catalog_content_sha256
                or publication.geometry_revision != checkpoint.geometry_revision
            ):
                try:
                    self.__revoke_resources()
                finally:
                    self.__root._revoke_resource_tokens()
            self.__root._publish_changed(update)
            self.__root._publish(publication)
            return True

        if update.kind == "resync":
            self.__root._publish_changed(update)
            publication = self._publication_bounded(self._capture_bounded(), runtime)
            if (
                publication.catalog_revision != checkpoint.catalog_revision
                or publication.catalog_content_sha256 != checkpoint.catalog_content_sha256
                or publication.geometry_revision != checkpoint.geometry_revision
            ):
                try:
                    self.__revoke_resources()
                finally:
                    self.__root._revoke_resource_tokens()
            self.__root._publish(publication)
            return True

        self.__root._publish_changed(update)
        return False

    def generation_ending(self, context: AuthorityGenerationEnding) -> None:
        failure: BaseException | None = None
        try:
            self.__revoke_resources()
        except BaseException as error:
            failure = error
            _scrub(error)
        finally:
            self.__root._revoke(reason=context.reason.value)
            with self.__lock:
                self.__active = False
                self.__pending = None
        if failure is not None:
            raise RuntimeInvariantError(_RESOURCE_FAILURE) from None

    def close(self, context: AuthorityParticipantClose) -> None:
        failure: BaseException | None = None
        try:
            self.__revoke_resources()
        except BaseException as error:
            failure = error
            _scrub(error)
        finally:
            self.__root._close()
            with self.__lock:
                self.__closed = True
                self.__active = False
                self.__pending = None
        if failure is not None:
            raise RuntimeInvariantError(_RESOURCE_FAILURE) from None

    def _capture_bounded(self) -> _PlanningSceneCapture:
        try:
            captured = self.__capture()
            if type(captured) is not _PlanningSceneCapture:
                raise RuntimeInvariantError("planning capture port returned an invalid value")
            return captured
        except BaseException as error:
            _scrub(error)
            raise RuntimeInvariantError(_CAPTURE_FAILURE) from None

    def _delta_bounded(self, base_sequence: int) -> _PlanningSceneDeltaCapture:
        try:
            captured = self.__delta(base_sequence)
            if type(captured) is not _PlanningSceneDeltaCapture:
                raise RuntimeInvariantError("planning delta port returned an invalid value")
            return captured
        except _PlanningDeltaContinuityFault:
            raise
        except BaseException as error:
            _scrub(error)
            raise RuntimeInvariantError(_CAPTURE_FAILURE) from None

    def _update_bounded(self, base_sequence: int) -> _PlanningSceneChangedCapture:
        update = self.__update
        if update is None:
            raise _PlanningChangedUnsupported("native planning changed-only SPI is unavailable")
        try:
            captured = update(base_sequence)
            if type(captured) is not _PlanningSceneChangedCapture:
                raise RuntimeInvariantError("planning changed-update port returned an invalid value")
            return captured
        except (_PlanningChangedUnsupported, _PlanningDeltaContinuityFault):
            raise
        except BaseException as error:
            _scrub(error)
            raise RuntimeInvariantError(_CAPTURE_FAILURE) from None

    def _publication_bounded(
        self,
        captured: _PlanningSceneCapture,
        runtime: RuntimeSnapshot,
    ) -> _RawPlanningSnapshot:
        try:
            return _planning_snapshot(
                captured,
                runtime,
                run_id=self.__root.run_id,
                plan_digest=self.__root.plan_digest,
                provider_id=self.__provider_id,
                world_id=self.__world_id,
            )
        except BaseException as error:
            _scrub(error)
            raise RuntimeInvariantError(_CAPTURE_FAILURE) from None


@dataclass(frozen=True, slots=True)
class _RawScenePoseSnapshot:
    run_id: str
    generation: int
    sim_tick: int
    sim_time_s: float
    captured_monotonic_ns: int
    state: object


@dataclass(frozen=True, slots=True)
class _CaptureScenePosesRequest:
    operation: ClassVar[str] = "scene.capture_poses"
    root: _RawPlanningRoot
    run_id: str
    plan_digest: str
    provider_id: str
    world_id: str
    generation: int

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> _RawScenePoseSnapshot:
        if self.root.run_id != self.run_id or self.root.plan_digest != self.plan_digest:
            _raise_read_failure("integrity", "pose capture identity is invalid")
        return self.root._capture_poses_on_authority(
            backend, context, provider_id=self.provider_id, world_id=self.world_id, generation=self.generation,
        )


@dataclass(frozen=True, slots=True)
class _CapturePlanningSnapshotRequest:
    operation: ClassVar[str] = "planning_scene.capture"
    root: _RawPlanningRoot
    run_id: str
    plan_digest: str
    provider_id: str
    world_id: str
    generation: int

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> _RawPlanningSnapshot:
        if (
            self.root.run_id != self.run_id
            or self.root.plan_digest != self.plan_digest
            or context.run_id != self.run_id
        ):
            _raise_read_failure("integrity", "planning capture identity is invalid")
        return self.root._capture_on_authority(
            backend,
            context,
            provider_id=self.provider_id,
            world_id=self.world_id,
            generation=self.generation,
        )


@dataclass(frozen=True, slots=True)
class _CapturePlanningChangedRequest:
    operation: ClassVar[str] = "planning_scene.capture_update"
    root: _RawPlanningRoot
    run_id: str
    plan_digest: str
    provider_id: str
    world_id: str
    generation: int
    base_sequence: int

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> _RawPlanningChangedUpdate:
        if (
            self.root.run_id != self.run_id
            or self.root.plan_digest != self.plan_digest
            or context.run_id != self.run_id
        ):
            _raise_read_failure("integrity", "planning update identity is invalid")
        return self.root._capture_update_on_authority(
            backend,
            context,
            provider_id=self.provider_id,
            world_id=self.world_id,
            generation=self.generation,
            base_sequence=self.base_sequence,
        )


@dataclass(frozen=True, slots=True)
class _OpenPlanningResourcesRequest:
    operation: ClassVar[str] = "planning_geometry.open_many"
    requests: tuple[_PlanningResourceRequest, ...]
    catalog: object
    generation: int
    catalog_revision: int

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> _PlanningResourceOpenBatch:
        adapter = _authority_adapter(backend)
        if context.generation != self.generation:
            _raise_read_failure("stale_generation", "planning resource request generation is stale")
        try:
            return adapter._planning_open_resources(
                self.requests,
                self.catalog,
                generation=self.generation,
                catalog_revision=self.catalog_revision,
            )
        except _PlanningResourceFault as error:
            _raise_adapter_failure(error)


@dataclass(frozen=True, slots=True)
class _ReadPlanningResourceRequest:
    operation: ClassVar[str] = "planning_geometry.read"
    token: str
    offset: int
    length: int
    generation: int

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> bytes:
        adapter = _authority_adapter(backend)
        if context.generation != self.generation:
            _raise_read_failure("stale_generation", "planning resource request generation is stale")
        try:
            return adapter._planning_read_resource(
                self.token,
                self.offset,
                self.length,
                generation=self.generation,
            )
        except _PlanningResourceFault as error:
            _raise_adapter_failure(error)


@dataclass(frozen=True, slots=True)
class _ReadPlanningResourcesRequest:
    operation: ClassVar[str] = "planning_geometry.read_many"
    requests: tuple[_PlanningResourceReadRequest, ...]
    generation: int

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> tuple[bytes, ...]:
        adapter = _authority_adapter(backend)
        if context.generation != self.generation:
            _raise_read_failure("stale_generation", "planning resource request generation is stale")
        try:
            return adapter._planning_read_resources(self.requests, generation=self.generation)
        except _PlanningResourceFault as error:
            _raise_adapter_failure(error)


@dataclass(frozen=True, slots=True)
class _ClosePlanningResourcesRequest:
    operation: ClassVar[str] = "planning_geometry.close_many"
    tokens: tuple[str, ...]
    generation: int

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> None:
        adapter = _authority_adapter(backend)
        if context.generation != self.generation:
            _raise_read_failure("stale_generation", "planning resource request generation is stale")
        try:
            adapter._planning_close_resources(self.tokens, generation=self.generation)
        except _PlanningResourceFault as error:
            _raise_adapter_failure(error)


def _planning_snapshot(
    captured: _PlanningSceneCapture,
    runtime: RuntimeSnapshot,
    *,
    run_id: str,
    plan_digest: str,
    provider_id: str,
    world_id: str,
) -> _RawPlanningSnapshot:
    api: Any = import_module("unirobosim.api")
    catalog = cast(Any, captured.catalog)
    state = cast(Any, captured.state)
    native_tick = cast(Any, captured.tick)
    if (
        type(catalog) is not api.PlanningSceneCatalog
        or type(state) is not api.PlanningSceneState
        or type(native_tick) is not api.Tick
    ):
        raise RuntimeInvariantError("planning capture did not return exact Uni values")
    if (
        runtime.run_id != run_id
        or runtime.generation <= 0
        or type(captured.provider_id) is not str
        or type(captured.world_id) is not str
        or captured.provider_id != provider_id
        or captured.world_id != world_id
        or type(captured.generation) is not int
        or captured.generation != runtime.generation
        or type(catalog.provider_id) is not str
        or type(state.provider_id) is not str
        or catalog.provider_id != provider_id
        or state.provider_id != provider_id
        or type(catalog.world_id) is not str
        or type(state.world_id) is not str
        or catalog.world_id != world_id
        or state.world_id != world_id
        or type(catalog.environment_index) is not int
        or type(state.environment_index) is not int
        or catalog.environment_index != 0
        or state.environment_index != 0
        or type(catalog.generation) is not int
        or type(state.generation) is not int
        or catalog.generation != runtime.generation
        or state.generation != runtime.generation
    ):
        raise RuntimeInvariantError("planning capture identity differs from Runtime and Plan")
    if (
        type(native_tick.step_index) is not int
        or not 0 <= native_tick.step_index <= _MAX_COUNTER
        or type(native_tick.sim_time_seconds) is not float
        or not math.isfinite(native_tick.sim_time_seconds)
        or native_tick.sim_time_seconds < 0.0
        or type(state.tick.step_index) is not int
        or not 0 <= state.tick.step_index <= _MAX_COUNTER
        or type(state.tick.sim_time_seconds) is not float
        or not math.isfinite(state.tick.sim_time_seconds)
        or state.tick.sim_time_seconds < 0.0
    ):
        raise RuntimeInvariantError("planning capture tick envelope is invalid")
    native_envelope = (native_tick.step_index, native_tick.sim_time_seconds)
    state_envelope = (state.tick.step_index, state.tick.sim_time_seconds)
    runtime_envelope = (runtime.tick, runtime.sim_time_seconds)
    if native_envelope != state_envelope or state_envelope != runtime_envelope:
        raise RuntimeInvariantError("planning capture tick differs from committed Runtime")
    counters = (
        catalog.catalog_revision,
        catalog.geometry_revision,
        state.sequence,
        state.world_revision,
        state.catalog_revision,
        state.geometry_revision,
        state.transform_revision,
        state.attachment_revision,
    )
    if any(type(value) is not int or not 1 <= value <= _MAX_COUNTER for value in counters):
        raise RuntimeInvariantError("planning capture revisions are invalid")
    if (
        type(catalog.content_sha256) is not str
        or len(catalog.content_sha256) != 64
        or not frozenset(catalog.content_sha256) <= _LOWER_HEX
        or type(state.catalog_content_sha256) is not str
        or state.catalog_revision != catalog.catalog_revision
        or state.geometry_revision != catalog.geometry_revision
        or state.catalog_content_sha256 != catalog.content_sha256
    ):
        raise RuntimeInvariantError("planning capture revision envelope is inconsistent")
    return _RawPlanningSnapshot(
        run_id=run_id,
        plan_digest=plan_digest,
        provider_id=state.provider_id,
        world_id=state.world_id,
        environment_index=state.environment_index,
        generation=state.generation,
        sim_tick=state.tick.step_index,
        sim_time_s=state.tick.sim_time_seconds,
        sequence=state.sequence,
        catalog_revision=state.catalog_revision,
        catalog_content_sha256=state.catalog_content_sha256,
        world_revision=state.world_revision,
        geometry_revision=state.geometry_revision,
        transform_revision=state.transform_revision,
        attachment_revision=state.attachment_revision,
        catalog=catalog,
        state=state,
    )


def _raw_update_envelope_from_snapshot(snapshot: _RawPlanningSnapshot) -> _RawPlanningUpdateEnvelope:
    return _RawPlanningUpdateEnvelope(
        run_id=snapshot.run_id,
        plan_digest=snapshot.plan_digest,
        provider_id=snapshot.provider_id,
        world_id=snapshot.world_id,
        environment_index=snapshot.environment_index,
        generation=snapshot.generation,
        sim_tick=snapshot.sim_tick,
        sim_time_s=snapshot.sim_time_s,
        base_sequence=snapshot.sequence,
        sequence=snapshot.sequence,
        previous_world_revision=snapshot.world_revision,
        world_revision=snapshot.world_revision,
        previous_catalog_revision=snapshot.catalog_revision,
        catalog_revision=snapshot.catalog_revision,
        previous_catalog_content_sha256=snapshot.catalog_content_sha256,
        catalog_content_sha256=snapshot.catalog_content_sha256,
        previous_geometry_revision=snapshot.geometry_revision,
        geometry_revision=snapshot.geometry_revision,
        previous_transform_revision=snapshot.transform_revision,
        transform_revision=snapshot.transform_revision,
        previous_attachment_revision=snapshot.attachment_revision,
        attachment_revision=snapshot.attachment_revision,
    )


def _raw_unchanged_update(
    cursor: _RawPlanningUpdateEnvelope,
    *,
    native_change_only: bool,
) -> _RawPlanningChangedUpdate:
    envelope = replace(
        cursor,
        base_sequence=cursor.sequence,
        previous_world_revision=cursor.world_revision,
        previous_catalog_revision=cursor.catalog_revision,
        previous_catalog_content_sha256=cursor.catalog_content_sha256,
        previous_geometry_revision=cursor.geometry_revision,
        previous_transform_revision=cursor.transform_revision,
        previous_attachment_revision=cursor.attachment_revision,
    )
    return _RawPlanningChangedUpdate(
        envelope=envelope,
        kind="unchanged",
        native_change_only=native_change_only,
    )


def _raw_resync_update(
    cursor: _RawPlanningUpdateEnvelope,
    *,
    base_sequence: int,
    native_change_only: bool,
) -> _RawPlanningChangedUpdate:
    envelope = replace(
        cursor,
        base_sequence=base_sequence,
        previous_world_revision=cursor.world_revision,
        previous_catalog_revision=cursor.catalog_revision,
        previous_catalog_content_sha256=None,
        catalog_content_sha256=None,
        previous_geometry_revision=cursor.geometry_revision,
        previous_transform_revision=cursor.transform_revision,
        previous_attachment_revision=cursor.attachment_revision,
    )
    return _RawPlanningChangedUpdate(
        envelope=envelope,
        kind="resync",
        resync_required=True,
        native_change_only=native_change_only,
    )


def _terminal_changed_update(
    cursor: _RawPlanningUpdateEnvelope,
    reason: str,
) -> _RawPlanningChangedUpdate:
    return replace(
        _raw_resync_update(
            cursor,
            base_sequence=cursor.sequence,
            native_change_only=False,
        ),
        terminal=True,
        reason=reason,
    )


def _raw_changed_update(
    captured: _PlanningSceneChangedCapture,
    runtime: RuntimeSnapshot,
    *,
    checkpoint: _RawPlanningSnapshot,
    cursor: _RawPlanningUpdateEnvelope,
    expected_base_sequence: int,
    run_id: str,
    plan_digest: str,
    provider_id: str,
    world_id: str,
) -> _RawPlanningChangedUpdate:
    api: Any = import_module("unirobosim.api")
    value = cast(Any, captured.value)
    tick = cast(Any, captured.tick)
    if (
        type(captured) is not _PlanningSceneChangedCapture
        or captured.native_change_only is not True
        or type(value) is not api.PlanningSceneUpdate
        or type(tick) is not api.Tick
        or captured.provider_id != provider_id
        or captured.world_id != world_id
        or captured.generation != runtime.generation
        or value.provider_id != provider_id
        or value.world_id != world_id
        or value.environment_index != 0
        or value.generation != runtime.generation
        or value.base_sequence != expected_base_sequence
        or value.tick != tick
        or (tick.step_index, tick.sim_time_seconds) != (runtime.tick, runtime.sim_time_seconds)
    ):
        raise RuntimeInvariantError("planning update identity or tick is invalid")
    envelope = _RawPlanningUpdateEnvelope(
        run_id=run_id,
        plan_digest=plan_digest,
        provider_id=provider_id,
        world_id=world_id,
        environment_index=value.environment_index,
        generation=value.generation,
        sim_tick=tick.step_index,
        sim_time_s=tick.sim_time_seconds,
        base_sequence=value.base_sequence,
        sequence=value.sequence,
        previous_world_revision=value.previous_world_revision,
        world_revision=value.world_revision,
        previous_catalog_revision=value.previous_catalog_revision,
        catalog_revision=value.catalog_revision,
        previous_catalog_content_sha256=value.previous_catalog_content_sha256,
        catalog_content_sha256=value.catalog_content_sha256,
        previous_geometry_revision=value.previous_geometry_revision,
        geometry_revision=value.geometry_revision,
        previous_transform_revision=value.previous_transform_revision,
        transform_revision=value.transform_revision,
        previous_attachment_revision=value.previous_attachment_revision,
        attachment_revision=value.attachment_revision,
    )
    _validate_native_changed_closure(value, checkpoint, cursor, api)
    state_patch = value.state_patch
    attachment_patch = value.attachment_patch
    return _RawPlanningChangedUpdate(
        envelope=envelope,
        kind=value.kind.value,
        state_patch=(
            None
            if state_patch is None
            else _RawPlanningStatePatch(
                state_patch.entities,
                state_patch.links,
                state_patch.frames,
                state_patch.articulations,
                state_patch.geometry_transforms,
            )
        ),
        attachment_patch=(
            None
            if attachment_patch is None
            else _RawPlanningAttachmentPatch(
                attachment_patch.upserted,
                attachment_patch.removed_ids,
            )
        ),
        catalog=value.catalog,
        state=value.state,
        resync_required=value.resync_required,
        native_change_only=True,
    )


def _validate_native_changed_closure(
    value: Any,
    checkpoint: _RawPlanningSnapshot,
    cursor: _RawPlanningUpdateEnvelope,
    api: Any,
) -> None:
    """Close the constant-size update envelope without rewalking K records."""

    kind = value.kind
    if type(kind) is not api.PlanningSceneUpdateKind:
        raise RuntimeInvariantError("planning native update kind is invalid")
    state_patch = value.state_patch
    attachment_patch = value.attachment_patch
    if state_patch is not None and type(state_patch) is not api.PlanningSceneStatePatch:
        raise RuntimeInvariantError("planning native state patch is invalid")
    if attachment_patch is not None and type(attachment_patch) is not api.PlanningSceneAttachmentPatch:
        raise RuntimeInvariantError("planning native attachment patch is invalid")
    if type(value.resync_required) is not bool:
        raise RuntimeInvariantError("planning native update resync flag is invalid")

    revision_pairs = (
        (value.previous_world_revision, value.world_revision),
        (value.previous_catalog_revision, value.catalog_revision),
        (value.previous_geometry_revision, value.geometry_revision),
        (value.previous_transform_revision, value.transform_revision),
        (value.previous_attachment_revision, value.attachment_revision),
    )
    if (
        type(value.base_sequence) is not int
        or type(value.sequence) is not int
        or value.base_sequence <= 0
        or value.sequence <= 0
        or any(
            type(previous) is not int
            or type(current) is not int
            or previous <= 0
            or current < previous
            for previous, current in revision_pairs
        )
    ):
        raise RuntimeInvariantError("planning native update revision envelope is invalid")

    if value.kind is not api.PlanningSceneUpdateKind.RESYNC and (
        value.base_sequence != cursor.sequence
        or value.previous_world_revision != cursor.world_revision
        or value.previous_catalog_revision != cursor.catalog_revision
        or value.previous_catalog_content_sha256 != cursor.catalog_content_sha256
        or value.previous_geometry_revision != cursor.geometry_revision
        or value.previous_transform_revision != cursor.transform_revision
        or value.previous_attachment_revision != cursor.attachment_revision
    ):
        raise RuntimeInvariantError("planning native update previous revision cursor is invalid")

    static_unchanged = (
        value.catalog_revision == checkpoint.catalog_revision
        and value.catalog_content_sha256 == checkpoint.catalog_content_sha256
        and value.geometry_revision == checkpoint.geometry_revision
    )
    if kind is api.PlanningSceneUpdateKind.UNCHANGED:
        valid = (
            state_patch is None
            and attachment_patch is None
            and value.catalog is None
            and value.state is None
            and not value.resync_required
            and static_unchanged
            and value.attachment_revision == value.previous_attachment_revision
            and (
                (
                    value.sequence == value.base_sequence
                    and all(previous == current for previous, current in revision_pairs)
                )
                or (
                    value.sequence > value.base_sequence
                    and value.world_revision > value.previous_world_revision
                )
            )
        )
    elif kind is api.PlanningSceneUpdateKind.STATE_PATCH:
        valid = (
            state_patch is not None
            and not state_patch.empty
            and attachment_patch is None
            and value.catalog is None
            and value.state is None
            and not value.resync_required
            and static_unchanged
            and value.sequence > value.base_sequence
            and value.world_revision > value.previous_world_revision
            and value.transform_revision > value.previous_transform_revision
            and value.attachment_revision == value.previous_attachment_revision
        )
    elif kind is api.PlanningSceneUpdateKind.ATTACHMENT_PATCH:
        valid = (
            attachment_patch is not None
            and not attachment_patch.empty
            and (state_patch is None or not state_patch.empty)
            and value.catalog is None
            and value.state is None
            and not value.resync_required
            and static_unchanged
            and value.sequence > value.base_sequence
            and value.world_revision > value.previous_world_revision
            and value.attachment_revision > value.previous_attachment_revision
            and (
                value.transform_revision > value.previous_transform_revision
            )
            is (state_patch is not None)
        )
    elif kind is api.PlanningSceneUpdateKind.STRUCTURAL:
        valid = (
            state_patch is None
            and attachment_patch is None
            and type(value.catalog) is api.PlanningSceneCatalog
            and type(value.state) is api.PlanningSceneState
            and not value.resync_required
            and value.sequence > value.base_sequence
            and value.world_revision > value.previous_world_revision
            and value.catalog_revision > value.previous_catalog_revision
            and value.catalog.catalog_revision == value.catalog_revision
            and value.catalog.geometry_revision == value.geometry_revision
            and value.catalog.content_sha256 == value.catalog_content_sha256
            and value.state.sequence == value.sequence
            and value.state.world_revision == value.world_revision
            and value.state.catalog_revision == value.catalog_revision
            and value.state.geometry_revision == value.geometry_revision
            and value.state.transform_revision == value.transform_revision
            and value.state.attachment_revision == value.attachment_revision
            and value.state.catalog_content_sha256 == value.catalog_content_sha256
        )
    else:
        valid = (
            kind is api.PlanningSceneUpdateKind.RESYNC
            and state_patch is None
            and attachment_patch is None
            and value.catalog is None
            and value.state is None
            and value.resync_required
            and value.catalog_content_sha256 is None
        )
    if not valid:
        raise RuntimeInvariantError("planning native update payload does not match its kind")


def _raw_structural_checkpoint(update: _RawPlanningChangedUpdate) -> _RawPlanningSnapshot:
    envelope = update.envelope
    if update.kind != "structural" or update.catalog is None or update.state is None:
        raise RuntimeInvariantError("planning structural update is incomplete")
    return _RawPlanningSnapshot(
        run_id=envelope.run_id,
        plan_digest=envelope.plan_digest,
        provider_id=envelope.provider_id,
        world_id=envelope.world_id,
        environment_index=envelope.environment_index,
        generation=envelope.generation,
        sim_tick=envelope.sim_tick,
        sim_time_s=envelope.sim_time_s,
        sequence=envelope.sequence,
        catalog_revision=envelope.catalog_revision,
        catalog_content_sha256=cast(str, envelope.catalog_content_sha256),
        world_revision=envelope.world_revision,
        geometry_revision=envelope.geometry_revision,
        transform_revision=envelope.transform_revision,
        attachment_revision=envelope.attachment_revision,
        catalog=update.catalog,
        state=update.state,
    )


def _validate_delta_capture(
    captured: _PlanningSceneDeltaCapture,
    delta: Any,
    runtime: RuntimeSnapshot,
    previous: _RawPlanningSnapshot,
    *,
    provider_id: str,
    world_id: str,
) -> None:
    api: Any = import_module("unirobosim.api")
    native_tick = cast(Any, captured.tick)
    if type(native_tick) is not api.Tick:
        raise RuntimeInvariantError("planning delta native tick is invalid")
    if (
        captured.provider_id != provider_id
        or captured.world_id != world_id
        or captured.generation != runtime.generation
        or delta.provider_id != provider_id
        or delta.world_id != world_id
        or delta.environment_index != 0
        or delta.generation != runtime.generation
        or delta.base_sequence != previous.sequence
        or native_tick != delta.tick
        or (native_tick.step_index, native_tick.sim_time_seconds) != (runtime.tick, runtime.sim_time_seconds)
    ):
        raise RuntimeInvariantError("planning delta identity or continuity is invalid")
    if delta.kind is api.PlanningSceneDeltaKind.RESYNC:
        return
    if (
        delta.previous_world_revision != previous.world_revision
        or delta.previous_catalog_revision != previous.catalog_revision
        or delta.previous_catalog_content_sha256 != previous.catalog_content_sha256
        or delta.previous_geometry_revision != previous.geometry_revision
        or delta.previous_transform_revision != previous.transform_revision
        or delta.previous_attachment_revision != previous.attachment_revision
    ):
        raise RuntimeInvariantError("planning delta revision continuity is invalid")


def _apply_attested_delta(
    delta: Any,
    previous: _RawPlanningSnapshot,
    api: Any,
) -> tuple[object, object] | None:
    """Apply an exact in-process Uni delta without revalidating the whole graph."""

    if delta.kind is api.PlanningSceneDeltaKind.RESYNC:
        return None
    if delta.kind is api.PlanningSceneDeltaKind.STRUCTURAL:
        # PlanningSceneDelta validated this new static revision at construction.
        return delta.catalog, delta.state
    if delta.kind is api.PlanningSceneDeltaKind.STATE:
        # The catalog attestation is unchanged and the exact state carries the
        # already checked revision envelope.
        return previous.catalog, delta.state
    return previous.catalog, replace(
        cast(Any, previous.state),
        tick=delta.tick,
        sequence=delta.sequence,
        world_revision=delta.world_revision,
        catalog_revision=delta.catalog_revision,
        geometry_revision=delta.geometry_revision,
        catalog_content_sha256=delta.catalog_content_sha256,
        transform_revision=delta.transform_revision,
        attachment_revision=delta.attachment_revision,
        attachments=delta.attachments,
    )


def _publication_update(snapshot: _RawPlanningSnapshot) -> _RawPlanningUpdate:
    return _RawPlanningUpdate(
        publication=snapshot,
        generation=snapshot.generation,
        sequence=snapshot.sequence,
        resync_required=False,
        terminal=False,
        reason="publication",
    )


def _terminal_update(generation: int, sequence: int, reason: str) -> _RawPlanningUpdate:
    return _RawPlanningUpdate(
        publication=None,
        generation=generation,
        sequence=sequence,
        resync_required=True,
        terminal=True,
        reason=reason,
    )


def _subscription_timeout(value: float | None) -> float | None:
    if value is None:
        return None
    if type(value) not in {int, float} or isinstance(value, bool):
        raise TypeError("raw planning subscription timeout must be a number or None")
    timeout = float(value)
    if not math.isfinite(timeout) or timeout < 0.0:
        raise ValueError("raw planning subscription timeout must be finite and non-negative")
    return timeout


def _authority_adapter(backend: RuntimeBackend) -> _UniRoboSimAdapter:
    if type(backend) is not _UniRoboSimAdapter:
        _raise_read_failure("unavailable", "planning resource authority backend is unavailable")
    return backend


def _raise_adapter_failure(error: _PlanningResourceFault) -> NoReturn:
    kind = error.kind
    message = str(error)
    _scrub(error)
    _raise_read_failure(kind, message)


def _raise_read_failure(kind: str, message: str) -> NoReturn:
    kinds = {
        "lookup": _AuthorityReadFailureKind.LOOKUP,
        "representation": _AuthorityReadFailureKind.REPRESENTATION,
        "unavailable": _AuthorityReadFailureKind.UNAVAILABLE,
        "integrity": _AuthorityReadFailureKind.INTEGRITY,
        "stale_generation": _AuthorityReadFailureKind.STALE_GENERATION,
    }
    failure_kind = kinds.get(kind, _AuthorityReadFailureKind.UNAVAILABLE)
    if type(message) is not str or not message:
        message = _RESOURCE_FAILURE
    raise _ExpectedAuthorityReadFailure(_AuthorityReadFailure(failure_kind, message)) from None


def _scrub(error: BaseException) -> None:
    try:
        error.__traceback__ = None
        error.__cause__ = None
        error.__context__ = None
    except BaseException:
        return


__all__: tuple[str, ...] = ()
