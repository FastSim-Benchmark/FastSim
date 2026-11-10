"""Optional bridge to Runtime's native pause/resume and chunk idle boundary.

No alternate physics loop lives here.  Execution is admitted by ordinary Control
and stops through its existing PAUSE_AT_BOUNDARY post-commit directive.
"""

from __future__ import annotations

import asyncio
import math
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, TypeVar

from fastsim.api.physics_pause import (
    PHYSICS_PAUSE_SERVICE_ID,
    PhysicsPauseError,
    PhysicsPauseLease,
    PhysicsPauseSnapshot,
)
from fastsim.control import ControlService
from fastsim.runtime import RuntimeService, RuntimeState
from fastsim.runtime.observations import Freshness

_T = TypeVar("_T")


class _PauseOwner(Protocol):
    def _owns_session(self, session_id: str) -> bool: ...


class _RevocationPort(Protocol):
    @property
    def active(self) -> bool: ...

    def require_active(self, service_id: str) -> None: ...


async def _native(call: Callable[[], _T]) -> _T:
    """A cancelled await must still settle the already submitted native call."""

    task = asyncio.create_task(asyncio.to_thread(call))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        task.result()
        raise


def _timeout(value: float) -> float:
    if type(value) not in {int, float} or not math.isfinite(value) or value <= 0:
        raise ValueError("physics pause timeout must be finite and positive")
    return float(value)


@dataclass(slots=True)
class _LeaseRecord:
    owner: _PauseOwner
    lease: PhysicsPauseLease
    revision: int = -1
    owns_pause: bool = False
    executing: tuple[str, str] | None = None


