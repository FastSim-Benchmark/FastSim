from __future__ import annotations

import asyncio
import dataclasses
import threading
import time
from dataclasses import dataclass
from typing import Any

import pytest

import fastsim.plugins as public_plugins
from fastsim.plan import FrozenDict
from fastsim.plugins import (
    PluginBinding,
    PluginEventKind,
    PluginFactoryDescriptor,
    PluginFactoryProvenance,
    PluginHookTimeoutError,
    PluginHostState,
    PluginHostThreadAffinityError,
    PluginLifecyclePhase,
    PluginRuntimeContext,
    PluginServiceAccessError,
    PluginServiceRevokedError,
    PluginServices,
    PluginStopReason,
)
from fastsim.plugins.host import PluginHost, PluginHostOptions, PluginHostRegistration


@dataclass(frozen=True)
class _NativeService:
    service_id: str
    native: object


def _binding(instance: str = "worker", role: str = "extension") -> PluginBinding:
    return PluginBinding(
        instance=instance,
        component=FrozenDict(
            {
                "identity": "plugin://example/task-owner",
                "manifest_sha256": "a" * 64,
                "variant": "*",
                "version": "1.0.0",
            }
        ),
        role=role,
        requirements=FrozenDict(),
        bindings=FrozenDict(),
        access=FrozenDict(),
        session=FrozenDict(),
        config=FrozenDict({"secret": "PRIVATE-CONFIG-MUST-NOT-LEAK"}),
    )


def _registration(plugin, *, instance: str = "worker", role: str = "extension", native: object | None = None):
    binding = _binding(instance, role)

    class Factory:
        descriptor = PluginFactoryDescriptor(binding.plugin_id, binding.plugin_version)

        @staticmethod
        def create(received: PluginBinding):
            assert received is binding
            return plugin

    services = PluginServices()
    if native is not None:
        services = PluginServices({"run.info": _NativeService("fastsim.run-info@1", native)})
    return PluginHostRegistration(
        binding=binding,
        services=services,
        factory=Factory(),
        provenance=PluginFactoryProvenance(
            distribution="fastsim-plugin-task-owner",
            distribution_version="1.0.0",
            entry_point="fastsim_task_owner",
            entry_point_value="fastsim_task_owner.plugin:create_factory",
        ),
    )


def _host(plugin, **kwargs) -> PluginHost:
    registration_kwargs = kwargs.pop("registration_kwargs", {})
    return PluginHost(
        (_registration(plugin, **registration_kwargs),),
        run_id="task-host-test",
        plan_digest="d" * 64,
        **kwargs,
    )


class _BasePlugin:
    async def prepare(self, context: PluginRuntimeContext) -> None:
        self.context = context

    async def start(self) -> None:
        return None

    async def stop(self, reason: PluginStopReason) -> None:
        return None

    async def close(self) -> None:
        return None


class _NestedTaskPlugin(_BasePlugin):
    def __init__(self) -> None:
        self.child_started = asyncio.Event()
        self.never = asyncio.Event()

    async def start(self) -> None:
        async def child() -> None:
            self.child_started.set()
            await self.never.wait()

        async def parent() -> None:
            child_task = asyncio.create_task(child(), name="plugin-owned-child")
            del child_task
            await self.never.wait()

        parent_task = asyncio.create_task(parent(), name="plugin-owned-parent")
        del parent_task
        await self.child_started.wait()


def test_create_task_and_descendants_are_owned_consumed_and_zero_after_close() -> None:
    async def scenario() -> None:
        plugin = _NestedTaskPlugin()
        loop = asyncio.get_running_loop()
        loop_errors: list[dict[str, Any]] = []
        loop.set_exception_handler(lambda _loop, context: loop_errors.append(dict(context)))
        host = _host(plugin)
        await host.create()
        await host.prepare()
        await host.start()
        assert host.snapshot.active_task_count == 2

        await host.close()
        await asyncio.sleep(0)
        assert host.snapshot.state is PluginHostState.CLOSED
        assert host.snapshot.active_task_count == 0
        assert sum(event.kind is PluginEventKind.PLUGIN_TASK_CANCELLED for event in host.events) == 2
        assert loop_errors == []

    asyncio.run(scenario())


class _BackgroundFailurePlugin(_BasePlugin):
    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.trigger = asyncio.Event()

    async def start(self) -> None:
        async def fail_later() -> None:
            await self.trigger.wait()
            raise self.error

        failure_task = asyncio.create_task(fail_later(), name="plugin-background-failure")
        del failure_task


