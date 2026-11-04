"""Application-loop ownership and lifecycle supervision for runtime plugins."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import math
import re
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from .errors import (
    PluginHookTimeoutError,
    PluginHostError,
    PluginHostStateError,
    PluginHostThreadAffinityError,
    PluginLifecycleError,
    sanitize_plugin_failure,
    timeout_failure,
)
from .events import (
    PluginEventKind,
    PluginFactoryProvenance,
    PluginFailureRecord,
    PluginHostEvent,
    PluginHostSnapshot,
    PluginHostState,
    PluginInstanceSnapshot,
    PluginInstanceState,
    PluginLifecyclePhase,
)
from .spi import (
    PLUGIN_API_VERSION,
    PluginBinding,
    PluginContractError,
    PluginFactory,
    PluginFactoryDescriptor,
    PluginRuntimeContext,
    PluginServices,
    PluginStopReason,
    RuntimePlugin,
)

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_ROLE_ORDER = {
    "data_consumer": 0,
    "interface": 1,
    "extension": 2,
    "control_producer": 3,
}
_TASK_OWNER: contextvars.ContextVar[tuple[object, str] | None] = contextvars.ContextVar(
    "fastsim_plugin_task_owner",
    default=None,
)


@dataclass(frozen=True, slots=True)
class PluginHostOptions:
    """Bounded lifecycle and event-retention policy owned by FastSim core."""

    prepare_hook_timeout_seconds: float = 1200.0
    start_hook_timeout_seconds: float = 30.0
    cleanup_hook_timeout_seconds: float = 5.0
    task_cancel_timeout_seconds: float = 5.0
    event_history_capacity: int = 1024

    def __post_init__(self) -> None:
        for field_name in (
            "prepare_hook_timeout_seconds",
            "start_hook_timeout_seconds",
            "cleanup_hook_timeout_seconds",
        ):
            object.__setattr__(self, field_name, _positive_seconds(getattr(self, field_name), field_name))
        object.__setattr__(
            self,
            "task_cancel_timeout_seconds",
            _positive_seconds(self.task_cancel_timeout_seconds, "task_cancel_timeout_seconds"),
        )
        if type(self.event_history_capacity) is not int or not 1 <= self.event_history_capacity <= 1_000_000:
            raise PluginHostError("event_history_capacity must be an exact integer between 1 and 1000000")


@dataclass(frozen=True, slots=True)
class PluginHostRegistration:
    """Core-internal input assembled by the Composition Root.

    This value deliberately is not re-exported from :mod:`fastsim.plugins`: it
    contains the selected factory and already-created scoped service catalog.
    """

    binding: PluginBinding
    services: PluginServices
    factory: PluginFactory
    provenance: PluginFactoryProvenance

    def __post_init__(self) -> None:
        if not isinstance(self.binding, PluginBinding):
            raise PluginHostError("PluginHost registration requires a PluginBinding")
        if not isinstance(self.services, PluginServices):
            raise PluginHostError("PluginHost registration requires root-provided PluginServices")
        if self.factory is None:
            raise PluginHostError("PluginHost registration requires a selected factory")
        if not isinstance(self.provenance, PluginFactoryProvenance):
            raise PluginHostError("PluginHost registration requires canonical factory provenance")
        for name, value in (
            ("instance", self.binding.instance),
            ("role", self.binding.role),
            ("plugin_id", self.binding.plugin_id),
            ("plugin_version", self.binding.plugin_version),
            ("manifest_sha256", self.binding.manifest_sha256),
            ("variant", self.binding.variant),
        ):
            if type(value) is not str or not value:
                raise PluginHostError(f"PluginHost registration {name} must be an exact non-empty string")
        if self.binding.role not in _ROLE_ORDER:
            raise PluginHostError("PluginHost registration role is invalid")


@dataclass(frozen=True, slots=True)
class PluginRoleStopOutcome:
    """One deterministic per-instance stop result for terminal coordination."""

    instance: str
    role: str
    failure: PluginFailureRecord | None


@dataclass(frozen=True, slots=True)
class PluginRoleStopReport:
    """Ordered outcomes for one role, in the exact order hooks were invoked."""

    role: str
    outcomes: tuple[PluginRoleStopOutcome, ...]


@dataclass(slots=True)
class _ManagedInstance:
    registration: PluginHostRegistration
    plugin: RuntimePlugin | None = None
    state: PluginInstanceState = PluginInstanceState.DISCOVERED
    create_entered: bool = False
    prepare_entered: bool = False
    start_entered: bool = False
    stop_attempted: bool = False
    close_attempted: bool = False
    task_creation_count: int = 0
    active_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    failure: PluginFailureRecord | None = None

    @property
    def binding(self) -> PluginBinding:
        return self.registration.binding


class PluginHost:
    """Own selected plugin instances on exactly one application asyncio loop."""

    __slots__ = (
        "_application_thread_id",
        "_close_hook_failed",
        "_event_cache",
        "_events",
        "_failures",
        "_fault_sink",
        "_hook_tasks",
        "_instances",
        "_lifecycle_lock",
        "_loop",
        "_options",
        "_owner_token",
        "_plan_digest",
        "_previous_task_factory",
        "_run_id",
        "_sequence",
        "_snapshot_cache",
        "_state",
        "_task_factory",
        "_task_factory_installed",
        "_task_factory_restore_failed",
    )

    def __init__(
        self,
        registrations: Iterable[PluginHostRegistration],
        *,
        run_id: str,
        plan_digest: str,
        options: PluginHostOptions | None = None,
        fault_sink: Callable[[PluginHostEvent], None] | None = None,
    ) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            raise PluginHostThreadAffinityError(
                "PluginHost must be constructed on the running application asyncio loop"
            ) from None
        if type(run_id) is not str or not run_id:
            raise PluginHostError("PluginHost run_id must be an exact non-empty string")
        if type(plan_digest) is not str or _SHA256.fullmatch(plan_digest) is None:
            raise PluginHostError("PluginHost plan_digest must be a lowercase SHA-256 string")
        if options is not None and not isinstance(options, PluginHostOptions):
            raise PluginHostError("PluginHost options must be PluginHostOptions")
        if fault_sink is not None and not callable(fault_sink):
            raise PluginHostError("PluginHost fault_sink must be callable or None")
        try:
            registration_values = tuple(registrations)
        except (TypeError, RuntimeError) as error:
            raise PluginHostError("PluginHost registrations must be a finite iterable") from error
        if any(not isinstance(item, PluginHostRegistration) for item in registration_values):
            raise PluginHostError("PluginHost registrations must contain only PluginHostRegistration values")
        names = tuple(item.binding.instance for item in registration_values)
        if len(names) != len(set(names)):
            raise PluginHostError("PluginHost plugin instance names must be unique")

        ordered = sorted(
            registration_values,
            key=lambda item: (_ROLE_ORDER[item.binding.role], item.binding.instance),
        )
        self._loop = loop
        self._application_thread_id = threading.get_ident()
        self._run_id = run_id
        self._plan_digest = plan_digest
        self._options = PluginHostOptions() if options is None else options
        self._fault_sink = fault_sink
        self._instances = tuple(_ManagedInstance(item) for item in ordered)
        self._state = PluginHostState.NEW
        self._sequence = 0
        self._failures: list[PluginFailureRecord] = []
        self._events: deque[PluginHostEvent] = deque(maxlen=self._options.event_history_capacity)
        self._event_cache: tuple[PluginHostEvent, ...] = ()
        self._owner_token = object()
        self._hook_tasks: set[asyncio.Task[Any]] = set()
        self._previous_task_factory = loop.get_task_factory()
        self._task_factory: Callable[..., asyncio.Task[Any]] | None = None
        self._task_factory_installed = False
        self._task_factory_restore_failed = False
        self._close_hook_failed = False
        self._lifecycle_lock = asyncio.Lock()
        self._snapshot_cache = self._build_snapshot()

    @property
    def snapshot(self) -> PluginHostSnapshot:
        """Return the last atomically published immutable snapshot."""

        return self._snapshot_cache

    @property
    def events(self) -> tuple[PluginHostEvent, ...]:
        """Return the bounded immutable event history."""

        return self._event_cache

    async def create(self) -> PluginHostSnapshot:
        """Create every selected instance in deterministic lifecycle order."""

        self._require_owner_loop()
        async with self._lifecycle_lock:
            if self._state is not PluginHostState.NEW:
                if all(item.plugin is not None for item in self._instances):
                    return self.snapshot
                raise PluginHostStateError(f"PluginHost create is invalid while state is {self._state.value}")
            self._install_task_factory()
            failure_start = len(self._failures)
            for managed in self._instances:
                managed.create_entered = True
                self._emit(PluginEventKind.PLUGIN_CREATE_STARTED, PluginLifecyclePhase.CREATE, managed)
                if self._new_fatal_failures(failure_start):
                    break
                task_count = managed.task_creation_count
                failure = self._create_instance(managed)
                if failure is not None:
                    self._record_failure(failure, managed, PluginEventKind.PLUGIN_HOOK_FAILED)
                    break
                assert managed.plugin is not None
                managed.state = PluginInstanceState.CREATED
                self._emit(PluginEventKind.PLUGIN_CREATED, PluginLifecyclePhase.CREATE, managed)
                if managed.task_creation_count != task_count:
                    failure = PluginFailureRecord(
                        instance=managed.binding.instance,
                        plugin_id=managed.binding.plugin_id,
                        phase=PluginLifecyclePhase.CREATE,
                        error_type="PluginContractError",
                        message="factory.create must not spawn asyncio tasks",
                        fatal=True,
                    )
                    self._record_failure(failure, managed, PluginEventKind.PLUGIN_HOOK_FAILED)
                    break
                if self._new_fatal_failures(failure_start):
                    break
            if self._new_fatal_failures(failure_start):
                await self._cleanup_after_failure(started=False)
                self._raise_new_failures("create", failure_start)
            self._state = PluginHostState.CREATED
            self._publish_snapshot()
            return self.snapshot

    async def prepare(self, *, timeout_seconds: float | None = None) -> PluginHostSnapshot:
        """Prepare every created plugin using its root-provided scoped services."""

        self._require_owner_loop()
        hook_timeout = _optional_positive_seconds(timeout_seconds, "prepare timeout_seconds")
        async with self._lifecycle_lock:
            if self._state in {
                PluginHostState.PREPARED,
                PluginHostState.STARTED,
                PluginHostState.DEGRADED,
                PluginHostState.STOPPED,
            }:
                return self.snapshot
            if self._state is not PluginHostState.CREATED:
                raise PluginHostStateError(f"PluginHost prepare is invalid while state is {self._state.value}")
            failure_start = len(self._failures)
            for managed in self._instances:
                managed.prepare_entered = True
                self._emit(PluginEventKind.PLUGIN_PREPARE_STARTED, PluginLifecyclePhase.PREPARE, managed)
                failure = await self._invoke_hook(
                    managed,
                    PluginLifecyclePhase.PREPARE,
                    lambda managed=managed: managed.plugin.prepare(
                        PluginRuntimeContext(
                            run_id=self._run_id,
                            plan_digest=self._plan_digest,
                            binding=managed.binding,
                            services=managed.registration.services,
                        )
                    ),
                    timeout_seconds=hook_timeout,
                )
                if failure is not None:
                    self._record_failure(failure, managed, self._failure_event_kind(failure))
                    break
                managed.state = PluginInstanceState.PREPARED
                self._emit(PluginEventKind.PLUGIN_PREPARED, PluginLifecyclePhase.PREPARE, managed)
                if self._new_fatal_failures(failure_start):
                    break
            if self._new_fatal_failures(failure_start):
                await self._cleanup_after_failure(started=False)
                self._raise_new_failures("prepare", failure_start)
            self._state = PluginHostState.PREPARED
            self._publish_snapshot()
            return self.snapshot

    async def start(self, *, timeout_seconds: float | None = None) -> PluginHostSnapshot:
        """Start every prepared plugin after consumers and interfaces are ready."""

        self._require_owner_loop()
        hook_timeout = _optional_positive_seconds(timeout_seconds, "start timeout_seconds")
        async with self._lifecycle_lock:
            if self._state in {PluginHostState.STARTED, PluginHostState.DEGRADED}:
                return self.snapshot
            if self._state is not PluginHostState.PREPARED:
                raise PluginHostStateError(f"PluginHost start is invalid while state is {self._state.value}")
            failure_start = len(self._failures)
            for managed in self._instances:
                managed.start_entered = True
                self._emit(PluginEventKind.PLUGIN_START_STARTED, PluginLifecyclePhase.START, managed)
                failure = await self._invoke_hook(
                    managed,
                    PluginLifecyclePhase.START,
                    lambda managed=managed: managed.plugin.start(),
                    timeout_seconds=hook_timeout,
                )
                if failure is not None:
                    self._record_failure(failure, managed, self._failure_event_kind(failure))
                    break
                managed.state = PluginInstanceState.STARTED
                self._emit(PluginEventKind.PLUGIN_STARTED, PluginLifecyclePhase.START, managed)
                if self._new_fatal_failures(failure_start):
                    break
            if self._new_fatal_failures(failure_start):
                await self._cleanup_after_failure(started=True)
                self._raise_new_failures("start", failure_start)
            self._state = PluginHostState.DEGRADED if self._has_nonfatal_failures() else PluginHostState.STARTED
            self._publish_snapshot()
            return self.snapshot

    async def stop(
        self,
        reason: PluginStopReason = PluginStopReason.RUNTIME_STOPPED,
        *,
        deadline: float | None = None,
    ) -> PluginHostSnapshot:
        """Stop entered plugins in reverse order and cancel residual managed tasks."""

        self._require_owner_loop()
        if not isinstance(reason, PluginStopReason):
            raise PluginHostError("PluginHost stop reason must be PluginStopReason")
        absolute_deadline = _optional_absolute_deadline(deadline, "stop deadline")
        async with self._lifecycle_lock:
            if self._state is PluginHostState.CLOSED or all(
                not item.start_entered or item.stop_attempted for item in self._instances
            ):
                return self.snapshot
            failure_start = len(self._failures)
            await self._stop_instances(reason, deadline=absolute_deadline)
            await self._cancel_residual_tasks(deadline=absolute_deadline)
            if self._new_failures(failure_start):
                self._state = PluginHostState.FAILED
                self._publish_snapshot()
                self._raise_new_failures("stop", failure_start)
            self._state = PluginHostState.STOPPED
            self._publish_snapshot()
            return self.snapshot

    async def stop_role(
        self,
        role: str,
        reason: PluginStopReason,
        *,
        timeout_by_instance: dict[str, float] | None = None,
        deadline: float | None = None,
        cleanup_reserve_seconds: float = 0.0,
    ) -> PluginRoleStopReport:
        """Stop exactly one role without disturbing later terminal observers.

        Unlike :meth:`stop`, this operation reports failures instead of raising
        so the application can attempt every finalizer under one global budget.
        """

        self._require_owner_loop()
        if role not in _ROLE_ORDER:
            raise PluginHostError("PluginHost stop_role role is invalid")
        if not isinstance(reason, PluginStopReason):
            raise PluginHostError("PluginHost stop_role reason must be PluginStopReason")
        normalized: dict[str, float] | None = None
        if deadline is not None and (type(deadline) not in {int, float} or not math.isfinite(float(deadline))):
            raise PluginHostError("stop_role deadline must be finite numeric or None")
        if type(cleanup_reserve_seconds) not in {int, float}:
            raise PluginHostError("cleanup_reserve_seconds must be numeric")
        reserve = float(cleanup_reserve_seconds)
        if not math.isfinite(reserve) or reserve < 0.0:
            raise PluginHostError("cleanup_reserve_seconds must be finite and non-negative")
        if timeout_by_instance is not None:
            if type(timeout_by_instance) is not dict:
                raise PluginHostError("timeout_by_instance must be an exact dict or None")
            normalized = {}
            for instance, value in timeout_by_instance.items():
                if type(instance) is not str or not instance:
                    raise PluginHostError("timeout_by_instance keys must be non-empty strings")
                if type(value) not in {int, float}:
                    raise PluginHostError("timeout_by_instance values must be numeric")
                timeout = float(value)
                if not math.isfinite(timeout) or timeout < 0.0:
                    raise PluginHostError("timeout_by_instance values must be finite and non-negative")
                normalized[instance] = timeout
        async with self._lifecycle_lock:
            outcomes = await self._stop_instances(
                reason,
                roles=frozenset({role}),
                timeout_by_instance=normalized,
                deadline=None if deadline is None else float(deadline),
                cleanup_reserve_seconds=reserve,
            )
            await self._cancel_residual_tasks(
                roles=frozenset({role}),
                deadline=None if deadline is None else float(deadline),
            )
            if all(not item.start_entered or item.stop_attempted for item in self._instances):
                self._state = PluginHostState.FAILED if self._failures else PluginHostState.STOPPED
            elif self._failures:
                self._state = PluginHostState.FAILED
            self._publish_snapshot()
            return PluginRoleStopReport(role=role, outcomes=outcomes)

    async def close(
        self,
        reason: PluginStopReason = PluginStopReason.RUNTIME_STOPPED,
        *,
        deadline: float | None = None,
    ) -> PluginHostSnapshot:
        """Boundedly release all Host-owned tasks and instances exactly once."""

        self._require_owner_loop()
        if not isinstance(reason, PluginStopReason):
            raise PluginHostError("PluginHost close reason must be PluginStopReason")
        absolute_deadline = _optional_absolute_deadline(deadline, "close deadline")
        async with self._lifecycle_lock:
            if self._state is PluginHostState.CLOSED:
                return self.snapshot
            failure_start = len(self._failures)
            if any(item.start_entered and not item.stop_attempted for item in self._instances):
                await self._stop_instances(reason, deadline=absolute_deadline)
            await self._cancel_residual_tasks(deadline=absolute_deadline)
            await self._close_instances(deadline=absolute_deadline)
            await self._cancel_residual_tasks(deadline=absolute_deadline)
            active = self._active_task_count()
            if active == 0:
                self._restore_task_factory()
            if active == 0 and not self._close_hook_failed and not self._task_factory_restore_failed:
                self._state = PluginHostState.CLOSED
                self._emit(
                    PluginEventKind.PLUGIN_HOST_CLOSED,
                    PluginLifecyclePhase.CLOSE,
                    notify_sink=False,
                )
            else:
                self._state = PluginHostState.FAILED
                self._publish_snapshot()
            new_failures = self._new_failures(failure_start)
            if new_failures:
                self._raise_new_failures("close", failure_start)
            return self.snapshot

    def _create_instance(self, managed: _ManagedInstance) -> PluginFailureRecord | None:
        token = _TASK_OWNER.set((self._owner_token, managed.binding.instance))
        try:
            descriptor = managed.registration.factory.descriptor
            if not isinstance(descriptor, PluginFactoryDescriptor):
                raise PluginContractError("selected factory descriptor must be PluginFactoryDescriptor")
            for name, value in (
                ("plugin_id", descriptor.plugin_id),
                ("plugin_version", descriptor.plugin_version),
                ("api_version", descriptor.api_version),
            ):
                if type(value) is not str:
                    raise PluginContractError(f"selected factory descriptor {name} must be an exact string")
            if descriptor.plugin_id != managed.binding.plugin_id:
                raise PluginContractError("selected factory identity differs from the compiled PluginBinding")
            if descriptor.plugin_version != managed.binding.plugin_version:
                raise PluginContractError("selected factory version differs from the compiled PluginBinding")
            if descriptor.api_version != PLUGIN_API_VERSION:
                raise PluginContractError("selected factory API differs from the FastSim Plugin API")
            if descriptor.api_version != managed.registration.provenance.api_version:
                raise PluginContractError("selected factory API differs from its locked provenance")
            plugin = managed.registration.factory.create(managed.binding)
            if not isinstance(plugin, RuntimePlugin):
                raise PluginContractError("selected factory returned an object outside RuntimePlugin")
            managed.plugin = plugin
            return None
        except BaseException as error:
            return sanitize_plugin_failure(
                error,
                instance=managed.binding.instance,
                plugin_id=managed.binding.plugin_id,
                phase=PluginLifecyclePhase.CREATE,
                fatal=True,
            )
        finally:
            _TASK_OWNER.reset(token)

    async def _invoke_hook(
        self,
        managed: _ManagedInstance,
        phase: PluginLifecyclePhase,
        invoke: Callable[[], Awaitable[None]],
        *,
        timeout_seconds: float | None = None,
        deadline: float | None = None,
    ) -> PluginFailureRecord | None:
        hook_timeout = self._hook_timeout(phase) if timeout_seconds is None else timeout_seconds
        if deadline is not None:
            hook_timeout = min(hook_timeout, max(0.0, deadline - time.monotonic()))
        if hook_timeout <= 0.0:
            return timeout_failure(
                instance=managed.binding.instance,
                plugin_id=managed.binding.plugin_id,
                phase=phase,
                timeout_seconds=1e-9,
                message=f"plugin {phase.value} hook had no global cleanup budget remaining",
            )
        token = _TASK_OWNER.set((self._owner_token, managed.binding.instance))
        task: asyncio.Task[Any] | None = None
        try:
            awaitable = invoke()
            if not inspect.iscoroutine(awaitable):
                if inspect.isawaitable(awaitable):
                    close = getattr(awaitable, "close", None)
                    if callable(close):
                        close()
                raise PluginContractError(f"plugin {phase.value} hook must return a native coroutine")
            task = asyncio.create_task(
                awaitable,
                name=f"fastsim-plugin-{managed.binding.instance}-{phase.value}",
            )
            self._hook_tasks.add(task)
        except BaseException as error:
            return sanitize_plugin_failure(
                error,
                instance=managed.binding.instance,
                plugin_id=managed.binding.plugin_id,
                phase=phase,
                fatal=True,
            )
        finally:
            _TASK_OWNER.reset(token)

        assert task is not None
        cancel_timeout = self._options.task_cancel_timeout_seconds
        if deadline is not None:
            cancel_timeout = min(cancel_timeout, max(0.0, deadline - time.monotonic()))
        try:
            done, _ = await asyncio.wait((task,), timeout=hook_timeout)
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.wait((task,), timeout=cancel_timeout)
            raise
        if not done:
            task.cancel()
            cancel_timeout = self._options.task_cancel_timeout_seconds
            if deadline is not None:
                cancel_timeout = min(cancel_timeout, max(0.0, deadline - time.monotonic()))
            await asyncio.wait((task,), timeout=cancel_timeout)
            return timeout_failure(
                instance=managed.binding.instance,
                plugin_id=managed.binding.plugin_id,
                phase=phase,
                timeout_seconds=hook_timeout,
                message=f"plugin {phase.value} hook exceeded {hook_timeout:g} seconds",
            )
        try:
            task.result()
        except BaseException as error:
            return sanitize_plugin_failure(
                error,
                instance=managed.binding.instance,
                plugin_id=managed.binding.plugin_id,
                phase=phase,
                fatal=True,
            )
        return None

    def _hook_timeout(self, phase: PluginLifecyclePhase) -> float:
        if phase is PluginLifecyclePhase.PREPARE:
            return self._options.prepare_hook_timeout_seconds
        if phase is PluginLifecyclePhase.START:
            return self._options.start_hook_timeout_seconds
        if phase in {PluginLifecyclePhase.STOP, PluginLifecyclePhase.CLOSE}:
            return self._options.cleanup_hook_timeout_seconds
        raise PluginContractError(f"plugin phase {phase.value} has no asynchronous hook timeout")

    async def _stop_instances(
        self,
        reason: PluginStopReason,
        *,
        roles: frozenset[str] | None = None,
        timeout_by_instance: dict[str, float] | None = None,
        deadline: float | None = None,
        cleanup_reserve_seconds: float = 0.0,
    ) -> tuple[PluginRoleStopOutcome, ...]:
        outcomes: list[PluginRoleStopOutcome] = []
        for managed in reversed(self._instances):
            if roles is not None and managed.binding.role not in roles:
                continue
            if not managed.start_entered or managed.stop_attempted or managed.plugin is None:
                continue
            managed.stop_attempted = True
            self._emit(PluginEventKind.PLUGIN_STOP_STARTED, PluginLifecyclePhase.STOP, managed)
            timeout = None if timeout_by_instance is None else timeout_by_instance.get(managed.binding.instance)
            if deadline is not None:
                live = max(0.0, deadline - time.monotonic() - cleanup_reserve_seconds)
                timeout = live if timeout is None else min(timeout, live)
            if timeout is not None and timeout <= 0.0:
                failure = timeout_failure(
                    instance=managed.binding.instance,
                    plugin_id=managed.binding.plugin_id,
                    phase=PluginLifecyclePhase.STOP,
                    timeout_seconds=max(timeout, 1e-9),
                    message="plugin stop hook had no terminal budget remaining",
                )
            else:
                failure = await self._invoke_hook(
                    managed,
                    PluginLifecyclePhase.STOP,
                    lambda managed=managed: managed.plugin.stop(reason),
                    timeout_seconds=timeout,
                    deadline=deadline,
                )
            if failure is not None:
                self._record_failure(failure, managed, self._failure_event_kind(failure))
                outcomes.append(
                    PluginRoleStopOutcome(
                        instance=managed.binding.instance,
                        role=managed.binding.role,
                        failure=failure,
                    )
                )
                continue
            managed.state = PluginInstanceState.STOPPED
            self._emit(PluginEventKind.PLUGIN_STOPPED, PluginLifecyclePhase.STOP, managed)
            outcomes.append(
                PluginRoleStopOutcome(
                    instance=managed.binding.instance,
                    role=managed.binding.role,
                    failure=None,
                )
            )
        return tuple(outcomes)

    async def _close_instances(self, *, deadline: float | None = None) -> None:
        for managed in reversed(self._instances):
            if managed.plugin is None or managed.close_attempted:
                continue
            managed.close_attempted = True
            self._emit(PluginEventKind.PLUGIN_CLOSE_STARTED, PluginLifecyclePhase.CLOSE, managed)
            failure = await self._invoke_hook(
                managed,
                PluginLifecyclePhase.CLOSE,
                lambda managed=managed: managed.plugin.close(),
                deadline=deadline,
            )
            if failure is not None:
                self._close_hook_failed = True
                self._record_failure(failure, managed, self._failure_event_kind(failure))
                continue
            managed.state = PluginInstanceState.CLOSED
            self._emit(PluginEventKind.PLUGIN_CLOSED, PluginLifecyclePhase.CLOSE, managed)

    async def _cleanup_after_failure(self, *, started: bool) -> None:
        if started:
            await self._stop_instances(PluginStopReason.FAILED)
        await self._cancel_residual_tasks()
        await self._close_instances()
        await self._cancel_residual_tasks()
        if self._active_task_count() == 0:
            self._restore_task_factory()
        self._state = (
            PluginHostState.CLOSED
            if self._active_task_count() == 0 and not self._close_hook_failed and not self._task_factory_restore_failed
            else PluginHostState.FAILED
        )
        self._publish_snapshot()

    async def _cancel_residual_tasks(
        self,
        *,
        roles: frozenset[str] | None = None,
        deadline: float | None = None,
    ) -> None:
        pending = tuple(
            task
            for managed in self._instances
            if roles is None or managed.binding.role in roles
            for task in tuple(managed.active_tasks)
            if not task.done()
        )
        if not pending:
            return
        for task in pending:
            task.cancel()
        wait_timeout = self._options.task_cancel_timeout_seconds
        if deadline is not None:
            wait_timeout = min(wait_timeout, max(0.0, deadline - time.monotonic()))
        _, still_pending = await asyncio.wait(pending, timeout=wait_timeout)
        for task in still_pending:
            managed = self._managed_for_task(task)
            if managed is None:
                continue
            failure = timeout_failure(
                instance=managed.binding.instance,
                plugin_id=managed.binding.plugin_id,
                phase=PluginLifecyclePhase.TASK_CLEANUP,
                timeout_seconds=max(wait_timeout, 1e-9),
                message=(f"managed plugin task did not finish after cancellation within {wait_timeout:g} seconds"),
            )
            if managed.failure != failure:
                self._record_failure(failure, managed, PluginEventKind.PLUGIN_LIFECYCLE_TIMEOUT)

    def _install_task_factory(self) -> None:
        if self._task_factory_installed:
            return
        previous = self._previous_task_factory

        def task_factory(
            loop: asyncio.AbstractEventLoop,
            coroutine: Any,
            context: contextvars.Context | None = None,
        ) -> asyncio.Task[Any]:
            if previous is None:
                task = asyncio.tasks.Task(coroutine, loop=loop, context=context)
            elif context is None:
                task = previous(loop, coroutine)
            else:
                task = previous(loop, coroutine, context=context)
            if not isinstance(task, asyncio.Task):
                raise PluginContractError("the existing application task factory returned a non-Task value")
            owner = context.get(_TASK_OWNER) if context is not None else _TASK_OWNER.get()
            if owner is not None and owner[0] is self._owner_token:
                managed = self._managed(owner[1])
                if managed is not None:
                    managed.task_creation_count += 1
                    managed.active_tasks.add(task)
                    task.add_done_callback(self._managed_task_done)
                    self._publish_snapshot()
            return task

        self._task_factory = task_factory
        self._loop.set_task_factory(task_factory)
        self._task_factory_installed = True

    def _restore_task_factory(self) -> None:
        if not self._task_factory_installed:
            return
        if self._loop.get_task_factory() is not self._task_factory:
            failure = PluginFailureRecord(
                instance=None,
                plugin_id=None,
                phase=PluginLifecyclePhase.TASK_CLEANUP,
                error_type="PluginContractError",
                message="application task factory changed while PluginHost owned task tracking",
                fatal=True,
            )
            self._failures.append(failure)
            self._task_factory_restore_failed = True
            self._state = PluginHostState.FAILED
            self._emit(
                PluginEventKind.PLUGIN_HOST_FAILED,
                PluginLifecyclePhase.TASK_CLEANUP,
                failure=failure,
                notify_sink=False,
            )
            # Another application component now owns the loop factory.  Do not
            # overwrite its hook while releasing our own tracking state.
            self._task_factory_installed = False
            self._task_factory = None
            return
        self._loop.set_task_factory(self._previous_task_factory)
        self._task_factory_installed = False
        self._task_factory = None

    def _managed_task_done(self, task: asyncio.Task[Any]) -> None:
        managed = self._managed_for_task(task)
        if managed is None:
            return
        managed.active_tasks.discard(task)
        if task in self._hook_tasks:
            self._hook_tasks.discard(task)
            _consume_task(task)
            self._publish_snapshot()
            return
        if task.cancelled():
            self._emit(PluginEventKind.PLUGIN_TASK_CANCELLED, PluginLifecyclePhase.TASK, managed)
            return
        try:
            error = task.exception()
        except BaseException as inspection_error:
            error = inspection_error
        if error is None:
            self._emit(PluginEventKind.PLUGIN_TASK_COMPLETED, PluginLifecyclePhase.TASK, managed)
            return
        # One unhandled background failure invalidates the whole plugin
        # instance.  Revoke its ability to keep doing work immediately by
        # cancelling sibling tasks; the CompositionRoot fault policy revokes
        # its scoped services and decides whether the Run degrades or fails.
        for sibling in tuple(managed.active_tasks):
            if not sibling.done():
                sibling.cancel()
        fatal = managed.binding.role != "interface"
        failure = sanitize_plugin_failure(
            error,
            instance=managed.binding.instance,
            plugin_id=managed.binding.plugin_id,
            phase=PluginLifecyclePhase.TASK,
            fatal=fatal,
        )
        self._record_failure(failure, managed, PluginEventKind.PLUGIN_TASK_FAILED)

    def _record_failure(
        self,
        failure: PluginFailureRecord,
        managed: _ManagedInstance | None,
        event_kind: PluginEventKind,
    ) -> None:
        self._failures.append(failure)
        if managed is not None:
            managed.failure = failure
            managed.state = PluginInstanceState.FAILED
        self._state = PluginHostState.FAILED if failure.fatal else PluginHostState.DEGRADED
        self._emit(event_kind, failure.phase, managed, failure=failure, notify_sink=False)
        self._emit(
            PluginEventKind.PLUGIN_HOST_FAILED if failure.fatal else PluginEventKind.PLUGIN_HOST_DEGRADED,
            failure.phase,
            managed,
            failure=failure,
            notify_sink=True,
        )

    def _emit(
        self,
        kind: PluginEventKind,
        phase: PluginLifecyclePhase,
        managed: _ManagedInstance | None = None,
        *,
        failure: PluginFailureRecord | None = None,
        notify_sink: bool = False,
    ) -> PluginHostEvent:
        self._sequence += 1
        binding = None if managed is None else managed.binding
        provenance = None if managed is None else managed.registration.provenance
        event = PluginHostEvent(
            run_id=self._run_id,
            plan_digest=self._plan_digest,
            sequence=self._sequence,
            captured_monotonic_ns=time.monotonic_ns(),
            kind=kind,
            phase=phase,
            application_thread_id=self._application_thread_id,
            instance=None if binding is None else binding.instance,
            plugin_id=None if binding is None else binding.plugin_id,
            plugin_version=None if binding is None else binding.plugin_version,
            manifest_sha256=None if binding is None else binding.manifest_sha256,
            variant=None if binding is None else binding.variant,
            provenance=provenance,
            failure=failure,
        )
        self._events.append(event)
        self._event_cache = tuple(self._events)
        self._publish_snapshot()
        if notify_sink and self._fault_sink is not None:
            # A task done callback inherits the context that was active when the
            # callback was registered.  Clear plugin ownership before handing a
            # fault to the application supervisor so supervisor work cannot be
            # mistaken for (and later cancelled as) plugin-owned work.
            owner_token = _TASK_OWNER.set(None)
            try:
                self._fault_sink(event)
            except BaseException as error:
                sink_failure = sanitize_plugin_failure(
                    error,
                    instance=None,
                    plugin_id=None,
                    phase=PluginLifecyclePhase.EVENT_SINK,
                    fatal=True,
                )
                self._failures.append(sink_failure)
                self._state = PluginHostState.FAILED
                self._emit(
                    PluginEventKind.PLUGIN_HOST_FAILED,
                    PluginLifecyclePhase.EVENT_SINK,
                    failure=sink_failure,
                    notify_sink=False,
                )
            finally:
                _TASK_OWNER.reset(owner_token)
        return event

    def _build_snapshot(self) -> PluginHostSnapshot:
        instances = tuple(
            PluginInstanceSnapshot(
                instance=managed.binding.instance,
                role=managed.binding.role,
                plugin_id=managed.binding.plugin_id,
                plugin_version=managed.binding.plugin_version,
                manifest_sha256=managed.binding.manifest_sha256,
                variant=managed.binding.variant,
                provenance=managed.registration.provenance,
                state=managed.state,
                active_task_count=sum(not task.done() for task in managed.active_tasks),
                failure=managed.failure,
            )
            for managed in self._instances
        )
        return PluginHostSnapshot(
            run_id=self._run_id,
            plan_digest=self._plan_digest,
            state=self._state,
            event_sequence=self._sequence,
            instances=instances,
            failures=tuple(self._failures),
            active_task_count=sum(item.active_task_count for item in instances),
        )

    def _publish_snapshot(self) -> None:
        self._snapshot_cache = self._build_snapshot()

    def _managed(self, instance: str) -> _ManagedInstance | None:
        return next((item for item in self._instances if item.binding.instance == instance), None)

    def _managed_for_task(self, task: asyncio.Task[Any]) -> _ManagedInstance | None:
        return next((item for item in self._instances if task in item.active_tasks), None)

    def _active_task_count(self) -> int:
        return sum(not task.done() for item in self._instances for task in item.active_tasks)

    def _require_owner_loop(self) -> None:
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if current_loop is not self._loop or threading.get_ident() != self._application_thread_id:
            raise PluginHostThreadAffinityError(
                "PluginHost lifecycle methods must run on the owning application asyncio loop"
            )

    def _new_failures(self, start: int) -> tuple[PluginFailureRecord, ...]:
        return tuple(self._failures[start:])

    def _new_fatal_failures(self, start: int) -> tuple[PluginFailureRecord, ...]:
        return tuple(item for item in self._failures[start:] if item.fatal)

    def _has_nonfatal_failures(self) -> bool:
        return any(not item.fatal for item in self._failures)

    @staticmethod
    def _failure_event_kind(failure: PluginFailureRecord) -> PluginEventKind:
        if failure.error_type == "PluginHookTimeoutError":
            return PluginEventKind.PLUGIN_LIFECYCLE_TIMEOUT
        return PluginEventKind.PLUGIN_HOOK_FAILED

    def _raise_new_failures(self, operation: str, start: int) -> None:
        failures = self._new_failures(start)
        if not failures:
            return
        if len(failures) == 1 and failures[0].error_type == "PluginHookTimeoutError":
            error: PluginLifecycleError = PluginHookTimeoutError(operation, failures)
        else:
            error = PluginLifecycleError(operation, failures)
        error.__cause__ = None
        error.__context__ = None
        raise error from None


def _positive_seconds(value: object, name: str) -> float:
    try:
        if type(value) is float:
            result = float.__float__(value)
        elif type(value) is int:
            result = float(int.__int__(value))
        else:
            raise TypeError
    except (OverflowError, TypeError, ValueError) as error:
        raise PluginHostError(f"{name} must be a finite positive number") from error
    if not math.isfinite(result) or result <= 0.0:
        raise PluginHostError(f"{name} must be a finite positive number")
    return result


def _optional_positive_seconds(value: object, name: str) -> float | None:
    if value is None:
        return None
    return _positive_seconds(value, name)


def _optional_absolute_deadline(value: object, name: str) -> float | None:
    if value is None:
        return None
    if type(value) not in {int, float}:
        raise PluginHostError(f"{name} must be finite numeric or None")
    result = float(value)
    if not math.isfinite(result):
        raise PluginHostError(f"{name} must be finite numeric or None")
    return result


def _consume_task(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    try:
        task.exception()
    except BaseException:
        return


__all__ = ("PluginHost", "PluginHostOptions")
