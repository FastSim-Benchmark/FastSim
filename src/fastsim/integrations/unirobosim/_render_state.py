"""Recorded render-state capture and Runtime-authority application bridge."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, ClassVar, NoReturn, cast

from fastsim.runtime import (
    AuthorityGenerationEnding,
    AuthorityGenerationStarted,
    AuthorityParticipantClose,
    AuthorityParticipantSpec,
    AuthorityPrepareContext,
    AuthorityStepMode,
    AuthorityTickCommit,
    AuthorityTickStart,
    InvalidRuntimeStateError,
    MailboxFullError,
    RecordedRenderStateEnvelope,
    RenderStateApplyResult,
    RenderStateApplyService,
    RenderStateApplyStatus,
    RenderStateCaptureService,
    RenderStateError,
    RenderStateErrorCode,
    RenderStateHub,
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
from fastsim.runtime._authority_reads import _AuthorityReadSuccess

from .adapter import _UniRoboSimAdapter

_APPLY_FAILURE = "recorded render-state application failed at the Runtime authority boundary"
_USABLE_STATES = frozenset({RuntimeState.PAUSED})


@dataclass(frozen=True, slots=True)
class _ApplyRecordedRenderState:
    operation: ClassVar[str] = "render.state.apply"
    frame: RecordedRenderStateEnvelope
    target_generation: int
    stage_applied: Callable[[RecordedRenderStateEnvelope], None]
    enable_global_illumination: bool | None = None
    enable_ambient_occlusion: bool | None = None
    appearance: object = None
    structural_compatibility: bool = False
    visibility_overrides: tuple = ()

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> RenderStateApplyResult:
        if type(backend) is not _UniRoboSimAdapter:
            raise RuntimeError("recorded render-state authority backend is unavailable")
        result = backend._apply_recorded_render_state(
            self.frame, context, self.target_generation,
            enable_global_illumination=self.enable_global_illumination,
            enable_ambient_occlusion=self.enable_ambient_occlusion,
            **({} if self.appearance is None else {"appearance": self.appearance}),
            **({} if not self.structural_compatibility else {"structural_compatibility": True}),
            **({} if not self.visibility_overrides else {"visibility_overrides": self.visibility_overrides}),
        )
        if result.status is RenderStateApplyStatus.APPLIED:
            self.stage_applied(self.frame)
        return result


@dataclass(frozen=True, slots=True)
class _CaptureAppearance:
    operation: ClassVar[str] = "render.appearance.capture"
    generation: int

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> object:
        if type(backend) is not _UniRoboSimAdapter or context.generation != self.generation:
            raise RuntimeError("appearance capture generation changed")
        return backend._capture_appearance(establish=True)


class _RenderStateRoot:
    """Own optional post-commit capture and explicit replay application."""

    __slots__ = (
        "__adapter",
        "__closed",
        "__hub",
        "__lock",
        "__pending_applied_frame",
        "__run_id",
        "__runtime_snapshot",
        "__submit",
        "__submit_read",
        "apply_service",
        "capture_service",
    )

    def __init__(
        self,
        *,
        run_id: str,
        adapter: _UniRoboSimAdapter,
        capture_hub: RenderStateHub | None,
        apply_enabled: bool,
    ) -> None:
        if type(run_id) is not str or not run_id:
            raise TypeError("render-state root requires a non-empty run_id")
        if type(adapter) is not _UniRoboSimAdapter:
            raise TypeError("render-state root requires the exact UniRoboSim adapter")
        if capture_hub is not None and type(capture_hub) is not RenderStateHub:
            raise TypeError("capture_hub must be an exact RenderStateHub or None")
        if type(apply_enabled) is not bool:
            raise TypeError("apply_enabled must be boolean")
        self.__run_id = run_id
        self.__adapter = adapter
        self.__hub = capture_hub
        self.__submit: Callable[..., object] | None = None
        self.__submit_read: Callable[..., object] | None = None
        self.__runtime_snapshot: Callable[[], RuntimeSnapshot] | None = None
        self.__closed = False
        self.__lock = threading.Lock()
        self.__pending_applied_frame: RecordedRenderStateEnvelope | None = None
        self.capture_service = (
            None
            if capture_hub is None
            else RenderStateCaptureService(
                capture_hub.subscribe,
                lambda: capture_hub.subscriber_count,
                lambda: capture_hub.last_sequence,
                self._capture_appearance_async,
            )
        )
        self.apply_service = RenderStateApplyService(
            self._apply, self._apply_async,
            supports_render_quality=lambda: adapter._supports_render_quality(),
            supports_render_visibility=lambda: adapter._supports_render_visibility(),
        ) if apply_enabled else None

    def participant_spec(self) -> AuthorityParticipantSpec:
        if self.__hub is None:
            raise RuntimeError("render-state capture participant is disabled")
        return AuthorityParticipantSpec("fastsim.render.state.capture", 120, self)

    def _bind_authority(
        self,
        submit: Callable[..., object],
        runtime_snapshot: Callable[[], RuntimeSnapshot],
        submit_read: Callable[..., object] | None = None,
    ) -> None:
        if not callable(submit) or not callable(runtime_snapshot):
            raise TypeError("render-state authority ports must be callable")
        with self.__lock:
            if self.__closed or self.__submit is not None or self.__runtime_snapshot is not None:
                raise RuntimeError("render-state authority ports may be bound exactly once")
            self.__submit = submit
            self.__submit_read = submit_read
            self.__runtime_snapshot = runtime_snapshot

    async def _capture_appearance_async(self, timeout: float | None) -> object:
        if self.__submit_read is None or self.__runtime_snapshot is None:
            raise RuntimeError("appearance capture authority unavailable")
        before = self.__runtime_snapshot()
        ticket = self.__submit_read(_CaptureAppearance(before.generation))
        outcome = await asyncio.to_thread(ticket.result, timeout)
        resolved = outcome.resolve(self.__runtime_snapshot())
        if type(resolved) is not _AuthorityReadSuccess:
            raise RuntimeError("appearance capture failed: " + str(resolved))
        return resolved.value

    def prepare(self, context: AuthorityPrepareContext) -> None:
        if context.run_id != self.__run_id:
            raise RuntimeError("render-state capture run identity changed")

    def generation_started(self, context: AuthorityGenerationStarted) -> None:
        del context
        if self.__hub is not None:
            self.__hub.invalidate_captures()

    def before_physics(self, context: AuthorityTickStart) -> None:
        del context

    def after_commit(self, context: AuthorityTickCommit) -> None:
        hub = self.__hub
        frame = None
        if context.start.mode is AuthorityStepMode.RENDER_FRAME:
            frame, self.__pending_applied_frame = self.__pending_applied_frame, None
        if hub is None:
            return
        capture = hub.begin_capture(context.runtime.generation, context.start.runtime.tick, context.runtime.tick)
        if capture is None:
            return
        if context.start.mode is AuthorityStepMode.RENDER_FRAME:
            if frame is None or frame.sim_tick != context.runtime.tick:
                raise RuntimeError("render-frame commit has no matching immutable applied source frame")
            articulations, rigids, particle_fluids, deformables = frame.articulations, frame.rigids, frame.particle_fluids, frame.deformables
        else:
            articulations, rigids, particle_fluids, deformables = self.__adapter._capture_recorded_render_state(context.runtime)
        self.__adapter._check_recorded_appearance()
        geometry_ids = capture.geometry_ids
        geometry_states = None if geometry_ids is None else self.__adapter._capture_recorded_geometry(
            context.runtime, geometry_ids, rigids, applied_frame=frame,
        )
        hub.publish(
            previous_sim_tick=context.start.runtime.tick,
            generation=context.runtime.generation,
            sim_tick=context.runtime.tick,
            sim_time_s=context.runtime.sim_time_seconds,
            articulations=articulations,
            rigids=rigids,
            particle_fluids=particle_fluids,
            deformables=deformables,
            deformable_topologies=(frame.deformable_topologies if frame is not None else self.__adapter._capture_deformable_topologies()) if deformables else (),
            geometry_states=geometry_states,
            capture=capture,
        )

    def _stage_applied(self, frame: RecordedRenderStateEnvelope) -> None:
        hub = self.__hub
        if hub is None or not hub.has_subscribers:
            return
        if self.__pending_applied_frame is not None:
            raise RuntimeError("a render-state frame is already staged for commit")
        self.__pending_applied_frame = frame

    def generation_ending(self, context: AuthorityGenerationEnding) -> None:
        del context
        self.__pending_applied_frame = None
        if self.__hub is not None:
            self.__hub.invalidate_captures()

    def close(self, context: AuthorityParticipantClose) -> None:
        del context
        self._close()

    def _close(self) -> None:
        with self.__lock:
            if self.__closed:
                return
            self.__closed = True
            self.__submit = None
            self.__runtime_snapshot = None
            self.__pending_applied_frame = None
            hub, self.__hub = self.__hub, None
        if hub is not None:
            hub.close()

    @property
    def last_sequence(self) -> int:
        service = self.capture_service
        return 0 if service is None else service.last_sequence

    @property
    def subscriber_count(self) -> int:
        service = self.capture_service
        return 0 if service is None else service.subscriber_count

    def _apply(
        self,
        frame: RecordedRenderStateEnvelope,
        timeout: float | None,
        *,
        enable_global_illumination: bool | None = None,
        enable_ambient_occlusion: bool | None = None,
    ) -> RenderStateApplyResult:
        started = time.monotonic()
        submit, snapshot_port = self._ports()
        before = self._snapshot(snapshot_port)
        ticket: Any = None
        try:
            ticket = submit(
                _ApplyRecordedRenderState(
                    frame, before.generation, self._stage_applied,
                    enable_global_illumination, enable_ambient_occlusion,
                ),
                source_tick=frame.sim_tick,
                source_sim_time_seconds=frame.sim_time_s,
                submit_timeout=_remaining(started, timeout),
                execute_deadline_seconds=_remaining(started, timeout),
            )
            result = _settle(ticket, _remaining(started, timeout))
        except RenderStateError:
            raise
        except (TicketTimeoutError, TicketExpiredError) as error:
            if ticket is not None:
                ticket.cancel()
            _scrub(error)
            self._raise(RenderStateErrorCode.TIMEOUT, "render-state apply exceeded its deadline")
        except TicketCancelledError as error:
            _scrub(error)
            self._raise(RenderStateErrorCode.UNAVAILABLE, "render-state apply was cancelled")
        except RuntimeGenerationChangedError as error:
            _scrub(error)
            self._raise(RenderStateErrorCode.STALE_GENERATION, "render-state apply crossed reset")
        except InvalidRuntimeStateError as error:
            _scrub(error)
            self._raise(RenderStateErrorCode.CLOSED, "render-state apply is unavailable")
        except (MailboxFullError, RuntimeFailedError) as error:
            _scrub(error)
            self._raise(RenderStateErrorCode.UNAVAILABLE, _APPLY_FAILURE)
        except RuntimeCommandError as error:
            _scrub(error)
            self._raise(RenderStateErrorCode.BACKEND_ERROR, _APPLY_FAILURE)
        except BaseException as error:
            _scrub(error)
            self._raise(RenderStateErrorCode.UNAVAILABLE, _APPLY_FAILURE)
        if type(result) is not RenderStateApplyResult:
            self._raise(RenderStateErrorCode.INTEGRITY, _APPLY_FAILURE)
        result = cast(RenderStateApplyResult, result)
        if result.status is RenderStateApplyStatus.REJECTED:
            assert result.error_code is not None and result.message is not None
            self._raise(result.error_code, result.message)
        after = self._snapshot(snapshot_port)
        if (
            result.target_run_id != after.run_id
            or result.target_generation != after.generation
            or after.generation != before.generation
            or result.source_run_id != frame.run_id
            or result.source_generation != frame.generation
            or result.source_sim_tick != frame.sim_tick
        ):
            self._raise(RenderStateErrorCode.STALE_GENERATION, "render-state settlement identity changed")
        return result

    async def _apply_async(
        self,
        frame: RecordedRenderStateEnvelope,
        timeout: float | None,
        *,
        enable_global_illumination: bool | None = None,
        enable_ambient_occlusion: bool | None = None,
        appearance: object = None,
        structural_compatibility: bool = False,
        visibility_overrides: tuple = (),
    ) -> RenderStateApplyResult:
        """Await one frame with cancellation-safe authority settlement."""

        started = time.monotonic()
        submit, snapshot_port = self._ports()
        before = self._snapshot(snapshot_port)
        ticket: Any = None
        settle_task: asyncio.Task[RenderStateApplyResult] | None = None
        try:
            ticket = submit(
                _ApplyRecordedRenderState(
                    frame, before.generation, self._stage_applied,
                    enable_global_illumination, enable_ambient_occlusion, appearance, structural_compatibility, visibility_overrides,
                ),
                source_tick=frame.sim_tick,
                source_sim_time_seconds=frame.sim_time_s,
                submit_timeout=_remaining(started, timeout),
                execute_deadline_seconds=_remaining(started, timeout),
            )
            settle_task = asyncio.create_task(
                asyncio.to_thread(_settle, ticket, _remaining(started, timeout))
            )
            try:
                result = await asyncio.shield(settle_task)
            except asyncio.CancelledError:
                ticket.cancel()
                with suppress(BaseException):
                    await asyncio.shield(settle_task)
                raise
        except asyncio.CancelledError:
            raise
        except RenderStateError:
            raise
        except (TicketTimeoutError, TicketExpiredError) as error:
            if ticket is not None:
                ticket.cancel()
            _scrub(error)
            self._raise(RenderStateErrorCode.TIMEOUT, "render-state apply exceeded its deadline")
        except TicketCancelledError as error:
            _scrub(error)
            self._raise(RenderStateErrorCode.UNAVAILABLE, "render-state apply was cancelled")
        except RuntimeGenerationChangedError as error:
            _scrub(error)
            self._raise(RenderStateErrorCode.STALE_GENERATION, "render-state apply crossed reset")
        except InvalidRuntimeStateError as error:
            _scrub(error)
            self._raise(RenderStateErrorCode.CLOSED, "render-state apply is unavailable")
        except (MailboxFullError, RuntimeFailedError) as error:
            _scrub(error)
            self._raise(RenderStateErrorCode.UNAVAILABLE, _APPLY_FAILURE)
        except RuntimeCommandError as error:
            _scrub(error)
            self._raise(RenderStateErrorCode.BACKEND_ERROR, _APPLY_FAILURE)
        except BaseException as error:
            _scrub(error)
            self._raise(RenderStateErrorCode.UNAVAILABLE, _APPLY_FAILURE)
        if type(result) is not RenderStateApplyResult:
            self._raise(RenderStateErrorCode.INTEGRITY, _APPLY_FAILURE)
        result = cast(RenderStateApplyResult, result)
        if result.status is RenderStateApplyStatus.REJECTED:
            assert result.error_code is not None and result.message is not None
            self._raise(result.error_code, result.message)
        after = self._snapshot(snapshot_port)
        if (
            result.target_run_id != after.run_id
            or result.target_generation != after.generation
            or after.generation != before.generation
            or result.source_run_id != frame.run_id
            or result.source_generation != frame.generation
            or result.source_sim_tick != frame.sim_tick
        ):
            self._raise(RenderStateErrorCode.STALE_GENERATION, "render-state settlement identity changed")
        return result

    def _ports(self) -> tuple[Callable[..., object], Callable[[], RuntimeSnapshot]]:
        with self.__lock:
            submit = self.__submit
            snapshot = self.__runtime_snapshot
            closed = self.__closed
        if closed:
            self._raise(RenderStateErrorCode.CLOSED, "render-state service is closed")
        if submit is None or snapshot is None or self.apply_service is None:
            self._raise(RenderStateErrorCode.UNAVAILABLE, "render-state apply service is not bound")
        return submit, snapshot

    def _snapshot(self, port: Callable[[], RuntimeSnapshot]) -> RuntimeSnapshot:
        try:
            snapshot = port()
        except BaseException as error:
            _scrub(error)
            self._raise(RenderStateErrorCode.UNAVAILABLE, _APPLY_FAILURE)
        if type(snapshot) is not RuntimeSnapshot or snapshot.run_id != self.__run_id:
            self._raise(RenderStateErrorCode.INTEGRITY, _APPLY_FAILURE)
        if snapshot.state not in _USABLE_STATES:
            self._raise(
                RenderStateErrorCode.CLOSED,
                f"render-state apply requires a prepared Run, got {snapshot.state.value}",
            )
        return snapshot

    def _raise(self, code: RenderStateErrorCode, message: str) -> NoReturn:
        raise RenderStateError(code, message) from None


def _remaining(started: float, timeout: float | None) -> float | None:
    if timeout is None:
        return None
    remaining = timeout - (time.monotonic() - started)
    if remaining <= 0.0:
        raise RenderStateError(RenderStateErrorCode.TIMEOUT, "render-state apply exceeded its deadline")
    return remaining


def _settle(ticket: Any, timeout: float | None) -> RenderStateApplyResult:
    try:
        return cast(RenderStateApplyResult, ticket.result(timeout))
    except TicketTimeoutError:
        if ticket.cancel():
            raise
        return cast(RenderStateApplyResult, ticket.result(None))


def _scrub(error: BaseException) -> None:
    try:
        error.__traceback__ = None
        error.__cause__ = None
        error.__context__ = None
    except BaseException:
        return


__all__: tuple[str, ...] = ()
