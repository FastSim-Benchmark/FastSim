from __future__ import annotations

import asyncio
import dataclasses
import json
import time
from dataclasses import FrozenInstanceError, dataclass

import pytest

from fastsim.plan import FrozenDict
from fastsim.plugins import (
    PLUGIN_CONFORMANCE_REPORT_VERSION,
    PluginConformanceCheck,
    PluginConformanceError,
    PluginConformanceOptions,
    PluginConformanceReport,
    PluginConformanceResult,
    PluginConformanceSource,
    PluginConformanceStatus,
    run_plugin_conformance,
)
from fastsim.plugins.errors import PluginServiceRevokedError
from fastsim.plugins.events import PluginFactoryProvenance
from fastsim.plugins.spi import (
    PLUGIN_API_VERSION,
    PluginBinding,
    PluginFactoryDescriptor,
    PluginRuntimeContext,
    PluginStopReason,
)


def _binding(*, config: FrozenDict | None = None) -> PluginBinding:
    return PluginBinding(
        instance="fixture",
        component=FrozenDict(
            {
                "identity": "plugin://example/conformance-fixture",
                "manifest_sha256": "a" * 64,
                "variant": "default",
                "version": "1.2.3",
            }
        ),
        role="extension",
        requirements=FrozenDict(),
        bindings=FrozenDict(),
        access=FrozenDict(),
        session=FrozenDict(),
        config=FrozenDict() if config is None else config,
    )


@dataclass(frozen=True)
class _ProbeService:
    service_id: str = "example.probe@1"

    def ping(self) -> str:
        return "pong"


class _LifecyclePlugin:
    def __init__(self) -> None:
        self.trace: list[str] = []
        self.service = None
        self.background_cancelled = False
        self.close_saw_revocation = False

    async def prepare(self, context: PluginRuntimeContext) -> None:
        self.trace.append("prepare")
        self.service = context.services.require("probe")
        assert self.service.ping() == "pong"

    async def start(self) -> None:
        self.trace.append("start")

        async def background() -> None:
            try:
                await asyncio.Event().wait()
            finally:
                self.background_cancelled = True

        self.background_task = asyncio.create_task(background(), name="fixture-background")

    async def stop(self, reason: PluginStopReason) -> None:
        self.trace.append(f"stop:{reason.value}")
        assert self.service.ping() == "pong"

    async def close(self) -> None:
        self.trace.append("close")
        try:
            self.service.ping()
        except PluginServiceRevokedError:
            self.close_saw_revocation = True


class _Factory:
    def __init__(self, plugin=None, *, descriptor: PluginFactoryDescriptor | None = None) -> None:
        self._descriptor = descriptor or PluginFactoryDescriptor(
            "plugin://example/conformance-fixture",
            "1.2.3",
        )
        self.plugin = _LifecyclePlugin() if plugin is None else plugin
        self.create_count = 0

    @property
    def descriptor(self) -> PluginFactoryDescriptor:
        return self._descriptor

    def create(self, binding: PluginBinding):
        assert binding.instance == "fixture"
        self.create_count += 1
        return self.plugin


def _result(report, check: PluginConformanceCheck):
    return next(result for result in report.results if result.check is check)


def _walk(value: object, seen: set[int] | None = None):
    if seen is None:
        seen = set()
    if id(value) in seen:
        return
    seen.add(id(value))
    yield value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        for field in dataclasses.fields(value):
            yield from _walk(getattr(value, field.name), seen)
    elif isinstance(value, tuple):
        for item in value:
            yield from _walk(item, seen)


def test_conformance_contract_is_available_from_the_public_plugin_sdk() -> None:
    assert PLUGIN_CONFORMANCE_REPORT_VERSION == "fastsim-plugin-conformance-report/1"
    assert PluginConformanceReport.__module__ == "fastsim.plugins.conformance"
    assert PluginConformanceResult.__module__ == "fastsim.plugins.conformance"
    assert callable(run_plugin_conformance)


