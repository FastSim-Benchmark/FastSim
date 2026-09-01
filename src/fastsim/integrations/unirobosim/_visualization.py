"""Runtime-authority bridge for FastSim's public visualization service."""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, ClassVar, NoReturn

from unirobosim.api.frozen import FrozenMap

from fastsim._visualization_contract import (
    VisualizationClearResult,
    VisualizationError,
    VisualizationErrorCode,
    VisualizationEventRecord,
    VisualizationLifetimeMode,
    VisualizationMeshResource,
    VisualizationMetricRecord,
    VisualizationPrimitive,
    VisualizationPublishResult,
    VisualizationService,
    VisualizationSeverity,
    VisualizationSnapshot,
)
from fastsim.runtime import (
    InvalidRuntimeStateError,
    MailboxFullError,
    RuntimeBackend,
    RuntimeCommandError,
    RuntimeFailedError,
    RuntimeGenerationChangedError,
    RuntimeSnapshot,
    RuntimeState,
    TicketCancelledError,
    TicketExpiredError,
    TicketTimeoutError,
)

from .adapter import _UniRoboSimAdapter

_AVAILABLE_STATES = frozenset({RuntimeState.READY, RuntimeState.RUNNING, RuntimeState.PAUSED})


@dataclass(frozen=True, slots=True)
class _PublishVisualization:
    operation: ClassVar[str] = "visualization.publish"
    primitives: tuple[VisualizationPrimitive, ...]
    mesh_resources: tuple[VisualizationMeshResource, ...]
    event_id: str | None
    expected_generation: int

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> VisualizationPublishResult:
        if type(backend) is not _UniRoboSimAdapter:
            raise RuntimeError("visualization authority backend is unavailable")
        return backend._publish_visualization(
            self.primitives,
            self.mesh_resources,
            self.event_id,
            self.expected_generation,
            context,
        )


@dataclass(frozen=True, slots=True)
class _ClearVisualization:
    operation: ClassVar[str] = "visualization.clear"
    layer: str | None
    group: str | None
    primitive_id: str | None
    expected_generation: int

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> VisualizationClearResult:
        if type(backend) is not _UniRoboSimAdapter:
            raise RuntimeError("visualization authority backend is unavailable")
        return backend._clear_visualization(
            self.layer,
            self.group,
            self.primitive_id,
            self.expected_generation,
            context,
        )


