from __future__ import annotations

import asyncio
import time
from dataclasses import FrozenInstanceError, dataclass

import pytest

from fastsim.plan import FrozenDict
from fastsim.plugins import (
    PLUGIN_API_VERSION,
    PluginBinding,
    PluginFactoryDescriptor,
    PluginFactoryProvenance,
    PluginHostState,
    PluginLifecycleError,
    PluginRuntimeContext,
    PluginServices,
    PluginStopReason,
)
from fastsim.plugins.host import PluginHost, PluginHostRegistration


@dataclass(frozen=True)
class _Service:
    service_id: str


class _InjectedFailure(RuntimeError):
    pass


class _TracePlugin:
    def __init__(
        self,
        instance: str,
        trace: list[str],
        *,
        fail_phase: str | None = None,
        expected_service: _Service | None = None,
    ) -> None:
        self.instance = instance
        self.trace = trace
        self.fail_phase = fail_phase
        self.expected_service = expected_service
        self.context: PluginRuntimeContext | None = None

    def _record(self, phase: str) -> None:
        self.trace.append(f"{phase}:{self.instance}")
        if self.fail_phase == phase:
            raise _InjectedFailure(f"injected {phase} failure for {self.instance}")

    async def prepare(self, context: PluginRuntimeContext) -> None:
        self.context = context
        if self.expected_service is not None:
            assert context.services.require("run.info") is self.expected_service
        self._record("prepare")

    async def start(self) -> None:
        self._record("start")

    async def stop(self, reason: PluginStopReason) -> None:
        assert reason in {PluginStopReason.FAILED, PluginStopReason.RUNTIME_STOPPED}
        self._record("stop")
        await asyncio.sleep(0)

    async def close(self) -> None:
        self._record("close")


class _TraceFactory:
    def __init__(
        self,
        plugin_id: str,
        trace: list[str],
        *,
        fail_instance: str | None = None,
        fail_phase: str | None = None,
        services: dict[str, _Service] | None = None,
    ) -> None:
        self._descriptor = PluginFactoryDescriptor(plugin_id, "1.0.0")
        self.trace = trace
        self.fail_instance = fail_instance
        self.fail_phase = fail_phase
        self.services = {} if services is None else services
        self.created: list[_TracePlugin] = []

    @property
    def descriptor(self) -> PluginFactoryDescriptor:
        return self._descriptor

    def create(self, binding: PluginBinding) -> _TracePlugin:
        self.trace.append(f"create:{binding.instance}")
        if self.fail_instance == binding.instance and self.fail_phase == "create":
            raise _InjectedFailure(f"injected create failure for {binding.instance}")
        plugin = _TracePlugin(
            binding.instance,
            self.trace,
            fail_phase=self.fail_phase if self.fail_instance == binding.instance else None,
            expected_service=self.services.get(binding.instance),
        )
        self.created.append(plugin)
        return plugin