def test_happy_factory_report_is_deterministic_immutable_portable_and_backend_free(monkeypatch) -> None:
    def unexpected_entry_points(**_kwargs):
        raise AssertionError("direct conformance must not enumerate installed distributions")

    monkeypatch.setattr("fastsim.plugins.conformance.metadata.entry_points", unexpected_entry_points)
    factory = _Factory()
    report = run_plugin_conformance(
        factory,
        binding=_binding(config=FrozenDict({"secret": "PRIVATE-CONFIG-MUST-NOT-LEAK"})),
        services={"probe": _ProbeService()},
    )

    assert report.passed
    assert factory.create_count == 1
    assert factory.plugin.trace == [
        "prepare",
        "start",
        f"stop:{PluginStopReason.RUNTIME_STOPPED.value}",
        "close",
    ]
    assert factory.plugin.background_cancelled
    assert factory.plugin.close_saw_revocation
    assert tuple(result.check for result in report.results) == tuple(PluginConformanceCheck)
    assert {result.status for result in report.results} == {PluginConformanceStatus.PASS}
    assert report.source is PluginConformanceSource.FACTORY
    assert report.execution_boundary == "trusted_in_process"
    assert report.provides_os_sandbox is False
    assert report.to_json() == report.to_json()
    assert json.loads(report.to_json()) == report.to_dict()
    assert "PRIVATE-CONFIG-MUST-NOT-LEAK" not in report.to_json()
    repeated = run_plugin_conformance(
        _Factory(),
        binding=_binding(config=FrozenDict({"secret": "PRIVATE-CONFIG-MUST-NOT-LEAK"})),
        services={"probe": _ProbeService()},
    )
    assert repeated.to_json() == report.to_json()
    report.raise_for_failure()
    with pytest.raises(FrozenInstanceError):
        report.plugin_id = "plugin://example/mutated"  # type: ignore[misc]


@dataclass(frozen=True)
class _Distribution:
    name: str
    version: str


class _EntryPoint:
    def __init__(
        self,
        *,
        name: str,
        value: str,
        distribution: _Distribution,
        loaded: object,
    ) -> None:
        self.name = name
        self.value = value
        self.dist = distribution
        self.loaded = loaded
        self.load_count = 0

    def load(self):
        self.load_count += 1
        if isinstance(self.loaded, BaseException):
            raise self.loaded
        return self.loaded


def test_distribution_mode_loads_only_the_exact_locked_entry_point(monkeypatch) -> None:
    factory = _Factory()
    provenance = PluginFactoryProvenance(
        distribution="FastSim_Plugin-Fixture",
        distribution_version="4.5.6",
        entry_point="fastsim_fixture",
        entry_point_value="fastsim_fixture.plugin:create_factory",
    )
    selected = _EntryPoint(
        name="fastsim_fixture",
        value="fastsim_fixture.plugin:create_factory",
        distribution=_Distribution("fastsim-plugin.fixture", "4.5.6"),
        loaded=lambda: factory,
    )
    unselected = _EntryPoint(
        name="unselected",
        value="broken.plugin:create_factory",
        distribution=_Distribution("broken-plugin", "9.9.9"),
        loaded=AssertionError("unselected code was loaded"),
    )

    def entry_points(*, group: str):
        assert group == "fastsim.plugins"
        return (unselected, selected)

    monkeypatch.setattr("fastsim.plugins.conformance.metadata.entry_points", entry_points)
    report = run_plugin_conformance(binding=_binding(), provenance=provenance, services={"probe": _ProbeService()})

    assert report.passed
    assert report.source is PluginConformanceSource.DISTRIBUTION
    assert report.provenance == provenance
    assert report.provenance is not provenance
    assert selected.load_count == 1
    assert unselected.load_count == 0
    assert _result(report, PluginConformanceCheck.DISTRIBUTION_SELECTION).code == "selected_only"


def test_identity_mismatch_returns_all_failures_or_raises_one_typed_aggregate() -> None:
    factory = _Factory(
        descriptor=PluginFactoryDescriptor(
            "plugin://example/wrong-fixture",
            "1.2.3",
        )
    )
    report = run_plugin_conformance(factory, binding=_binding())

    assert not report.passed
    assert _result(report, PluginConformanceCheck.DESCRIPTOR_IDENTITY).code == "identity_mismatch"
    assert _result(report, PluginConformanceCheck.DESCRIPTOR_VERSION).passed
    assert _result(report, PluginConformanceCheck.DESCRIPTOR_API).passed
    assert all(
        result.status in {PluginConformanceStatus.PASS, PluginConformanceStatus.FAIL} for result in report.results
    )

    with pytest.raises(PluginConformanceError) as caught:
        run_plugin_conformance(factory, binding=_binding(), raise_on_failure=True)
    assert caught.value.report.failures == caught.value.failures
    assert {failure.check for failure in caught.value.failures} >= {
        PluginConformanceCheck.DESCRIPTOR_IDENTITY,
        PluginConformanceCheck.FACTORY_CREATE,
    }
    assert caught.value.__cause__ is caught.value.__context__ is None


