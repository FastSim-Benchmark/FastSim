from __future__ import annotations

import asyncio
import threading
from dataclasses import replace
from types import MappingProxyType, SimpleNamespace
from typing import Any, cast

import pytest
from tests.unit.application.test_service_broker import (
    _Executor,
    _plugin,
)
from tests.unit.application.test_service_broker import _plan as broker_plan

from fastsim.api import ApplicationState, EventPublishService, PublishedPluginEvent
from fastsim.api.application import FastSimApplication, _application_plan
from fastsim.application.services import ServiceBroker
from fastsim.control import ControlService
from fastsim.plan import ExecutionPlan, content_digest
from fastsim.plugins import (
    PLUGIN_API_VERSION,
    PluginBinding,
    PluginFactoryDescriptor,
    PluginFactoryProvenance,
    PluginRuntimeContext,
    PluginStopReason,
)
from fastsim.runtime import BackendTick, RuntimeKernel, RuntimeOptions, RuntimeService


class _SteppingBackend:
    def __init__(self) -> None:
        self._tick = 0

    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        del plan, seed
        self._tick = 0
        return BackendTick(0, 0.0)

    def reset(self, *, seed: int) -> BackendTick:
        del seed
        self._tick = 0
        return BackendTick(0, 0.0)

    def step(self) -> BackendTick:
        self._tick += 1
        return BackendTick(self._tick, self._tick / 100.0)

    def read_observation(self, entity_id: str, provider_key: str) -> object:
        raise AssertionError(f"unexpected observation read: {entity_id}.{provider_key}")

    def close(self) -> None:
        return None


class _PublishingPlugin:
    def __init__(self) -> None:
        self.hook_thread_ids: list[int] = []
        self._publisher: EventPublishService | None = None

    async def prepare(self, context: PluginRuntimeContext) -> None:
        self.hook_thread_ids.append(threading.get_ident())
        publisher = cast(EventPublishService, context.services.require("event.publish"))
        self._publisher = publisher
        nested = {"state": "published"}
        mutable_payload = {"phase": "prepare", "steps": [1, nested]}
        publisher.publish("lifecycle.prepared", mutable_payload)
        nested["state"] = "mutated-after-publish"

    async def start(self) -> None:
        self.hook_thread_ids.append(threading.get_ident())
        assert self._publisher is not None
        self._publisher.publish("lifecycle.started", {"phase": "start", "ready": True})

    async def stop(self, reason: PluginStopReason) -> None:
        assert reason is PluginStopReason.RUNTIME_STOPPED

    async def close(self) -> None:
        return None


class _PublishingFactory:
    def __init__(self) -> None:
        self._descriptor = PluginFactoryDescriptor("plugin://test/publisher", "1.0.0")
        self.instance: _PublishingPlugin | None = None

    @property
    def descriptor(self) -> PluginFactoryDescriptor:
        return self._descriptor

    def create(self, binding: PluginBinding) -> _PublishingPlugin:
        assert binding.instance == "publisher"
        plugin = _PublishingPlugin()
        self.instance = plugin
        return plugin


class _PublishingRegistry:
    def __init__(self, factory: _PublishingFactory) -> None:
        self._factory = factory

    def load_selected(self, plan: ExecutionPlan) -> None:
        assert tuple(plan.plugins) == ("publisher",)

    def resolve(self, binding: PluginBinding):
        assert binding.instance == "publisher"
        return SimpleNamespace(
            factory=self._factory,
            provenance=PluginFactoryProvenance(
                distribution="fastsim-test-publisher",
                distribution_version="1.0.0",
                entry_point="fastsim.test-publisher",
                entry_point_value="fastsim_test_publisher.plugin:create_factory",
                api_version=PLUGIN_API_VERSION,
            ),
        )


