"""Demand-only publication of detached UniRoboSim planning values."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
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
    _PlanningDeltaContinuityFault,
    _PlanningResourceFault,
    _PlanningResourceOpen,
    _PlanningSceneCapture,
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
    """One complete immutable Uni catalog/state publication."""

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


class _RawPlanningRoot:
    """Thread-safe detached publications plus private authority-read requests."""

    __slots__ = (
        "__closed",
        "__current",
        "__last_generation",
        "__lock",
        "__plan_digest",
        "__resources",
        "__run_id",
        "__runtime_snapshot",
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
        self.__last_generation = 0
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
        """Open one native resource through the generation-pinned authority mailbox."""

        if (
            type(geometry_id) is not str
            or not geometry_id
            or type(generation) is not int
            or generation <= 0
            or type(catalog_revision) is not int
            or catalog_revision <= 0
            or type(sha256) is not str
            or len(sha256) != 64
            or not frozenset(sha256) <= _LOWER_HEX
        ):
            raise _RawPlanningResourceError("integrity", "raw planning resource request is invalid") from None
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
        opened = self._authority_call(
            _OpenPlanningResourceRequest(
                geometry_id=geometry_id,
                representation=representation,
                catalog=catalog,
                generation=generation,
                catalog_revision=catalog_revision,
                sha256=sha256,
            ),
            timeout=timeout,
        )
        if type(opened) is not _PlanningResourceOpen:
            raise _RawPlanningResourceError("integrity", _RESOURCE_FAILURE) from None
        opened = cast(_PlanningResourceOpen, opened)
        api: Any = import_module("unirobosim.api")
        descriptor = cast(Any, opened.descriptor)
        try:
            if type(opened.token) is not str or not opened.token:
                raise RuntimeInvariantError("planning resource token is invalid")
            if type(descriptor) is not api.PlanningGeometryResourceDescriptor:
                raise RuntimeInvariantError("planning resource descriptor is invalid")
            descriptor.validate_against(catalog)
            if (
                descriptor.generation != generation
                or descriptor.catalog_revision != catalog_revision
                or descriptor.catalog_content_sha256 != catalog_digest
                or descriptor.geometry_revision != geometry_revision
                or descriptor.geometry_id != geometry_id
                or descriptor.representation is not representation
                or descriptor.sha256 != sha256
                or descriptor.byte_size > _MAX_RESOURCE_BYTES
            ):
                raise RuntimeInvariantError("planning resource descriptor closure failed")
        except BaseException as error:
            _scrub(error)
            self._best_effort_close(opened.token, generation, timeout)
            raise _RawPlanningResourceError("integrity", _RESOURCE_FAILURE) from None
        resource = _RawPlanningResource(
            token=opened.token,
            generation=generation,
            catalog_revision=catalog_revision,
            catalog_content_sha256=catalog_digest,
            geometry_revision=geometry_revision,
            geometry_id=geometry_id,
            representation=representation,
            sha256=sha256,
            descriptor=descriptor,
        )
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
                self.__resources[resource.token] = resource
        if stale:
            self._best_effort_close(resource.token, generation, timeout)
            raise _RawPlanningResourceError("stale_generation", "raw planning resource catalog changed") from None
        return resource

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

    def close_resource(
        self,
        resource: _RawPlanningResource | str,
        *,
        generation: int,
        timeout: float | None = None,
    ) -> None:
        """Idempotently close one opaque native lease through authority."""

        token = resource.token if type(resource) is _RawPlanningResource else resource
        if type(token) is not str or not token or type(generation) is not int or generation <= 0:
            raise _RawPlanningResourceError("lookup", "raw planning resource token is invalid") from None
        with self.__lock:
            retained = self.__resources.get(token)
            if retained is None:
                return
            if retained.generation != generation:
                raise _RawPlanningResourceError(
                    "stale_generation", "raw planning resource generation is stale"
                ) from None
        self._authority_call(_ClosePlanningResourceRequest(token=token, generation=generation), timeout=timeout)
        with self.__lock:
            self.__resources.pop(token, None)

    def close(self, timeout: float | None = None) -> None:
        """Close detached state and make a bounded attempt to close native tokens."""

        with self.__lock:
            if self.__closed:
                return
            resources = tuple(self.__resources.values())
        failures: list[_RawPlanningResourceError] = []
        for resource in resources:
            try:
                self.close_resource(resource, generation=resource.generation, timeout=timeout)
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
        if context.tick == current.sim_tick and context.sim_time_seconds == current.sim_time_s:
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
            self.__last_generation = snapshot.generation
            subscriptions = tuple(self.__subscriptions)
        inactive = tuple(subscription for subscription in subscriptions if not subscription._offer(snapshot))
        if inactive:
            with self.__lock:
                self.__subscriptions.difference_update(inactive)
        return snapshot

    def _has_live_interest(self) -> bool:
        with self.__lock:
            inactive = tuple(subscription for subscription in self.__subscriptions if subscription.closed)
            self.__subscriptions.difference_update(inactive)
            return bool(self.__subscriptions) and not self.__closed and self.__current is not None

    def _revoke(self, *, reason: str) -> None:
        with self.__lock:
            current = self.__current
            self.__current = None
            subscriptions = tuple(self.__subscriptions)
            self.__subscriptions.clear()
            self.__resources.clear()
        sequence = 0 if current is None else current.sequence
        for subscription in subscriptions:
            subscription._terminate(resync_required=True, reason=reason, sequence=sequence)

    def _revoke_resource_tokens(self) -> None:
        with self.__lock:
            self.__resources.clear()

    def _close(self) -> None:
        with self.__lock:
            if self.__closed:
                return
            self.__closed = True
            self.__current = None
            subscriptions = tuple(self.__subscriptions)
            self.__subscriptions.clear()
            self.__resources.clear()
        for subscription in subscriptions:
            subscription._terminate(resync_required=False, reason="root_closed")

    def _discard_subscription(self, subscription: _RawPlanningSubscription) -> None:
        with self.__lock:
            self.__subscriptions.discard(subscription)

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

    def _best_effort_close(self, token: str, generation: int, timeout: float | None) -> None:
        try:
            self._authority_call(_ClosePlanningResourceRequest(token=token, generation=generation), timeout=timeout)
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
    ) -> None:
        if (
            not callable(capture)
            or not callable(delta)
            or not callable(revoke_resources)
            or type(root) is not _RawPlanningRoot
        ):
            raise RuntimeInvariantError("raw planning bridge dependencies are invalid")
        if type(provider_id) is not str or not provider_id or type(world_id) is not str or not world_id:
            raise RuntimeInvariantError("raw planning bridge identity is invalid")
        self.__capture = capture
        self.__delta = delta
        self.__revoke_resources = revoke_resources
        self.__root = root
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
        if not self.__root._has_live_interest():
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
            try:
                applied = delta.apply(previous.catalog, previous.state)
            except api.PlanningSceneDeltaContinuityError:
                applied = None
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
class _OpenPlanningResourceRequest:
    operation: ClassVar[str] = "planning_geometry.open"
    geometry_id: str
    representation: object
    catalog: object
    generation: int
    catalog_revision: int
    sha256: str

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> _PlanningResourceOpen:
        adapter = _authority_adapter(backend)
        if context.generation != self.generation:
            _raise_read_failure("stale_generation", "planning resource request generation is stale")
        try:
            return adapter._planning_open_resource(
                self.geometry_id,
                self.representation,
                self.catalog,
                generation=self.generation,
                catalog_revision=self.catalog_revision,
                sha256=self.sha256,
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
class _ClosePlanningResourceRequest:
    operation: ClassVar[str] = "planning_geometry.close"
    token: str
    generation: int

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> None:
        adapter = _authority_adapter(backend)
        if context.generation != self.generation:
            _raise_read_failure("stale_generation", "planning resource request generation is stale")
        try:
            adapter._planning_close_resource(self.token, generation=self.generation)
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
    api.PlanningSceneState.validate_against(state, catalog)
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