class _BackgroundFailureWithSiblingPlugin(_BackgroundFailurePlugin):
    def __init__(self, error: BaseException) -> None:
        super().__init__(error)
        self.sibling_cancelled = asyncio.Event()

    async def start(self) -> None:
        await super().start()

        async def sibling() -> None:
            try:
                await asyncio.Event().wait()
            finally:
                self.sibling_cancelled.set()

        sibling_task = asyncio.create_task(sibling(), name="plugin-background-sibling")
        del sibling_task


class _NativeText(str):
    def __new__(cls, value: str, native: object):
        result = super().__new__(cls, value)
        result.native = native
        return result


class _NativeFailure(RuntimeError):
    def __init__(self, native: object) -> None:
        super().__init__("native failure")
        self.native = native

    def __str__(self) -> str:
        return _NativeText("hostile background failure", self.native)


def _walk_public(value: object, seen: set[int] | None = None):
    if seen is None:
        seen = set()
    if id(value) in seen:
        return
    seen.add(id(value))
    yield value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        for field in dataclasses.fields(value):
            yield from _walk_public(getattr(value, field.name), seen)
    elif isinstance(value, tuple):
        for item in value:
            yield from _walk_public(item, seen)


@pytest.mark.parametrize(
    ("role", "expected_state", "expected_host_event"),
    (
        ("interface", PluginHostState.DEGRADED, PluginEventKind.PLUGIN_HOST_DEGRADED),
        ("extension", PluginHostState.FAILED, PluginEventKind.PLUGIN_HOST_FAILED),
    ),
)
def test_background_failure_is_consumed_sanitized_and_applies_role_policy(
    role: str,
    expected_state: PluginHostState,
    expected_host_event: PluginEventKind,
) -> None:
    async def scenario() -> None:
        native = object()
        plugin = _BackgroundFailurePlugin(_NativeFailure(native))
        sink_events = []
        loop_errors: list[dict[str, Any]] = []
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, context: loop_errors.append(dict(context)))
        host = _host(
            plugin,
            registration_kwargs={"role": role, "native": native},
            fault_sink=sink_events.append,
        )
        await host.create()
        await host.prepare()
        await host.start()
        plugin.trigger.set()
        for _ in range(4):
            await asyncio.sleep(0)

        assert host.snapshot.state is expected_state
        assert host.snapshot.failures[-1].error_type == "_NativeFailure"
        assert type(host.snapshot.failures[-1].message) is str
        assert host.snapshot.failures[-1].message == "hostile background failure"
        assert [event.kind for event in sink_events] == [expected_host_event]
        assert all(isinstance(event, tuple(public_plugins.PluginHostEvent.__mro__[:1])) for event in sink_events)
        public_values = tuple(_walk_public((host.snapshot, host.events, tuple(sink_events))))
        assert native not in public_values
        assert "PRIVATE-CONFIG-MUST-NOT-LEAK" not in public_values
        assert not any(isinstance(value, BaseException) for value in public_values)

        await host.close()
        await asyncio.sleep(0)
        assert loop_errors == []

    asyncio.run(scenario())


def test_background_failure_cancels_all_sibling_work_for_that_instance() -> None:
    async def scenario() -> None:
        plugin = _BackgroundFailureWithSiblingPlugin(RuntimeError("plugin failed"))
        host = _host(plugin, registration_kwargs={"role": "interface"})
        await host.create()
        await host.prepare()
        await host.start()
        assert host.snapshot.active_task_count == 2

        plugin.trigger.set()
        await asyncio.wait_for(plugin.sibling_cancelled.wait(), timeout=0.1)
        for _ in range(3):
            await asyncio.sleep(0)

        assert host.snapshot.state is PluginHostState.DEGRADED
        assert host.snapshot.active_task_count == 0
        assert sum(event.kind is PluginEventKind.PLUGIN_TASK_FAILED for event in host.events) == 1
        assert sum(event.kind is PluginEventKind.PLUGIN_TASK_CANCELLED for event in host.events) == 1
        await host.close()

    asyncio.run(scenario())


class _HungPreparePlugin(_BasePlugin):
    async def prepare(self, context: PluginRuntimeContext) -> None:
        await asyncio.Event().wait()


def test_hung_hook_is_bounded_cancelled_closed_and_raises_typed_timeout() -> None:
    async def scenario() -> None:
        host = _host(
            _HungPreparePlugin(),
            options=PluginHostOptions(
                prepare_hook_timeout_seconds=0.01,
                start_hook_timeout_seconds=0.01,
                cleanup_hook_timeout_seconds=0.01,
                task_cancel_timeout_seconds=0.01,
            ),
        )
        await host.create()
        started = time.monotonic()
        with pytest.raises(PluginHookTimeoutError) as caught:
            await host.prepare()
        assert time.monotonic() - started < 0.25
        assert caught.value.failures[0].phase is PluginLifecyclePhase.PREPARE
        assert caught.value.failures[0].timeout_seconds == 0.01
        assert caught.value.__cause__ is caught.value.__context__ is None
        assert host.snapshot.state is PluginHostState.CLOSED
        assert host.snapshot.active_task_count == 0
        assert any(event.kind is PluginEventKind.PLUGIN_LIFECYCLE_TIMEOUT for event in host.events)

    asyncio.run(scenario())