class _NativeText(str):
    def __new__(cls, value: str, native: object):
        result = super().__new__(cls, value)
        result.native = native
        return result


class _HostileFailure(RuntimeError):
    def __init__(self, secret: str, native: object) -> None:
        super().__init__(secret)
        self.secret = secret
        self.native = native

    def __str__(self) -> str:
        return _NativeText(self.secret, self.native)


class _FailingPreparePlugin(_LifecyclePlugin):
    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self.error = error

    async def prepare(self, context: PluginRuntimeContext) -> None:
        raise self.error


def test_failure_report_never_retains_raw_exception_native_value_or_private_config() -> None:
    secret = "PRIVATE-CONFIG-MUST-NOT-LEAK"
    native = object()
    factory = _Factory(_FailingPreparePlugin(_HostileFailure(secret, native)))
    report = run_plugin_conformance(
        factory,
        binding=_binding(config=FrozenDict({"secret": secret})),
    )

    prepare = _result(report, PluginConformanceCheck.LIFECYCLE_PREPARE)
    assert not prepare.passed
    assert prepare.error_type == "_HostileFailure"
    assert _result(report, PluginConformanceCheck.FAILURE_SANITIZATION).passed
    public_values = tuple(_walk(report))
    assert native not in public_values
    assert not any(isinstance(value, BaseException) for value in public_values)
    assert secret not in report.to_json()


class _SyncPreparePlugin(_LifecyclePlugin):
    def prepare(self, context: PluginRuntimeContext):
        del context
        return None

    async def close(self) -> None:
        self.trace.append("close")


def test_every_hook_must_be_declared_as_a_native_coroutine_function() -> None:
    report = run_plugin_conformance(_Factory(_SyncPreparePlugin()), binding=_binding())

    hook = _result(report, PluginConformanceCheck.HOOK_PREPARE)
    assert hook.status is PluginConformanceStatus.FAIL
    assert hook.code == "not_native_coroutine"
    assert _result(report, PluginConformanceCheck.LIFECYCLE_PREPARE).code == "not_run"
    assert _result(report, PluginConformanceCheck.LIFECYCLE_CLOSE).passed


class _HungPreparePlugin(_LifecyclePlugin):
    async def prepare(self, context: PluginRuntimeContext) -> None:
        del context
        await asyncio.Event().wait()


def test_hung_native_hook_is_bounded_cancelled_and_reported_without_a_task_leak() -> None:
    started = time.monotonic()
    report = run_plugin_conformance(
        _Factory(_HungPreparePlugin()),
        binding=_binding(),
        options=PluginConformanceOptions(
            hook_timeout_seconds=0.01,
            task_cancel_timeout_seconds=0.01,
            service_revoke_timeout_seconds=0.01,
        ),
    )

    assert time.monotonic() - started < 0.5
    prepare = _result(report, PluginConformanceCheck.LIFECYCLE_PREPARE)
    assert prepare.code == "timeout"
    assert prepare.error_type == "PluginHookTimeoutError"
    assert _result(report, PluginConformanceCheck.TASK_CLEANUP).passed


class _CancellationResistantTaskPlugin(_LifecyclePlugin):
    async def start(self) -> None:
        async def resist_cancellation() -> None:
            while True:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    continue

        self.background_task = asyncio.create_task(
            resist_cancellation(),
            name="fixture-cancellation-resistant",
        )
        await asyncio.sleep(0)


def test_cancellation_resistant_task_fails_without_making_the_runner_unbounded() -> None:
    started = time.monotonic()
    report = run_plugin_conformance(
        _Factory(_CancellationResistantTaskPlugin()),
        binding=_binding(),
        services={"probe": _ProbeService()},
        options=PluginConformanceOptions(
            hook_timeout_seconds=0.01,
            task_cancel_timeout_seconds=0.01,
            service_revoke_timeout_seconds=0.01,
        ),
    )

    assert time.monotonic() - started < 0.5
    task_cleanup = _result(report, PluginConformanceCheck.TASK_CLEANUP)
    assert task_cleanup.status is PluginConformanceStatus.FAIL
    assert task_cleanup.code == "task_leak"


class _UsesRevokedServiceDuringClose(_LifecyclePlugin):
    async def close(self) -> None:
        self.service.ping()