def _binding(instance: str, role: str, *, plugin_id: str | None = None) -> PluginBinding:
    identity = plugin_id or f"plugin://example/{instance.lower()}"
    return PluginBinding(
        instance=instance,
        component=FrozenDict(
            {
                "identity": identity,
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
        config=FrozenDict({"private": f"private-{instance}"}),
    )


def _provenance(instance: str) -> PluginFactoryProvenance:
    return PluginFactoryProvenance(
        distribution=f"fastsim-plugin-{instance.lower()}",
        distribution_version="1.0.0",
        entry_point=f"fastsim_{instance.lower()}",
        entry_point_value=f"fastsim_{instance.lower()}.plugin:create_factory",
        api_version=PLUGIN_API_VERSION,
    )


def _registration(
    instance: str,
    role: str,
    trace: list[str],
    *,
    fail_instance: str | None = None,
    fail_phase: str | None = None,
    factory: _TraceFactory | None = None,
    service: _Service | None = None,
) -> PluginHostRegistration:
    binding = _binding(instance, role, plugin_id=None if factory is None else factory.descriptor.plugin_id)
    selected = factory or _TraceFactory(
        binding.plugin_id,
        trace,
        fail_instance=fail_instance,
        fail_phase=fail_phase,
    )
    services = PluginServices() if service is None else PluginServices({"run.info": service})
    return PluginHostRegistration(binding, services, selected, _provenance(instance))


def _host(
    registrations: list[PluginHostRegistration],
    **kwargs,
) -> PluginHost:
    return PluginHost(registrations, run_id="plugin-host-test", plan_digest="d" * 64, **kwargs)


def test_happy_lifecycle_uses_role_then_ascii_order_and_exact_reverse_cleanup() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        registrations = [
            _registration("zProducer", "control_producer", trace),
            _registration("betaData", "data_consumer", trace),
            _registration("middleExtension", "extension", trace),
            _registration("web", "interface", trace),
            _registration("AlphaData", "data_consumer", trace),
        ]
        host = _host(registrations)
        order = ["AlphaData", "betaData", "web", "middleExtension", "zProducer"]

        assert [item.instance for item in host.snapshot.instances] == order
        assert host.snapshot.state is PluginHostState.NEW
        await host.create()
        await host.prepare()
        await host.start()
        assert host.snapshot.state is PluginHostState.STARTED
        await host.stop()
        assert host.snapshot.state is PluginHostState.STOPPED
        await host.close()

        assert trace == [
            *(f"create:{name}" for name in order),
            *(f"prepare:{name}" for name in order),
            *(f"start:{name}" for name in order),
            *(f"stop:{name}" for name in reversed(order)),
            *(f"close:{name}" for name in reversed(order)),
        ]
        assert host.snapshot.state is PluginHostState.CLOSED
        assert host.snapshot.active_task_count == 0
        assert [event.sequence for event in host.events] == list(range(1, len(host.events) + 1))
        assert {event.application_thread_id for event in host.events} == {host._application_thread_id}
        with pytest.raises(FrozenInstanceError):
            host.snapshot.state = PluginHostState.FAILED  # type: ignore[misc]

    asyncio.run(scenario())


def test_same_factory_creates_isolated_instances_with_root_provided_services() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plugin_id = "plugin://example/shared"
        one_service = _Service("fastsim.run-info/one")
        two_service = _Service("fastsim.run-info/two")
        factory = _TraceFactory(
            plugin_id,
            trace,
            services={"one": one_service, "two": two_service},
        )
        registrations = [
            _registration("two", "extension", trace, factory=factory, service=two_service),
            _registration("one", "extension", trace, factory=factory, service=one_service),
        ]
        host = _host(registrations)
        await host.create()
        await host.prepare()
        assert len(factory.created) == 2
        assert factory.created[0] is not factory.created[1]
        contexts = {plugin.instance: plugin.context for plugin in factory.created}
        assert contexts["one"].binding.instance == "one"  # type: ignore[union-attr]
        assert contexts["two"].binding.instance == "two"  # type: ignore[union-attr]
        assert contexts["one"].services is registrations[1].services  # type: ignore[union-attr]
        assert contexts["two"].services is registrations[0].services  # type: ignore[union-attr]
        await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_phase", ("create", "prepare", "start"))
def test_startup_partial_failure_cleans_every_owned_instance_in_reverse(failure_phase: str) -> None:
    async def scenario() -> None:
        trace: list[str] = []
        registrations = [
            _registration(
                instance,
                "extension",
                trace,
                fail_instance="beta",
                fail_phase=failure_phase,
            )
            for instance in ("gamma", "alpha", "beta")
        ]
        host = _host(registrations)
        with pytest.raises(PluginLifecycleError) as caught:
            await host.create()
            if failure_phase != "create":
                await host.prepare()
            if failure_phase == "start":
                await host.start()

        assert caught.value.failures[0].instance == "beta"
        assert caught.value.__cause__ is caught.value.__context__ is None
        assert host.snapshot.state is PluginHostState.CLOSED
        assert host.snapshot.active_task_count == 0
        if failure_phase == "create":
            assert trace == ["create:alpha", "create:beta", "close:alpha"]
        elif failure_phase == "prepare":
            assert trace == [
                "create:alpha",
                "create:beta",
                "create:gamma",
                "prepare:alpha",
                "prepare:beta",
                "close:gamma",
                "close:beta",
                "close:alpha",
            ]
        else:
            assert trace == [
                "create:alpha",
                "create:beta",
                "create:gamma",
                "prepare:alpha",
                "prepare:beta",
                "prepare:gamma",
                "start:alpha",
                "start:beta",
                "stop:beta",
                "stop:alpha",
                "close:gamma",
                "close:beta",
                "close:alpha",
            ]
        await host.close()
        for phase in ("stop", "close"):
            for instance in ("alpha", "beta", "gamma"):
                assert trace.count(f"{phase}:{instance}") <= 1

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_phase", ("stop", "close"))
def test_terminal_hook_failure_attempts_every_reverse_cleanup_and_never_repeats_hook(failure_phase: str) -> None:
    async def scenario() -> None:
        trace: list[str] = []
        registrations = [
            _registration(
                instance,
                "extension",
                trace,
                fail_instance="beta",
                fail_phase=failure_phase,
            )
            for instance in ("gamma", "alpha", "beta")
        ]
        host = _host(registrations)
        await host.create()
        await host.prepare()
        await host.start()
        failure_start = len(trace)

        if failure_phase == "stop":
            with pytest.raises(PluginLifecycleError):
                await host.stop()
            await host.close()
        else:
            with pytest.raises(PluginLifecycleError):
                await host.close()
            assert host.snapshot.state is PluginHostState.FAILED
            await host.close()

        terminal_trace = trace[failure_start:]
        assert [item for item in terminal_trace if item.startswith("stop:")] == [
            "stop:gamma",
            "stop:beta",
            "stop:alpha",
        ]
        assert [item for item in terminal_trace if item.startswith("close:")] == [
            "close:gamma",
            "close:beta",
            "close:alpha",
        ]
        for phase in ("stop", "close"):
            for instance in ("alpha", "beta", "gamma"):
                assert terminal_trace.count(f"{phase}:{instance}") == 1

    asyncio.run(scenario())


def test_concurrent_and_repeated_stop_close_have_one_terminal_hook_owner() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        registrations = [_registration(name, "extension", trace) for name in ("alpha", "beta")]
        host = _host(registrations)
        await host.create()
        await host.prepare()
        await host.start()

        await asyncio.gather(host.stop(), host.close(), host.stop(), host.close())
        await host.close()
        assert host.snapshot.state is PluginHostState.CLOSED
        for phase in ("stop", "close"):
            for instance in ("alpha", "beta"):
                assert trace.count(f"{phase}:{instance}") == 1

    asyncio.run(scenario())


def test_role_segmented_stop_preserves_other_roles_and_uses_reverse_startup_order() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        host = _host(
            [
                _registration("producer", "control_producer", trace),
                _registration("extension_b", "extension", trace),
                _registration("consumer", "data_consumer", trace),
                _registration("extension_a", "extension", trace),
                _registration("interface", "interface", trace),
            ]
        )
        await host.create()
        await host.prepare()
        await host.start()
        before = len(trace)

        report = await host.stop_role("extension", PluginStopReason.RUNTIME_STOPPED)
        assert report.role == "extension"
        assert [item.instance for item in report.outcomes] == ["extension_b", "extension_a"]
        assert trace[before:] == ["stop:extension_b", "stop:extension_a"]
        assert all(item.failure is None for item in report.outcomes)
        assert all(trace.count(f"stop:{instance}") == 0 for instance in ("producer", "consumer", "interface"))

        await host.stop_role("control_producer", PluginStopReason.RUNTIME_STOPPED)
        await host.stop_role("data_consumer", PluginStopReason.RUNTIME_STOPPED)
        await host.stop_role("interface", PluginStopReason.RUNTIME_STOPPED)
        await host.close()
        for instance in ("producer", "extension_b", "consumer", "extension_a", "interface"):
            assert trace.count(f"stop:{instance}") == 1
            assert trace.count(f"close:{instance}") == 1

    asyncio.run(scenario())


def test_role_stop_uses_live_global_deadline_and_never_lends_cleanup_reserve() -> None:
    class SlowPlugin(_TracePlugin):
        async def stop(self, reason: PluginStopReason) -> None:
            assert reason is PluginStopReason.RUNTIME_STOPPED
            self.trace.append(f"stop-enter:{self.instance}")
            await asyncio.sleep(10.0)

    class SlowFactory(_TraceFactory):
        def create(self, binding: PluginBinding) -> SlowPlugin:
            plugin = SlowPlugin(binding.instance, self.trace)
            self.created.append(plugin)
            return plugin

    async def scenario() -> None:
        trace: list[str] = []
        factory = SlowFactory("plugin://example/slow", trace)
        host = _host(
            [
                _registration("first", "data_consumer", trace, factory=factory),
                _registration("second", "data_consumer", trace, factory=factory),
            ]
        )
        await host.create()
        await host.prepare()
        await host.start()

        started = time.monotonic()
        report = await host.stop_role(
            "data_consumer",
            PluginStopReason.RUNTIME_STOPPED,
            deadline=started + 0.04,
            cleanup_reserve_seconds=0.02,
        )
        elapsed = time.monotonic() - started
        assert elapsed < 0.15
        assert [item.instance for item in report.outcomes] == ["second", "first"]
        assert all(item.failure is not None for item in report.outcomes)
        assert report.outcomes[0].failure.error_type == "PluginHookTimeoutError"
        assert report.outcomes[1].failure.error_type == "PluginHookTimeoutError"
        # The first reverse-order hook consumed the semantic budget.  Core did
        # not invoke the next hook inside the reserved cleanup slice.
        assert trace.count("stop-enter:second") == 1
        assert trace.count("stop-enter:first") == 0
        await host.close()

    asyncio.run(scenario())


def test_factory_provenance_rejects_unicode_whitespace_and_unbounded_versions() -> None:
    for invalid in (" 1.0 ", f"{chr(0xFF11)}.0", "v" * 257):
        with pytest.raises(Exception, match="distribution version"):
            PluginFactoryProvenance(
                distribution="fastsim-plugin-test",
                distribution_version=invalid,
                entry_point="fastsim_test",
                entry_point_value="fastsim_test.plugin:create_factory",
            )