class _PhaseBudgetPlugin(_BasePlugin):
    async def prepare(self, context: PluginRuntimeContext) -> None:
        self.context = context
        await asyncio.sleep(0.025)

    async def start(self) -> None:
        await asyncio.sleep(0.025)

    async def stop(self, reason: PluginStopReason) -> None:
        del reason
        await asyncio.Event().wait()


def test_startup_timeout_overrides_do_not_expand_cleanup_budget() -> None:
    async def scenario() -> None:
        options = PluginHostOptions(
            prepare_hook_timeout_seconds=0.01,
            start_hook_timeout_seconds=0.01,
            cleanup_hook_timeout_seconds=0.01,
            task_cancel_timeout_seconds=0.01,
        )
        host = _host(_PhaseBudgetPlugin(), options=options)
        await host.create()
        await host.prepare(timeout_seconds=0.1)
        await host.start(timeout_seconds=0.1)

        with pytest.raises(PluginHookTimeoutError) as caught:
            await host.close()
        stop_failure = next(failure for failure in caught.value.failures if failure.phase is PluginLifecyclePhase.STOP)
        assert stop_failure.timeout_seconds == options.cleanup_hook_timeout_seconds
        assert host.snapshot.active_task_count == 0

    asyncio.run(scenario())


def test_phase_timeout_defaults_are_intentionally_distinct() -> None:
    options = PluginHostOptions()
    assert options.prepare_hook_timeout_seconds == 1200.0
    assert options.start_hook_timeout_seconds == 30.0
    assert options.cleanup_hook_timeout_seconds == 5.0


class _CancellationResistantPlugin(_BasePlugin):
    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.started = asyncio.Event()

    async def start(self) -> None:
        async def resist() -> None:
            self.started.set()
            while not self.release.is_set():
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    continue

        resistant_task = asyncio.create_task(resist(), name="plugin-cancellation-resistant")
        del resistant_task
        await self.started.wait()


def test_cancellation_resistant_task_never_produces_false_closed_or_unbounded_wait() -> None:
    async def scenario() -> None:
        plugin = _CancellationResistantPlugin()
        host = _host(
            plugin,
            options=PluginHostOptions(
                prepare_hook_timeout_seconds=0.02,
                start_hook_timeout_seconds=0.02,
                cleanup_hook_timeout_seconds=0.02,
                task_cancel_timeout_seconds=0.01,
            ),
        )
        await host.create()
        await host.prepare()
        await host.start()
        started = time.monotonic()
        with pytest.raises(PluginHookTimeoutError):
            await host.close()
        assert time.monotonic() - started < 0.25
        assert host.snapshot.state is PluginHostState.FAILED
        assert host.snapshot.active_task_count == 1

        plugin.release.set()
        for _ in range(4):
            await asyncio.sleep(0)
        await host.close()
        assert host.snapshot.state is PluginHostState.CLOSED
        assert host.snapshot.active_task_count == 0

    asyncio.run(scenario())


def test_existing_application_task_factory_is_chained_and_restored() -> None:
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        calls: list[str] = []

        def previous_factory(loop, coroutine, context=None):
            calls.append(type(coroutine).__name__)
            return asyncio.tasks.Task(coroutine, loop=loop, context=context)

        loop.set_task_factory(previous_factory)
        plugin = _NestedTaskPlugin()
        host = _host(plugin)
        await host.create()
        await host.prepare()
        await host.start()
        assert host.snapshot.active_task_count == 2
        await host.close()
        assert loop.get_task_factory() is previous_factory
        assert calls
        loop.set_task_factory(None)

    asyncio.run(scenario())


def test_host_never_overwrites_a_task_factory_installed_by_another_owner() -> None:
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        host = _host(_BasePlugin())
        await host.create()
        await host.prepare()
        await host.start()

        def replacement(loop, coroutine, context=None):
            return asyncio.tasks.Task(coroutine, loop=loop, context=context)

        loop.set_task_factory(replacement)
        with pytest.raises(Exception, match="task factory changed"):
            await host.close()
        assert loop.get_task_factory() is replacement
        assert host.snapshot.state is PluginHostState.FAILED

        await host.close()
        assert host.snapshot.state is PluginHostState.FAILED
        assert loop.get_task_factory() is replacement
        loop.set_task_factory(None)

    asyncio.run(scenario())