def test_stop_has_live_services_but_close_is_after_revocation() -> None:
    report = run_plugin_conformance(
        _Factory(_UsesRevokedServiceDuringClose()),
        binding=_binding(),
        services={"probe": _ProbeService()},
    )

    assert _result(report, PluginConformanceCheck.LIFECYCLE_STOP).passed
    assert _result(report, PluginConformanceCheck.SERVICES_REVOCATION).passed
    close = _result(report, PluginConformanceCheck.LIFECYCLE_CLOSE)
    assert close.status is PluginConformanceStatus.FAIL
    assert close.error_type == "PluginServiceRevokedError"


def test_native_revoke_callback_is_awaited_after_token_revocation_and_before_close() -> None:
    factory = _Factory()

    async def revoke() -> None:
        factory.plugin.trace.append("revoke")
        with pytest.raises(PluginServiceRevokedError):
            factory.plugin.service.ping()
        await asyncio.sleep(0)

    report = run_plugin_conformance(
        factory,
        binding=_binding(),
        services={"probe": _ProbeService()},
        revoke_services=revoke,
    )

    assert report.passed
    assert factory.plugin.trace == [
        "prepare",
        "start",
        f"stop:{PluginStopReason.RUNTIME_STOPPED.value}",
        "revoke",
        "close",
    ]


def test_synchronous_revoke_callback_is_rejected_without_being_called() -> None:
    called = False

    def revoke() -> None:
        nonlocal called
        called = True

    report = run_plugin_conformance(
        _Factory(),
        binding=_binding(),
        services={"probe": _ProbeService()},
        revoke_services=revoke,  # type: ignore[arg-type]
    )

    assert not called
    result = _result(report, PluginConformanceCheck.SERVICES_REVOCATION)
    assert result.status is PluginConformanceStatus.FAIL
    assert result.code == "revoke_not_native_coroutine"


def test_hung_revoke_callback_is_bounded_cancelled_and_reported() -> None:
    cancelled = False

    async def revoke() -> None:
        nonlocal cancelled
        try:
            await asyncio.Event().wait()
        finally:
            cancelled = True

    started = time.monotonic()
    report = run_plugin_conformance(
        _Factory(),
        binding=_binding(),
        services={"probe": _ProbeService()},
        revoke_services=revoke,
        options=PluginConformanceOptions(
            hook_timeout_seconds=0.01,
            task_cancel_timeout_seconds=0.01,
            service_revoke_timeout_seconds=0.01,
        ),
    )

    assert time.monotonic() - started < 0.5
    assert cancelled
    result = _result(report, PluginConformanceCheck.SERVICES_REVOCATION)
    assert result.status is PluginConformanceStatus.FAIL
    assert result.code == "revoke_timeout"
    assert result.error_type == "PluginHookTimeoutError"
    assert _result(report, PluginConformanceCheck.TASK_CLEANUP).passed


class _BackgroundFailurePlugin(_LifecyclePlugin):
    async def start(self) -> None:
        async def fail() -> None:
            raise RuntimeError("background task failed")

        self.background_task = asyncio.create_task(fail(), name="fixture-background-failure")


def test_background_task_failure_is_consumed_and_fails_the_task_gate() -> None:
    report = run_plugin_conformance(
        _Factory(_BackgroundFailurePlugin()),
        binding=_binding(),
        services={"probe": _ProbeService()},
    )

    task_cleanup = _result(report, PluginConformanceCheck.TASK_CLEANUP)
    assert task_cleanup.status is PluginConformanceStatus.FAIL
    assert task_cleanup.code == "managed_task_failed"
    assert task_cleanup.error_type == "RuntimeError"
    assert _result(report, PluginConformanceCheck.FAILURE_SANITIZATION).passed


def test_api_version_is_checked_independently_from_identity_and_version() -> None:
    descriptor = PluginFactoryDescriptor(
        "plugin://example/conformance-fixture",
        "1.2.3",
    )
    object.__setattr__(descriptor, "api_version", "fastsim-plugin-runtime/999")
    report = run_plugin_conformance(_Factory(descriptor=descriptor), binding=_binding())

    assert _result(report, PluginConformanceCheck.DESCRIPTOR_IDENTITY).passed
    assert _result(report, PluginConformanceCheck.DESCRIPTOR_VERSION).passed
    api = _result(report, PluginConformanceCheck.DESCRIPTOR_API)
    assert api.status is PluginConformanceStatus.FAIL
    assert api.code == "api_mismatch"
    assert report.api_version == PLUGIN_API_VERSION