class _Bundle:
    def __init__(self, plan: ExecutionPlan, run_id: str) -> None:
        self._kernel = RuntimeKernel(
            plan,
            _SteppingBackend(),
            run_id=run_id,
            options=RuntimeOptions(step_pacing_seconds=0.001),
        )
        self.runtime = RuntimeService(self._kernel)
        self.control = ControlService(cast(Any, _Executor(run_id=run_id)))
        self.simulation = object()

    @property
    def planning_raw(self) -> None:
        return None

    @property
    def diagnostics(self):
        return MappingProxyType({"kind": "plugin-event-test"})

    def close(self, timeout: float | None = None) -> None:
        self.runtime.close(timeout)
        self.control.close(timeout)


class _ThreadRecordingBroker(ServiceBroker):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.event_read_thread_ids: list[int] = []

    @property
    def events(self) -> tuple[PublishedPluginEvent, ...]:
        self.event_read_thread_ids.append(threading.get_ident())
        return super().events


def _plan() -> ExecutionPlan:
    provisional = broker_plan(
        {
            "publisher": _plugin(
                "plugin://test/publisher",
                services=["event.publish"],
            )
        }
    )
    return replace(
        provisional,
        digest=content_digest(provisional.to_dict(include_digest=False, portable=True)),
    )


def _application() -> tuple[FastSimApplication, _PublishingFactory, list[_ThreadRecordingBroker]]:
    plan = _plan()
    factory = _PublishingFactory()
    registry = _PublishingRegistry(factory)
    brokers: list[_ThreadRecordingBroker] = []

    def bundle_factory(
        compiled: ExecutionPlan,
        *,
        run_id: str,
        application_planning_reads: bool,
    ) -> _Bundle:
        assert compiled is plan
        assert application_planning_reads is False
        return _Bundle(compiled, run_id)

    def broker_factory(
        compiled,
        runtime,
        control,
        *,
        planning_reads,
        application_enabled,
        application_planning_reads,
    ):
        broker = _ThreadRecordingBroker(
            compiled,
            runtime,
            control,
            planning_reads=planning_reads,
            application_enabled=application_enabled,
            application_planning_reads=application_planning_reads,
        )
        brokers.append(broker)
        return broker

    app = _application_plan(
        plan,
        runtime_bundle_factory=bundle_factory,
        registry_factory=lambda: registry,
        broker_factory=broker_factory,
    )
    return app, factory, brokers


def test_plugin_events_auto_opens_with_empty_snapshot_then_exposes_ordered_plugin_publications() -> None:
    async def scenario() -> None:
        caller_thread_id = threading.get_ident()
        app, factory, brokers = _application()

        try:
            assert await app.plugin_events() == ()
            opened = await app.snapshot()
            assert opened.state is ApplicationState.NEW
            assert opened.application_thread_id != caller_thread_id
            assert brokers == []

            await app.start()
            events = await app.plugin_events()
            assert type(events) is tuple
            assert len(events) == 2
            assert [event.sequence for event in events] == [1, 2]
            assert [event.topic for event in events] == ["lifecycle.prepared", "lifecycle.started"]
            assert all(event.run_id == app.run_id for event in events)
            assert all(event.plan_digest == app.plan_digest for event in events)
            assert all(event.instance == "publisher" for event in events)
            assert dict(events[0].payload) == {
                "phase": "prepare",
                "steps": (1, MappingProxyType({"state": "published"})),
            }
            assert dict(events[1].payload) == {"phase": "start", "ready": True}
            with pytest.raises(TypeError):
                events[0].payload["phase"] = "changed"  # type: ignore[index]

            assert len(brokers) == 1
            assert brokers[0].event_read_thread_ids == [opened.application_thread_id]
            assert factory.instance is not None
            assert factory.instance.hook_thread_ids == [
                opened.application_thread_id,
                opened.application_thread_id,
            ]
        finally:
            await app.close()

    asyncio.run(scenario())


def test_plugin_event_journal_is_retained_across_reset_and_closed_queries_match_existing_behavior() -> None:
    async def scenario() -> None:
        app, _, _ = _application()
        await app.start()
        before_reset = await app.plugin_events()

        reset = await app.reset()
        assert reset.runtime.generation == 2
        assert await app.plugin_events() == before_reset

        await app.close()
        for query in (app.plugin_events, app.plugin_status):
            with pytest.raises(RuntimeError, match="FastSimApplication is closed"):
                await query()

    asyncio.run(scenario())