def test_fault_sink_failure_is_sanitized_and_cannot_escape_done_callback() -> None:
    async def scenario() -> None:
        native = object()
        plugin = _BackgroundFailurePlugin(RuntimeError("plugin failed"))

        def broken_sink(_event) -> None:
            raise _NativeFailure(native)

        host = _host(plugin, fault_sink=broken_sink)
        await host.create()
        await host.prepare()
        await host.start()
        plugin.trigger.set()
        for _ in range(4):
            await asyncio.sleep(0)
        assert host.snapshot.state is PluginHostState.FAILED
        assert [failure.phase for failure in host.snapshot.failures][-2:] == [
            PluginLifecyclePhase.TASK,
            PluginLifecyclePhase.EVENT_SINK,
        ]
        assert native not in tuple(_walk_public((host.snapshot, host.events)))
        await host.close()

    asyncio.run(scenario())


def test_fault_sink_tasks_belong_to_application_supervisor_not_failed_plugin() -> None:
    async def scenario() -> None:
        plugin = _BackgroundFailurePlugin(RuntimeError("plugin failed"))
        supervisor_started = asyncio.Event()
        supervisor_release = asyncio.Event()
        supervisor_tasks: list[asyncio.Task[None]] = []

        async def supervise() -> None:
            supervisor_started.set()
            await supervisor_release.wait()

        def fault_sink(_event) -> None:
            supervisor_tasks.append(asyncio.create_task(supervise(), name="application-supervisor"))

        host = _host(
            plugin,
            registration_kwargs={"role": "interface"},
            fault_sink=fault_sink,
        )
        await host.create()
        await host.prepare()
        await host.start()
        plugin.trigger.set()
        await asyncio.wait_for(supervisor_started.wait(), timeout=0.1)

        assert host.snapshot.state is PluginHostState.DEGRADED
        assert host.snapshot.active_task_count == 0
        await host.close()
        assert len(supervisor_tasks) == 1
        assert not supervisor_tasks[0].done()

        supervisor_release.set()
        await supervisor_tasks[0]

    asyncio.run(scenario())


def test_wrong_loop_is_rejected_before_any_plugin_hook() -> None:
    plugin = _BasePlugin()

    async def construct() -> PluginHost:
        return _host(plugin)

    host = asyncio.run(construct())
    with pytest.raises(PluginHostThreadAffinityError):
        asyncio.run(host.create())

    with pytest.raises(PluginHostThreadAffinityError):
        PluginHost((), run_id="outside-loop", plan_digest="d" * 64)


def test_event_history_is_bounded_and_host_construction_stays_internal() -> None:
    async def scenario() -> None:
        host = _host(_BasePlugin(), options=PluginHostOptions(event_history_capacity=3))
        await host.create()
        await host.prepare()
        await host.start()
        await host.close()
        assert len(host.events) == 3
        assert [event.sequence for event in host.events] == sorted(event.sequence for event in host.events)
        assert host.events[-1].sequence == host.snapshot.event_sequence
        assert not hasattr(public_plugins, "PluginHost")
        assert not hasattr(public_plugins, "PluginHostOptions")
        assert not hasattr(public_plugins, "PluginHostRegistration")

    asyncio.run(scenario())


def test_service_access_errors_hold_only_canonical_strings() -> None:
    native = object()
    service_id = _NativeText("fastsim.control@1", native)
    instance = _NativeText("teleop", native)
    reason = _NativeText("grant revoked", native)
    for error_type in (PluginServiceAccessError, PluginServiceRevokedError):
        error = error_type(service_id=service_id, instance=instance, reason=reason)
        assert type(error.service_id) is type(error.instance) is type(error.reason) is str
        assert native not in tuple(_walk_public((error.service_id, error.instance, error.reason)))
        assert error.__cause__ is error.__context__ is None


def test_lifecycle_hooks_run_on_application_thread() -> None:
    class ThreadPlugin(_BasePlugin):
        def __init__(self) -> None:
            self.thread_ids: list[int] = []

        async def prepare(self, context: PluginRuntimeContext) -> None:
            self.thread_ids.append(threading.get_ident())

        async def start(self) -> None:
            self.thread_ids.append(threading.get_ident())

        async def stop(self, reason: PluginStopReason) -> None:
            self.thread_ids.append(threading.get_ident())

        async def close(self) -> None:
            self.thread_ids.append(threading.get_ident())

    async def scenario() -> None:
        application_thread = threading.get_ident()
        plugin = ThreadPlugin()
        host = _host(plugin)
        await host.create()
        await host.prepare()
        await host.start()
        await host.close()
        assert plugin.thread_ids == [application_thread] * 4
        assert {event.application_thread_id for event in host.events} == {application_thread}

    asyncio.run(scenario())