class _VisualizationRoot:
    """Own one thread-safe service and keep all backend calls on Runtime authority."""

    __slots__ = (
        "__active",
        "__closed",
        "__events",
        "__generation",
        "__lock",
        "__mesh_resources",
        "__metrics",
        "__native_overlay_available",
        "__run_id",
        "__runtime_snapshot",
        "__sequence",
        "__submit",
        "service",
    )

    def __init__(self, run_id: str, *, native_overlay_available: bool) -> None:
        if type(run_id) is not str or not run_id:
            raise TypeError("visualization root requires a non-empty run_id")
        if type(native_overlay_available) is not bool:
            raise TypeError("native_overlay_available must be boolean")
        self.__run_id = run_id
        self.__native_overlay_available = native_overlay_available
        self.__submit: Any = None
        self.__runtime_snapshot: Any = None
        self.__closed = False
        self.__lock = threading.Lock()
        self.__generation = 0
        self.__sequence = 0
        self.__active: dict[
            tuple[str, str, str],
            tuple[VisualizationPrimitive, int | None],
        ] = {}
        self.__mesh_resources: dict[str, VisualizationMeshResource] = {}
        self.__metrics: deque[VisualizationMetricRecord] = deque(maxlen=16_384)
        self.__events: deque[VisualizationEventRecord] = deque(maxlen=8_192)
        self.service = VisualizationService(
            self._publish,
            self._clear,
            self._metric,
            self._event,
            self._snapshot_value,
        )

    def _bind_authority(self, submit: Any, runtime_snapshot: Any) -> None:
        if not callable(submit) or not callable(runtime_snapshot):
            raise TypeError("visualization authority ports must be callable")
        with self.__lock:
            if self.__closed or self.__submit is not None or self.__runtime_snapshot is not None:
                raise RuntimeError("visualization authority ports may be bound exactly once")
            self.__submit = submit
            self.__runtime_snapshot = runtime_snapshot

    def _close(self) -> None:
        with self.__lock:
            self.__closed = True
            self.__submit = None
            self.__runtime_snapshot = None

    def _publish(
        self,
        primitives: tuple[VisualizationPrimitive, ...],
        event_id: str | None,
        expected_generation: int | None,
        deadline: float | None,
        *,
        mesh_resources: tuple[VisualizationMeshResource, ...] = (),
    ) -> VisualizationPublishResult:
        submit, snapshot_port = self._ports()
        before = self._snapshot(snapshot_port)
        self._require_native_overlay(before)
        if expected_generation is not None and expected_generation != before.generation:
            self._raise(
                VisualizationErrorCode.STALE_GENERATION,
                "visualization request targets a stale Run generation",
                before,
            )
        generation = before.generation if expected_generation is None else expected_generation
        new_resources: list[VisualizationMeshResource] = []
        with self.__lock:
            self._synchronize_locked(before)
            for resource in mesh_resources:
                cached = self.__mesh_resources.get(resource.resource_id)
                if cached is not None and cached.content_sha256 != resource.content_sha256:
                    self._raise(
                        VisualizationErrorCode.INTEGRITY,
                        f"mesh resource {resource.resource_id!r} changed under a stable ID",
                        before,
                    )
                if cached is None:
                    new_resources.append(resource)
        command = _PublishVisualization(primitives, tuple(new_resources), event_id, generation)
        result = self._execute(submit, command, deadline)
        if type(result) is not VisualizationPublishResult:
            self._raise(VisualizationErrorCode.INTEGRITY, "visualization backend returned an invalid result", before)
        after = self._verify(result, before, generation, snapshot_port)
        with self.__lock:
            self._synchronize_locked(after)
            for primitive in primitives:
                expiry = None
                if primitive.lifetime.mode is VisualizationLifetimeMode.FRAME:
                    expiry = result.sim_tick + 1
                elif primitive.lifetime.mode is VisualizationLifetimeMode.STEPS:
                    assert primitive.lifetime.step_count is not None
                    expiry = result.sim_tick + primitive.lifetime.step_count
                self.__active[primitive.key] = (primitive, expiry)
            for resource in new_resources:
                self.__mesh_resources[resource.resource_id] = resource
            self.__sequence += 1
        return result

    def _clear(
        self,
        layer: str | None,
        group: str | None,
        primitive_id: str | None,
        expected_generation: int | None,
        deadline: float | None,
    ) -> VisualizationClearResult:
        submit, snapshot_port = self._ports()
        before = self._snapshot(snapshot_port)
        self._require_native_overlay(before)
        if expected_generation is not None and expected_generation != before.generation:
            self._raise(
                VisualizationErrorCode.STALE_GENERATION,
                "visualization request targets a stale Run generation",
                before,
            )
        generation = before.generation if expected_generation is None else expected_generation
        command = _ClearVisualization(layer, group, primitive_id, generation)
        result = self._execute(submit, command, deadline)
        if type(result) is not VisualizationClearResult:
            self._raise(VisualizationErrorCode.INTEGRITY, "visualization backend returned an invalid result", before)
        after = self._verify(result, before, generation, snapshot_port)
        with self.__lock:
            self._synchronize_locked(after)
            keys = tuple(
                key
                for key in self.__active
                if (layer is None or key[0] == layer)
                and (group is None or key[1] == group)
                and (primitive_id is None or key[2] == primitive_id)
            )
            for key in keys:
                del self.__active[key]
            self.__sequence += 1
        return result

    def _metric(
        self,
        series_id: str,
        values: FrozenMap,
        units: FrozenMap,
        metadata: FrozenMap,
    ) -> VisualizationMetricRecord:
        _, snapshot_port = self._ports()
        snapshot = self._snapshot(snapshot_port)
        with self.__lock:
            self._synchronize_locked(snapshot)
            self.__sequence += 1
            record = VisualizationMetricRecord(
                self.__sequence,
                snapshot.run_id,
                snapshot.generation,
                snapshot.tick,
                snapshot.sim_time_seconds,
                series_id,
                values,
                units,
                metadata,
            )
            self.__metrics.append(record)
            return record

    def _event(
        self,
        event_id: str,
        category: str,
        severity: VisualizationSeverity,
        message: str,
        metadata: FrozenMap,
    ) -> VisualizationEventRecord:
        _, snapshot_port = self._ports()
        snapshot = self._snapshot(snapshot_port)
        with self.__lock:
            self._synchronize_locked(snapshot)
            self.__sequence += 1
            record = VisualizationEventRecord(
                self.__sequence,
                snapshot.run_id,
                snapshot.generation,
                snapshot.tick,
                snapshot.sim_time_seconds,
                event_id,
                category,
                severity,
                message,
                metadata,
            )
            self.__events.append(record)
            return record

    def _snapshot_value(self) -> VisualizationSnapshot:
        _, snapshot_port = self._ports()
        snapshot = self._snapshot(snapshot_port)
        with self.__lock:
            self._synchronize_locked(snapshot)
            self._expire_locked(snapshot.tick)
            return VisualizationSnapshot(
                snapshot.run_id,
                snapshot.generation,
                snapshot.tick,
                snapshot.sim_time_seconds,
                self.__sequence,
                tuple(self.__active[key][0] for key in sorted(self.__active)),
                tuple(self.__metrics),
                tuple(self.__events),
            )

    def _synchronize_locked(self, snapshot: RuntimeSnapshot) -> None:
        if self.__generation == snapshot.generation:
            return
        self.__generation = snapshot.generation
        self.__sequence = 0
        self.__active.clear()
        self.__mesh_resources.clear()
        self.__metrics.clear()
        self.__events.clear()

    def _expire_locked(self, sim_tick: int) -> None:
        expired = tuple(
            key
            for key, (_, expiry) in self.__active.items()
            if expiry is not None and sim_tick >= expiry
        )
        for key in expired:
            del self.__active[key]

    def _execute(self, submit: Any, command: object, deadline: float | None) -> object:
        ticket: Any = None
        try:
            remaining = _remaining(deadline)
            ticket = submit(command, submit_timeout=remaining, execute_deadline_seconds=remaining)
            return _settle(ticket, deadline)
        except VisualizationError:
            raise
        except (TicketTimeoutError, TicketExpiredError) as error:
            if ticket is not None:
                ticket.cancel()
            _scrub(error)
            self._raise(VisualizationErrorCode.TIMEOUT, "visualization operation exceeded its deadline")
        except TicketCancelledError as error:
            _scrub(error)
            self._raise(VisualizationErrorCode.UNAVAILABLE, "visualization operation was cancelled")
        except RuntimeGenerationChangedError as error:
            _scrub(error)
            self._raise(VisualizationErrorCode.STALE_GENERATION, "visualization crossed a reset boundary")
        except InvalidRuntimeStateError as error:
            _scrub(error)
            self._raise(VisualizationErrorCode.CLOSED, "visualization is unavailable in the current Run state")
        except (MailboxFullError, RuntimeFailedError) as error:
            _scrub(error)
            self._raise(VisualizationErrorCode.UNAVAILABLE, "visualization Runtime boundary is unavailable")
        except RuntimeCommandError as error:
            _scrub(error)
            self._raise(VisualizationErrorCode.BACKEND_ERROR, "visualization backend operation failed")
        except BaseException as error:
            _scrub(error)
            self._raise(VisualizationErrorCode.UNAVAILABLE, "visualization operation failed")

    def _require_native_overlay(self, snapshot: RuntimeSnapshot) -> None:
        if self.__native_overlay_available:
            return
        self._raise(
            VisualizationErrorCode.UNAVAILABLE,
            "native debug drawing requires runtime.launch_profile=headless or visible; "
            "headless-physics has no renderer",
            snapshot,
        )

    def _ports(self) -> tuple[Any, Any]:
        with self.__lock:
            submit = self.__submit
            snapshot_port = self.__runtime_snapshot
            closed = self.__closed
        if closed:
            self._raise(VisualizationErrorCode.CLOSED, "visualization service is closed")
        if submit is None or snapshot_port is None:
            self._raise(VisualizationErrorCode.UNAVAILABLE, "visualization service is not bound")
        return submit, snapshot_port

    def _snapshot(self, snapshot_port: Any) -> RuntimeSnapshot:
        try:
            snapshot = snapshot_port()
        except BaseException as error:
            _scrub(error)
            self._raise(VisualizationErrorCode.UNAVAILABLE, "visualization Runtime snapshot is unavailable")
        if type(snapshot) is not RuntimeSnapshot or snapshot.run_id != self.__run_id:
            self._raise(VisualizationErrorCode.INTEGRITY, "visualization Runtime identity is invalid")
        if snapshot.state not in _AVAILABLE_STATES or snapshot.generation <= 0:
            code = VisualizationErrorCode.CLOSED if snapshot.state in {
                RuntimeState.STOPPING,
                RuntimeState.STOPPED,
                RuntimeState.CLOSED,
            } else VisualizationErrorCode.UNAVAILABLE
            self._raise(code, f"visualization requires a prepared Run, got {snapshot.state.value}", snapshot)
        return snapshot

    def _verify(
        self,
        result: VisualizationPublishResult | VisualizationClearResult,
        before: RuntimeSnapshot,
        expected_generation: int,
        snapshot_port: Any,
    ) -> RuntimeSnapshot:
        after = self._snapshot(snapshot_port)
        if (
            after.run_id != before.run_id
            or after.generation != expected_generation
            or result.run_id != after.run_id
            or result.generation != after.generation
        ):
            self._raise(
                VisualizationErrorCode.STALE_GENERATION,
                "visualization result belongs to a stale Run generation",
                after,
            )
        return after

    def _raise(
        self,
        code: VisualizationErrorCode,
        message: str,
        snapshot: RuntimeSnapshot | None = None,
    ) -> NoReturn:
        raise VisualizationError(
            code,
            message,
            run_id=None if snapshot is None else snapshot.run_id,
            generation=None if snapshot is None or snapshot.generation <= 0 else snapshot.generation,
        ) from None


def _remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0.0:
        raise VisualizationError(VisualizationErrorCode.TIMEOUT, "visualization operation exceeded its deadline")
    return remaining


def _settle(ticket: Any, deadline: float | None) -> object:
    try:
        return ticket.result(_remaining(deadline))
    except TicketTimeoutError:
        if ticket.cancel():
            raise
        return ticket.result(None)


def _scrub(error: BaseException) -> None:
    try:
        error.__traceback__ = None
        error.__cause__ = None
        error.__context__ = None
    except BaseException:
        return


__all__: tuple[str, ...] = ()