class NativePhysicsPauseRoot:
    """One exclusive inference owner per Run; accessible only through grants."""

    def __init__(self, runtime: RuntimeService, control: ControlService) -> None:
        self._runtime = runtime
        self._control = control
        self._lock = asyncio.Lock()
        self._record: _LeaseRecord | None = None

    def _snapshot(self, record: _LeaseRecord) -> PhysicsPauseSnapshot:
        current = self._runtime.snapshot
        if current.run_id != record.lease.run_id or current.generation != record.lease.generation:
            raise PhysicsPauseError("physics pause lease belongs to a previous run or generation")
        if self._runtime._inference_pause_revision != record.revision:
            raise PhysicsPauseError("an explicit pause superseded the inference lease")
        if current.state is not RuntimeState.PAUSED:
            raise PhysicsPauseError("native physics is not paused at the inference boundary")
        return PhysicsPauseSnapshot(current.run_id, current.generation, current.tick, current.sim_time_seconds)

    def _require(self, owner: _PauseOwner, lease: PhysicsPauseLease) -> _LeaseRecord:
        record = self._record
        if record is None or record.owner is not owner or record.lease is not lease:
            raise PhysicsPauseError("physics pause lease is not owned by this grant")
        return record

    async def acquire(
        self, owner: _PauseOwner, channels: tuple[str, ...], generation: int | None, timeout_s: float,
    ) -> PhysicsPauseLease:
        timeout_s = _timeout(timeout_s)
        deadline = time.monotonic() + timeout_s
        async with self._lock:
            if self._record is not None:
                raise PhysicsPauseError("another inference pause lease is active")
            before = self._runtime.snapshot
            # Plugin start hooks run before Runtime.start(). The model worker
            # can reach this service while those hooks are still settling; it
            # must yield to the application owner rather than fail or block it.
            while before.state in {RuntimeState.READY, RuntimeState.STARTING}:
                if generation is not None and (type(generation) is not int or generation != before.generation):
                    raise PhysicsPauseError("inference generation changed before runtime startup")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise PhysicsPauseError("native runtime did not start before the inference pause deadline")
                await asyncio.sleep(min(0.001, remaining))
                before = self._runtime.snapshot
            if before.state is not RuntimeState.RUNNING:
                raise PhysicsPauseError("inference cannot acquire an already paused or inactive runtime")
            if self._control._native_pause_has_work:
                raise PhysicsPauseError("inference pause acquisition requires no admitted or active chunk")
            if generation is not None and (type(generation) is not int or generation != before.generation):
                raise PhysicsPauseError("inference generation changed before pause acquisition")
            registered = {descriptor.key.value for descriptor in self._runtime.observations.descriptors}
            if not set(channels) <= registered:
                raise PhysicsPauseError("an inference observation channel is not registered in this runtime")
            lease = PhysicsPauseLease(
                before.run_id, before.generation, before.tick, before.sim_time_seconds, channels, uuid.uuid4().hex,
            )
            record = _LeaseRecord(owner, lease)
            self._record = record

            def pause():
                snapshot, record.revision, record.owns_pause = self._runtime._pause_for_inference(
                    max(0.0, deadline - time.monotonic()),
                )
                return snapshot

            try:
                await _native(pause)
                if not record.owns_pause:
                    raise PhysicsPauseError("an existing explicit pause has precedence over inference")
                self._snapshot(record)
                aligned = await self._align(record, channels, deadline)
                lease = PhysicsPauseLease(
                    aligned.run_id, aligned.generation, aligned.tick, aligned.sim_time_s, channels, lease.lease_id,
                )
                record.lease = lease
                return lease
            except BaseException:
                try:
                    await self._release_record(record)
                finally:
                    self._record = None
                raise

    def _observations_ready(self, record: _LeaseRecord, channels: tuple[str, ...]) -> bool:
        current = self._snapshot(record)
        observation = self._runtime.observations.snapshot(current.tick, generation=current.generation)
        ready = True
        for channel in channels:
            sample = observation.values.get(channel)
            if sample is not None and sample.freshness is Freshness.ERROR:
                raise PhysicsPauseError(f"required inference observation failed: {channel}")
            ready = ready and sample is not None and sample.freshness is Freshness.FRESH and sample.value is not None
        return ready

    async def _align(
        self, record: _LeaseRecord, channels: tuple[str, ...], deadline: float,
    ) -> PhysicsPauseSnapshot:
        if self._control._native_pause_has_work:
            raise PhysicsPauseError("inference observation alignment requires no admitted or active chunk")
        while not self._observations_ready(record, channels):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PhysicsPauseError("inference observations were not ready before the pause deadline")
            # This is an explicit observation-alignment phase, outside inference.
            # Every warmup tick follows the native single-step path and remains
            # visible in the simulation clock, Record, and Mission evaluation.
            await _native(lambda timeout=remaining: self._runtime._step_for_inference(
                record.revision, record.lease.generation, timeout,
            ))
            self._snapshot(record)
        return self._snapshot(record)

    async def align(
        self, owner: _PauseOwner, lease: PhysicsPauseLease, channels: tuple[str, ...], timeout_s: float,
    ) -> PhysicsPauseSnapshot:
        timeout_s = _timeout(timeout_s)
        async with self._lock:
            record = self._require(owner, lease)
            return await self._align(record, channels, time.monotonic() + timeout_s)

    async def snapshot(self, owner: _PauseOwner, lease: PhysicsPauseLease) -> PhysicsPauseSnapshot:
        async with self._lock:
            return self._snapshot(self._require(owner, lease))

    async def execute(
        self, owner: _PauseOwner, lease: PhysicsPauseLease, session_id: str, chunk_id: str, timeout_s: float,
    ) -> PhysicsPauseSnapshot:
        timeout_s = _timeout(timeout_s)
        async with self._lock:
            record = self._require(owner, lease)
            self._snapshot(record)
            ticket = self._control._native_pause_execution_ticket(session_id, chunk_id)
            record.executing = (session_id, chunk_id)
            deadline = time.monotonic() + timeout_s
            try:
                if ticket.generation != lease.generation:
                    raise PhysicsPauseError("admitted chunk belongs to another generation")
                await _native(lambda: self._runtime._resume_after_inference(
                    record.revision, lease.generation, timeout_s,
                ))
                if self._runtime._inference_pause_revision != record.revision:
                    raise PhysicsPauseError("an explicit pause superseded inference before execution")
                result = await ticket.async_result(max(0.0, deadline - time.monotonic()))
                # The ticket is published during after_commit, immediately
                # before Runtime applies the native idle-pause directive.
                while self._runtime.snapshot.state in {RuntimeState.RUNNING, RuntimeState.PAUSING}:
                    if time.monotonic() >= deadline:
                        raise PhysicsPauseError("admitted chunk did not reach its native pause boundary")
                    await asyncio.sleep(0)
                boundary = self._snapshot(record)
                if result.finished_tick != boundary.tick:
                    raise PhysicsPauseError("physics advanced beyond the chunk terminal commit")
                record.executing = None
                return boundary
            except BaseException:
                try:
                    if self._runtime.snapshot.state is RuntimeState.RUNNING:
                        await _native(lambda: self._runtime._pause_for_inference(5.0))
                    await self._control._native_pause_cancel(session_id, chunk_id, 5.0)
                finally:
                    record.executing = None
                raise
            finally:
                self._control._native_pause_execution_finish(session_id, chunk_id)

    async def _release_record(self, record: _LeaseRecord) -> None:
        current = self._runtime.snapshot
        # A caller can be cancelled after admission but before execute(). Never
        # resume a queued action merely because its inference lease is released.
        for session_id, chunk_id in self._control._native_pause_pending_chunks():
            if not record.owner._owns_session(session_id):
                raise PhysicsPauseError("another session has work at the inference release boundary")
            await self._control._native_pause_cancel(session_id, chunk_id, 5.0)
        if (
            record.owns_pause
            and record.executing is None
            and not self._control._native_pause_completing
            and current.state is RuntimeState.PAUSED
            and current.generation == record.lease.generation
            and self._runtime._inference_pause_revision == record.revision
        ):
            await _native(lambda: self._runtime._resume_after_inference(record.revision, current.generation, 5.0))

    async def release(self, owner: _PauseOwner, lease: PhysicsPauseLease) -> None:
        async with self._lock:
            record = self._require(owner, lease)
            try:
                await self._release_record(record)
            finally:
                self._record = None


