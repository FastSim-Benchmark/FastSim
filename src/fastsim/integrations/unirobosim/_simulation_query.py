"""Private authority bridge for public on-demand simulation queries."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar, NoReturn, cast

from fastsim.runtime import (
    CameraRgbFrame,
    DeformableSnapshot,
    ParticleFluidSnapshot,
    RuntimeBackend,
    RuntimeSnapshot,
    RuntimeState,
    SimulationPerformanceSnapshot,
    SimulationQueryError,
    SimulationQueryErrorCode,
    SimulationQueryService,
    TicketTimeoutError,
)
from fastsim.runtime._authority_reads import (
    _AuthorityReadFailure,
    _AuthorityReadFailureKind,
    _AuthorityReadOutcome,
    _AuthorityReadSuccess,
    _ExpectedAuthorityReadFailure,
)

from .adapter import _SimulationQueryFault, _UniRoboSimAdapter
from .projection import UniRoboSimProjection

_QUERY_FAILURE = "simulation query failed at the runtime authority boundary"
_READABLE_STATES = frozenset({RuntimeState.READY, RuntimeState.RUNNING, RuntimeState.PAUSED})


class _SimulationQueryRoot:
    """Own the public facade and submit every native read to Runtime authority."""

    __slots__ = (
        "__camera_ids",
        "__closed",
        "__deformable_ids",
        "__fluid_ids",
        "__lock",
        "__run_id",
        "__runtime_snapshot",
        "__submit_read",
        "service",
    )

    def __init__(self, *, run_id: str, projection: UniRoboSimProjection) -> None:
        if type(run_id) is not str or not run_id:
            raise TypeError("simulation query root requires a non-empty run_id")
        if type(projection) is not UniRoboSimProjection:
            raise TypeError("simulation query root requires UniRoboSimProjection")
        self.__run_id = run_id
        self.__camera_ids = frozenset(camera.entity_id for camera in projection.cameras if "rgb" in camera.modalities)
        self.__deformable_ids = frozenset(deformable.entity_id for deformable in projection.deformables)
        self.__fluid_ids = frozenset(fluid.entity_id for fluid in projection.fluids)
        self.__submit_read: Callable[[object], object] | None = None
        self.__runtime_snapshot: Callable[[], RuntimeSnapshot] | None = None
        self.__closed = False
        self.__lock = threading.Lock()
        self.service = SimulationQueryService(
            camera_rgb=self._camera_rgb,
            particle_fluid=self._particle_fluid,
            deformable=self._deformable,
            performance=self._performance,
            performance_control=self._set_performance_enabled,
            contact_diagnostics=self._contact_diagnostics,
            articulation_diagnostics=self._articulation_diagnostics,
        )

    def _articulation_diagnostics(self, request: object, timeout: float | None) -> object:
        snapshot = self._current_snapshot(None)
        return self._authority_call(
            _ArticulationDiagnosticsRequest(snapshot.generation, request), entity_id=None, timeout=timeout,
        )

    def _contact_diagnostics(self, action: str, payload: object, timeout: float | None) -> object:
        snapshot = self._current_snapshot(None)
        return self._authority_call(
            _ContactDiagnosticsRequest(snapshot.generation, action, payload), entity_id=None, timeout=timeout,
        )

    def _bind_authority_reads(
        self,
        submit_read: Callable[[object], object],
        runtime_snapshot: Callable[[], RuntimeSnapshot],
    ) -> None:
        if not callable(submit_read) or not callable(runtime_snapshot):
            raise TypeError("simulation query authority ports must be callable")
        with self.__lock:
            if self.__closed or self.__submit_read is not None or self.__runtime_snapshot is not None:
                raise RuntimeError("simulation query authority ports may be bound exactly once")
            self.__submit_read = submit_read
            self.__runtime_snapshot = runtime_snapshot

    def _close(self) -> None:
        with self.__lock:
            self.__closed = True
            self.__submit_read = None
            self.__runtime_snapshot = None

    def _camera_rgb(self, entity_id: str, timeout: float | None) -> CameraRgbFrame:
        if entity_id not in self.__camera_ids:
            self._raise(
                SimulationQueryErrorCode.NOT_FOUND, "camera entity is not present in the active Plan", entity_id
            )
        snapshot = self._current_snapshot(entity_id)
        value = self._authority_call(
            _CameraRgbRequest(entity_id=entity_id, generation=snapshot.generation),
            entity_id=entity_id,
            timeout=timeout,
        )
        if type(value) is not CameraRgbFrame:
            self._raise(SimulationQueryErrorCode.INTEGRITY, _QUERY_FAILURE, entity_id, snapshot.generation)
        return value

    def _particle_fluid(self, entity_id: str, timeout: float | None) -> ParticleFluidSnapshot:
        if entity_id not in self.__fluid_ids:
            self._raise(
                SimulationQueryErrorCode.NOT_FOUND,
                "particle-fluid entity is not present in the active Plan",
                entity_id,
            )
        snapshot = self._current_snapshot(entity_id)
        value = self._authority_call(
            _ParticleFluidRequest(entity_id=entity_id, generation=snapshot.generation),
            entity_id=entity_id,
            timeout=timeout,
        )
        if type(value) is not ParticleFluidSnapshot:
            self._raise(SimulationQueryErrorCode.INTEGRITY, _QUERY_FAILURE, entity_id, snapshot.generation)
        return value

    def _deformable(self, entity_id: str, timeout: float | None) -> DeformableSnapshot:
        if entity_id not in self.__deformable_ids:
            self._raise(
                SimulationQueryErrorCode.NOT_FOUND,
                "deformable entity is not present in the active Plan",
                entity_id,
            )
        snapshot = self._current_snapshot(entity_id)
        value = self._authority_call(
            _DeformableRequest(entity_id=entity_id, generation=snapshot.generation),
            entity_id=entity_id,
            timeout=timeout,
        )
        if type(value) is not DeformableSnapshot:
            self._raise(SimulationQueryErrorCode.INTEGRITY, _QUERY_FAILURE, entity_id, snapshot.generation)
        return value

    def _performance(self, timeout: float | None) -> SimulationPerformanceSnapshot:
        snapshot = self._current_snapshot(None)
        value = self._authority_call(
            _PerformanceRequest(generation=snapshot.generation),
            entity_id=None,
            timeout=timeout,
        )
        if type(value) is not SimulationPerformanceSnapshot:
            self._raise(SimulationQueryErrorCode.INTEGRITY, _QUERY_FAILURE, None, snapshot.generation)
        return value

    def _set_performance_enabled(self, enabled: bool, timeout: float | None) -> None:
        snapshot = self._current_snapshot(None)
        value = self._authority_call(
            _PerformanceControlRequest(generation=snapshot.generation, enabled=enabled),
            entity_id=None,
            timeout=timeout,
        )
        if value is not None:
            self._raise(SimulationQueryErrorCode.INTEGRITY, _QUERY_FAILURE, None, snapshot.generation)

    def _current_snapshot(self, entity_id: str | None) -> RuntimeSnapshot:
        with self.__lock:
            snapshot_port = self.__runtime_snapshot
            closed = self.__closed
        if closed:
            self._raise(SimulationQueryErrorCode.CLOSED, "simulation query service is closed", entity_id)
        if snapshot_port is None:
            self._raise(SimulationQueryErrorCode.UNAVAILABLE, "simulation query service is not bound", entity_id)
        try:
            snapshot = snapshot_port()
        except BaseException as error:
            _scrub(error)
            self._raise(SimulationQueryErrorCode.UNAVAILABLE, _QUERY_FAILURE, entity_id)
        if type(snapshot) is not RuntimeSnapshot or snapshot.run_id != self.__run_id:
            self._raise(SimulationQueryErrorCode.INTEGRITY, _QUERY_FAILURE, entity_id)
        if snapshot.state not in _READABLE_STATES or snapshot.generation <= 0:
            self._raise(
                SimulationQueryErrorCode.UNAVAILABLE,
                f"simulation query requires a prepared runtime, got {snapshot.state.value}",
                entity_id,
                snapshot.generation,
            )
        return snapshot

    def _authority_call(self, request: object, *, entity_id: str | None, timeout: float | None) -> object:
        with self.__lock:
            submit = self.__submit_read
            snapshot_port = self.__runtime_snapshot
            closed = self.__closed
        if closed:
            self._raise(SimulationQueryErrorCode.CLOSED, "simulation query service is closed", entity_id)
        if submit is None or snapshot_port is None:
            self._raise(
                SimulationQueryErrorCode.UNAVAILABLE, "simulation query authority mailbox is unavailable", entity_id
            )
        try:
            ticket = cast(Any, submit)(request)
            outcome = ticket.result(timeout)
            if type(outcome) is not _AuthorityReadOutcome:
                self._raise(SimulationQueryErrorCode.INTEGRITY, _QUERY_FAILURE, entity_id)
            current = snapshot_port()
            resolved = outcome.resolve(current)
        except SimulationQueryError:
            raise
        except TicketTimeoutError as error:
            _scrub(error)
            self._raise(SimulationQueryErrorCode.TIMEOUT, "simulation query exceeded its caller deadline", entity_id)
        except BaseException as error:
            _scrub(error)
            self._raise(SimulationQueryErrorCode.UNAVAILABLE, _QUERY_FAILURE, entity_id)
        if type(resolved) is _AuthorityReadFailure:
            self._raise(
                _PUBLIC_ERROR_BY_FAILURE[resolved.kind],
                resolved.message,
                entity_id,
                outcome.generation,
            )
        if type(resolved) is not _AuthorityReadSuccess:
            self._raise(SimulationQueryErrorCode.INTEGRITY, _QUERY_FAILURE, entity_id, outcome.generation)
        return resolved.value

    def _raise(
        self,
        code: SimulationQueryErrorCode,
        message: str,
        entity_id: str | None,
        generation: int | None = None,
    ) -> NoReturn:
        raise SimulationQueryError(
            code,
            message,
            run_id=self.__run_id,
            generation=generation,
            entity_id=entity_id,
        ) from None


@dataclass(frozen=True, slots=True)
class _ArticulationDiagnosticsRequest:
    operation: ClassVar[str] = "simulation.articulation_diagnostics"
    generation: int
    payload: object

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> object:
        adapter = _authority_adapter(backend)
        if context.generation != self.generation:
            _raise_read_failure("stale_generation", "drive diagnostics generation is stale")
        try:
            return adapter._simulation_articulation_diagnostics(self.payload, context)
        except _SimulationQueryFault as error:
            _raise_adapter_failure(error)


@dataclass(frozen=True, slots=True)
class _ContactDiagnosticsRequest:
    operation: ClassVar[str] = "simulation.contact_diagnostics"
    generation: int
    action: str
    payload: object

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> object:
        adapter = _authority_adapter(backend)
        if context.generation != self.generation:
            _raise_read_failure("stale_generation", "contact diagnostics generation is stale")
        try:
            return adapter._simulation_contact_diagnostics(self.action, self.payload, context)
        except _SimulationQueryFault as error:
            _raise_adapter_failure(error)


@dataclass(frozen=True, slots=True)
class _PerformanceControlRequest:
    operation: ClassVar[str] = "simulation.performance_observation"
    generation: int
    enabled: bool

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> None:
        adapter = _authority_adapter(backend)
        if context.generation != self.generation:
            _raise_read_failure("stale_generation", "simulation performance generation is stale")
        try:
            adapter._set_performance_enabled(self.enabled, context)
        except _SimulationQueryFault as error:
            _raise_adapter_failure(error)


@dataclass(frozen=True, slots=True)
class _PerformanceRequest:
    operation: ClassVar[str] = "simulation.performance"
    generation: int

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> SimulationPerformanceSnapshot:
        adapter = _authority_adapter(backend)
        if context.generation != self.generation:
            _raise_read_failure("stale_generation", "simulation performance generation is stale")
        try:
            return adapter._simulation_performance(context)
        except _SimulationQueryFault as error:
            _raise_adapter_failure(error)


@dataclass(frozen=True, slots=True)
class _CameraRgbRequest:
    operation: ClassVar[str] = "simulation.camera_rgb"
    entity_id: str
    generation: int

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> CameraRgbFrame:
        adapter = _authority_adapter(backend)
        if context.generation != self.generation:
            _raise_read_failure("stale_generation", "simulation query generation is stale")
        try:
            return adapter._simulation_camera_rgb(self.entity_id, context)
        except _SimulationQueryFault as error:
            _raise_adapter_failure(error)


@dataclass(frozen=True, slots=True)
class _ParticleFluidRequest:
    operation: ClassVar[str] = "simulation.particle_fluid"
    entity_id: str
    generation: int

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> ParticleFluidSnapshot:
        adapter = _authority_adapter(backend)
        if context.generation != self.generation:
            _raise_read_failure("stale_generation", "simulation query generation is stale")
        try:
            return adapter._simulation_particle_fluid(self.entity_id, context)
        except _SimulationQueryFault as error:
            _raise_adapter_failure(error)


@dataclass(frozen=True, slots=True)
class _DeformableRequest:
    operation: ClassVar[str] = "simulation.deformable"
    entity_id: str
    generation: int

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> DeformableSnapshot:
        adapter = _authority_adapter(backend)
        if context.generation != self.generation:
            _raise_read_failure("stale_generation", "simulation query generation is stale")
        try:
            return adapter._simulation_deformable(self.entity_id, context)
        except _SimulationQueryFault as error:
            _raise_adapter_failure(error)


_PUBLIC_ERROR_BY_FAILURE = {
    _AuthorityReadFailureKind.LOOKUP: SimulationQueryErrorCode.NOT_FOUND,
    _AuthorityReadFailureKind.REPRESENTATION: SimulationQueryErrorCode.UNSUPPORTED,
    _AuthorityReadFailureKind.UNAVAILABLE: SimulationQueryErrorCode.UNAVAILABLE,
    _AuthorityReadFailureKind.INTEGRITY: SimulationQueryErrorCode.INTEGRITY,
    _AuthorityReadFailureKind.PAYLOAD_TOO_LARGE: SimulationQueryErrorCode.PAYLOAD_TOO_LARGE,
    _AuthorityReadFailureKind.STALE_GENERATION: SimulationQueryErrorCode.STALE_GENERATION,
    _AuthorityReadFailureKind.UNSUPPORTED: SimulationQueryErrorCode.UNSUPPORTED,
}


def _authority_adapter(backend: RuntimeBackend) -> _UniRoboSimAdapter:
    if type(backend) is not _UniRoboSimAdapter:
        _raise_read_failure("unavailable", "simulation query authority backend is unavailable")
    return backend


def _raise_adapter_failure(error: _SimulationQueryFault) -> NoReturn:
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
        "payload_too_large": _AuthorityReadFailureKind.PAYLOAD_TOO_LARGE,
        "stale_generation": _AuthorityReadFailureKind.STALE_GENERATION,
        "unsupported": _AuthorityReadFailureKind.UNSUPPORTED,
    }
    failure_kind = kinds.get(kind, _AuthorityReadFailureKind.UNAVAILABLE)
    if type(message) is not str or not message:
        message = _QUERY_FAILURE
    raise _ExpectedAuthorityReadFailure(_AuthorityReadFailure(failure_kind, message)) from None


def _scrub(error: BaseException) -> None:
    try:
        error.__traceback__ = None
        error.__cause__ = None
        error.__context__ = None
    except BaseException:
        return


__all__: tuple[str, ...] = ()