class ScopedPhysicsPauseGrant:
    def __init__(
        self, root: NativePhysicsPauseRoot, token: _RevocationPort,
        control_grant: _PauseOwner, channels: tuple[str, ...],
    ) -> None:
        self._root = root
        self._token = token
        self._control = control_grant
        self._channels = frozenset(channels)
        self._lease: PhysicsPauseLease | None = None
        self._released: PhysicsPauseLease | None = None
        self._pending: set[asyncio.Task[object]] = set()
        self._release_lock = asyncio.Lock()

    @property
    def service_id(self) -> str:
        return PHYSICS_PAUSE_SERVICE_ID

    def _owns_session(self, session_id: str) -> bool:
        return self._control._owns_session(session_id)

    async def acquire(
        self, observation_channels: tuple[str, ...], *, generation: int | None = None, timeout_s: float = 30.0,
    ) -> PhysicsPauseLease:
        self._token.require_active(self.service_id)
        if (
            type(observation_channels) is not tuple
            or any(type(channel) is not str for channel in observation_channels)
            or len(set(observation_channels)) != len(observation_channels)
            or not set(observation_channels) <= self._channels
        ):
            raise PhysicsPauseError("inference observations exceed this grant's scope")
        task = asyncio.current_task()
        if task is None:
            raise PhysicsPauseError("native inference pause requires an asyncio Task")
        self._pending.add(task)
        try:
            lease = await self._root.acquire(self, observation_channels, generation, timeout_s)
            self._lease = lease
            if not self._token.active:
                await self.release(lease)
                self._token.require_active(self.service_id)
            return lease
        finally:
            self._pending.discard(task)

    async def snapshot(self, lease: PhysicsPauseLease) -> PhysicsPauseSnapshot:
        self._token.require_active(self.service_id)
        return await self._root.snapshot(self, lease)

    async def align(
        self, lease: PhysicsPauseLease, observation_channels: tuple[str, ...] | None = None,
        *, timeout_s: float = 30.0,
    ) -> PhysicsPauseSnapshot:
        self._token.require_active(self.service_id)
        if lease is not self._lease:
            raise PhysicsPauseError("physics pause lease is not owned by this grant")
        channels = lease.observation_channels if observation_channels is None else observation_channels
        if (
            type(channels) is not tuple
            or any(type(channel) is not str for channel in channels)
            or not set(channels) <= set(lease.observation_channels)
        ):
            raise PhysicsPauseError("observation alignment exceeds the acquired lease scope")
        task = asyncio.current_task()
        if task is None:
            raise PhysicsPauseError("native inference pause requires an asyncio Task")
        self._pending.add(task)
        try:
            return await self._root.align(self, lease, channels, timeout_s)
        finally:
            self._pending.discard(task)

    async def execute(
        self, lease: PhysicsPauseLease, session_id: str, chunk_id: str, *, timeout_s: float = 300.0,
    ) -> PhysicsPauseSnapshot:
        self._token.require_active(self.service_id)
        if not self._control._owns_session(session_id):
            raise PhysicsPauseError("inference cannot execute another grant's session")
        task = asyncio.current_task()
        if task is None:
            raise PhysicsPauseError("native inference pause requires an asyncio Task")
        self._pending.add(task)
        try:
            return await self._root.execute(self, lease, session_id, chunk_id, timeout_s)
        finally:
            self._pending.discard(task)

    async def release(self, lease: PhysicsPauseLease) -> None:
        async with self._release_lock:
            if lease is self._released:
                return
            if lease is not self._lease:
                raise PhysicsPauseError("physics pause lease is not owned by this grant")
            try:
                await self._root.release(self, lease)
            finally:
                self._released = lease
                self._lease = None

    async def _revoke(self, deadline: float) -> None:
        pending = tuple(task for task in self._pending if task is not asyncio.current_task())
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True), max(0.0, deadline - time.monotonic()),
            )
        if self._lease is not None:
            await self.release(self._lease)
