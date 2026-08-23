"""Deterministic, backend-free conformance checks for trusted runtime plugins.

The runner executes plugin code in-process on a private asyncio loop.  It is a
capability, lifecycle, and error-containment check, not an operating-system
sandbox.  Synchronous import/factory code and code that monopolizes the GIL
cannot be pre-empted; callers must only test trusted distributions.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import math
import re
import threading
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from importlib import metadata
from typing import Any

from .errors import PluginLifecycleError, PluginServiceRevokedError
from .events import (
    PluginEventKind,
    PluginFactoryProvenance,
    PluginLifecyclePhase,
)
from .host import PluginHost, PluginHostOptions, PluginHostRegistration
from .spi import (
    PLUGIN_API_VERSION,
    PluginBinding,
    PluginFactory,
    PluginFactoryDescriptor,
    PluginService,
    PluginServices,
)

PLUGIN_CONFORMANCE_REPORT_VERSION = "fastsim-plugin-conformance-report/1"
_ENTRY_POINT_GROUP = "fastsim.plugins"
_DIRECT_PROVENANCE = PluginFactoryProvenance(
    distribution="fastsim-conformance-direct",
    distribution_version="0",
    entry_point="direct_factory",
    entry_point_value="fastsim.plugins.conformance:_direct_factory",
)
_RESULT_CODE = re.compile(r"^[a-z][a-z0-9_.-]*$")
_ERROR_TYPE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,127}$")
_MESSAGE_LIMIT = 512


class PluginConformanceStatus(StrEnum):
    """Portable result status for one conformance check."""

    PASS = "PASS"
    FAIL = "FAIL"


class PluginConformanceSource(StrEnum):
    """How the runner obtained the factory under test."""

    FACTORY = "factory"
    DISTRIBUTION = "distribution"


class PluginConformanceCheck(StrEnum):
    """Stable, ordered checks emitted by every report."""

    DISTRIBUTION_SELECTION = "distribution.selection"
    DESCRIPTOR_SHAPE = "descriptor.shape"
    DESCRIPTOR_IDENTITY = "descriptor.identity"
    DESCRIPTOR_VERSION = "descriptor.version"
    DESCRIPTOR_API = "descriptor.api"
    FACTORY_CREATE = "factory.create"
    HOOK_PREPARE = "hook.prepare.native_coroutine"
    HOOK_START = "hook.start.native_coroutine"
    HOOK_STOP = "hook.stop.native_coroutine"
    HOOK_CLOSE = "hook.close.native_coroutine"
    LIFECYCLE_PREPARE = "lifecycle.prepare"
    LIFECYCLE_START = "lifecycle.start"
    LIFECYCLE_STOP = "lifecycle.stop"
    SERVICES_REVOCATION = "services.revocation"
    LIFECYCLE_CLOSE = "lifecycle.close"
    TASK_CLEANUP = "tasks.cleanup"
    FAILURE_SANITIZATION = "failures.sanitized"


_CHECK_ORDER = tuple(PluginConformanceCheck)
_HOOK_CHECKS = {
    "prepare": PluginConformanceCheck.HOOK_PREPARE,
    "start": PluginConformanceCheck.HOOK_START,
    "stop": PluginConformanceCheck.HOOK_STOP,
    "close": PluginConformanceCheck.HOOK_CLOSE,
}


@dataclass(frozen=True, slots=True)
class PluginConformanceOptions:
    """Wall-time budgets enforced for cooperative asynchronous plugin work."""

    hook_timeout_seconds: float = 1.0
    task_cancel_timeout_seconds: float = 1.0
    service_revoke_timeout_seconds: float = 1.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "hook_timeout_seconds",
            _positive_seconds(self.hook_timeout_seconds, "hook_timeout_seconds"),
        )
        object.__setattr__(
            self,
            "task_cancel_timeout_seconds",
            _positive_seconds(self.task_cancel_timeout_seconds, "task_cancel_timeout_seconds"),
        )
        object.__setattr__(
            self,
            "service_revoke_timeout_seconds",
            _positive_seconds(self.service_revoke_timeout_seconds, "service_revoke_timeout_seconds"),
        )


@dataclass(frozen=True, slots=True)
class PluginConformanceResult:
    """One immutable PASS/FAIL result without a retained exception object."""

    check: PluginConformanceCheck
    status: PluginConformanceStatus
    code: str
    message: str
    error_type: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.check, PluginConformanceCheck):
            raise TypeError("plugin conformance check is invalid")
        if not isinstance(self.status, PluginConformanceStatus):
            raise TypeError("plugin conformance status is invalid")
        if type(self.code) is not str or _RESULT_CODE.fullmatch(self.code) is None:
            raise ValueError("plugin conformance result code must be stable lowercase ASCII")
        if type(self.message) is not str or not self.message or len(self.message) > _MESSAGE_LIMIT:
            raise ValueError("plugin conformance result message must be non-empty and bounded")
        if self.error_type is not None and (
            type(self.error_type) is not str or _ERROR_TYPE.fullmatch(self.error_type) is None
        ):
            raise ValueError("plugin conformance error type must be bounded portable ASCII or None")

    @property
    def passed(self) -> bool:
        return self.status is PluginConformanceStatus.PASS

    def to_dict(self) -> dict[str, object]:
        """Return a new JSON-compatible representation."""

        return {
            "check": self.check.value,
            "status": self.status.value,
            "code": self.code,
            "message": self.message,
            "error_type": self.error_type,
        }


@dataclass(frozen=True, slots=True)
class PluginConformanceReport:
    """Portable deterministic report for one binding and selected factory."""

    instance: str
    role: str
    plugin_id: str
    plugin_version: str
    api_version: str
    manifest_sha256: str
    variant: str
    source: PluginConformanceSource
    provenance: PluginFactoryProvenance | None
    results: tuple[PluginConformanceResult, ...]
    schema_version: str = PLUGIN_CONFORMANCE_REPORT_VERSION
    execution_boundary: str = "trusted_in_process"
    provides_os_sandbox: bool = False

    def __post_init__(self) -> None:
        for name in ("instance", "role", "plugin_id", "plugin_version", "manifest_sha256", "variant"):
            value = getattr(self, name)
            if type(value) is not str or not value:
                raise TypeError(f"plugin conformance report {name} must be an exact non-empty string")
        if type(self.api_version) is not str or self.api_version != PLUGIN_API_VERSION:
            raise ValueError("plugin conformance report API version is invalid")
        if not isinstance(self.source, PluginConformanceSource):
            raise TypeError("plugin conformance report source is invalid")
        if self.provenance is not None and type(self.provenance) is not PluginFactoryProvenance:
            raise TypeError("plugin conformance report provenance is invalid")
        if type(self.results) is not tuple or any(
            type(result) is not PluginConformanceResult for result in self.results
        ):
            raise TypeError("plugin conformance report results must be an immutable tuple")
        if tuple(result.check for result in self.results) != _CHECK_ORDER:
            raise ValueError("plugin conformance report must contain every check exactly once in canonical order")
        if type(self.schema_version) is not str or self.schema_version != PLUGIN_CONFORMANCE_REPORT_VERSION:
            raise ValueError("plugin conformance report schema version is invalid")
        if type(self.execution_boundary) is not str or self.execution_boundary != "trusted_in_process":
            raise ValueError("plugin conformance report execution boundary is invalid")
        if type(self.provides_os_sandbox) is not bool or self.provides_os_sandbox:
            raise ValueError("plugin conformance runner does not provide an OS sandbox")

    @property
    def passed(self) -> bool:
        return all(result.passed for result in self.results)

    @property
    def failures(self) -> tuple[PluginConformanceResult, ...]:
        return tuple(result for result in self.results if not result.passed)

    def to_dict(self) -> dict[str, object]:
        """Return a new JSON-compatible mapping without plugin config or runtime objects."""

        provenance = self.provenance
        portable_provenance: dict[str, object] | None = None
        if provenance is not None:
            portable_provenance = {
                "distribution": provenance.distribution,
                "distribution_version": provenance.distribution_version,
                "entry_point": provenance.entry_point,
                "entry_point_value": provenance.entry_point_value,
                "api_version": provenance.api_version,
            }
        return {
            "schema_version": self.schema_version,
            "execution_boundary": self.execution_boundary,
            "provides_os_sandbox": self.provides_os_sandbox,
            "passed": self.passed,
            "target": {
                "instance": self.instance,
                "role": self.role,
                "plugin_id": self.plugin_id,
                "plugin_version": self.plugin_version,
                "api_version": self.api_version,
                "manifest_sha256": self.manifest_sha256,
                "variant": self.variant,
            },
            "source": self.source.value,
            "provenance": portable_provenance,
            "results": [result.to_dict() for result in self.results],
        }

    def to_json(self) -> str:
        """Serialize with stable keys and separators for reproducible artifacts."""

        return json.dumps(self.to_dict(), ensure_ascii=True, separators=(",", ":"), sort_keys=True)

    def raise_for_failure(self) -> None:
        """Raise one typed aggregate when any check failed."""

        if not self.passed:
            raise PluginConformanceError(self) from None


class PluginConformanceError(RuntimeError):
    """Typed aggregate containing only the portable failed report."""

    def __init__(self, report: PluginConformanceReport) -> None:
        if type(report) is not PluginConformanceReport or report.passed:
            raise TypeError("PluginConformanceError requires a failed PluginConformanceReport")
        self.report = report
        self.failures = report.failures
        checks = ", ".join(result.check.value for result in self.failures)
        super().__init__(f"plugin conformance failed {len(self.failures)} check(s): {checks}")
        self.__cause__ = None
        self.__context__ = None


class _ResultBuilder:
    __slots__ = ("_redactions", "_values")

    def __init__(self, redactions: tuple[str, ...]) -> None:
        self._redactions = redactions
        self._values: dict[PluginConformanceCheck, PluginConformanceResult] = {}

    def passed(self, check: PluginConformanceCheck, code: str, message: str) -> None:
        self._set(check, PluginConformanceStatus.PASS, code, message, None)

    def failed(
        self,
        check: PluginConformanceCheck,
        code: str,
        message: str,
        error: BaseException | str | None = None,
    ) -> None:
        self._set(
            check,
            PluginConformanceStatus.FAIL,
            code,
            message,
            _portable_error_type(error, self._redactions),
        )

    def has(self, check: PluginConformanceCheck) -> bool:
        return check in self._values

    def result(self, check: PluginConformanceCheck) -> PluginConformanceResult | None:
        return self._values.get(check)

    def values(self) -> tuple[PluginConformanceResult, ...]:
        for check in _CHECK_ORDER:
            if check not in self._values:
                self.failed(
                    check,
                    "not_run",
                    "check was not run because an earlier required contract failed",
                )
        return tuple(self._values[check] for check in _CHECK_ORDER)

    def _set(
        self,
        check: PluginConformanceCheck,
        status: PluginConformanceStatus,
        code: str,
        message: str,
        error_type: str | None,
    ) -> None:
        if check in self._values:
            raise RuntimeError(f"plugin conformance check {check.value!r} was recorded twice")
        self._values[check] = PluginConformanceResult(
            check=check,
            status=status,
            code=code,
            message=message,
            error_type=error_type,
        )


class _CapturingFactory:
    __slots__ = ("factory", "plugin")

    def __init__(self, factory: object) -> None:
        self.factory = factory
        self.plugin: object | None = None

    @property
    def descriptor(self) -> object:
        return self.factory.descriptor

    def create(self, binding: PluginBinding) -> object:
        plugin = self.factory.create(binding)
        self.plugin = plugin
        return plugin


class _RevocationToken:
    __slots__ = ("_active", "_instance", "_lock")

    def __init__(self, instance: str) -> None:
        self._instance = instance
        self._active = True
        self._lock = threading.Lock()

    def revoke(self) -> None:
        with self._lock:
            self._active = False

    def require_active(self, service_id: str) -> None:
        with self._lock:
            active = self._active
        if not active:
            raise PluginServiceRevokedError(
                service_id=service_id,
                instance=self._instance,
                reason="conformance service grant revoked",
            ) from None


class _RevocableCall:
    __slots__ = ("_call", "_service_id", "_token")

    def __init__(self, call: Callable[..., object], token: _RevocationToken, service_id: str) -> None:
        self._call = call
        self._token = token
        self._service_id = service_id

    def __call__(self, *args: object, **kwargs: object) -> object:
        self._token.require_active(self._service_id)
        return self._call(*args, **kwargs)


class _RevocableService:
    __slots__ = ("_service_id", "_target", "_token")

    def __init__(self, target: object, token: _RevocationToken) -> None:
        service_id = target.service_id
        if not isinstance(service_id, str) or not service_id:
            raise TypeError("conformance services require a non-empty string service_id")
        self._service_id = str.__str__(service_id)
        self._target = target
        self._token = token

    @property
    def service_id(self) -> str:
        return self._service_id

    def __getattr__(self, name: str) -> object:
        self._token.require_active(self._service_id)
        value = getattr(self._target, name)
        if callable(value):
            return _RevocableCall(value, self._token, self._service_id)
        return value

    def _probe(self) -> None:
        self._token.require_active(self._service_id)


@dataclass(frozen=True, slots=True)
class _ProbeService:
    service_id: str = "fastsim.conformance.probe@1"


@dataclass(frozen=True, slots=True)
class _BoundedOutcome:
    code: str
    error_type: str | None = None
    task_pending: bool = False


def run_plugin_conformance(
    factory: PluginFactory | None = None,
    *,
    binding: PluginBinding,
    provenance: PluginFactoryProvenance | None = None,
    services: PluginServices | Mapping[str, PluginService] | None = None,
    revoke_services: Callable[[], Awaitable[None]] | None = None,
    options: PluginConformanceOptions | None = None,
    raise_on_failure: bool = False,
) -> PluginConformanceReport:
    """Run one complete conformance check on a private asyncio loop.

    Passing ``factory`` checks that object directly and never enumerates
    installed entry points.  Omitting it requires exact ``provenance`` and
    loads only the matching ``fastsim.plugins`` entry point.  ``services`` are
    wrapped in a runner-owned revocation token; an optional native-coroutine
    ``revoke_services`` callback may release caller-owned fake grants.

    The returned report is immutable and JSON-compatible through
    :meth:`PluginConformanceReport.to_dict`.  Set ``raise_on_failure`` or call
    :meth:`PluginConformanceReport.raise_for_failure` for a typed aggregate.
    """

    if not isinstance(binding, PluginBinding):
        raise TypeError("plugin conformance requires a canonical PluginBinding")
    if provenance is not None and not isinstance(provenance, PluginFactoryProvenance):
        raise TypeError("plugin conformance provenance must be PluginFactoryProvenance or None")
    if options is not None and not isinstance(options, PluginConformanceOptions):
        raise TypeError("plugin conformance options must be PluginConformanceOptions or None")
    if revoke_services is not None and not callable(revoke_services):
        raise TypeError("plugin conformance revoke_services must be callable or None")
    if type(raise_on_failure) is not bool:
        raise TypeError("plugin conformance raise_on_failure must be an exact boolean")
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError("run_plugin_conformance cannot run inside an active asyncio loop") from None

    canonical_options = PluginConformanceOptions() if options is None else options
    canonical_provenance = None if provenance is None else _canonical_provenance(provenance)
    loop = asyncio.new_event_loop()
    # This loop is private to one report.  Suppress the interpreter's raw
    # pending-task diagnostic when a deliberately hostile task resists bounded
    # cancellation: that failure is represented portably by TASK_CLEANUP.
    loop.set_exception_handler(lambda _loop, _context: None)
    try:
        report = loop.run_until_complete(
            _run_conformance(
                factory=factory,
                binding=binding,
                provenance=canonical_provenance,
                services=services,
                revoke_services=revoke_services,
                options=canonical_options,
            )
        )
        # A nonconforming plugin may replace loop hooks.  The report already
        # records Host ownership violations; reclaim this private loop before
        # bounded residual cleanup so hostile hooks cannot escape the runner.
        loop.set_task_factory(None)
        loop.set_exception_handler(lambda _loop, _context: None)
        _bounded_loop_cleanup(loop, canonical_options.task_cancel_timeout_seconds)
    finally:
        loop.set_task_factory(None)
        loop.close()

    if raise_on_failure:
        report.raise_for_failure()
    return report


async def _run_conformance(
    *,
    factory: PluginFactory | None,
    binding: PluginBinding,
    provenance: PluginFactoryProvenance | None,
    services: PluginServices | Mapping[str, PluginService] | None,
    revoke_services: Callable[[], Awaitable[None]] | None,
    options: PluginConformanceOptions,
) -> PluginConformanceReport:
    redactions = _private_text_values(binding.config)
    results = _ResultBuilder(redactions)
    source = PluginConformanceSource.FACTORY if factory is not None else PluginConformanceSource.DISTRIBUTION
    selected = _select_factory(factory, provenance, binding, results)
    descriptor = _check_descriptor(selected, provenance, binding, results)

    token = _RevocationToken(_exact_text(binding.instance))
    plugin_services, probe, service_setup_error = _wrapped_services(services, token)
    capturing: _CapturingFactory | None = None
    host: PluginHost | None = None
    plugin: object | None = None

    descriptor_checks = (
        PluginConformanceCheck.DESCRIPTOR_SHAPE,
        PluginConformanceCheck.DESCRIPTOR_IDENTITY,
        PluginConformanceCheck.DESCRIPTOR_VERSION,
        PluginConformanceCheck.DESCRIPTOR_API,
    )
    descriptor_ok = descriptor is not None and all(
        results.result(check) is not None and results.result(check).passed  # type: ignore[union-attr]
        for check in descriptor_checks
    )
    if selected is not None and descriptor_ok:
        capturing = _CapturingFactory(selected)
        try:
            host = PluginHost(
                (
                    PluginHostRegistration(
                        binding=binding,
                        services=plugin_services,
                        factory=capturing,
                        provenance=_DIRECT_PROVENANCE if provenance is None else provenance,
                    ),
                ),
                run_id="plugin-conformance",
                plan_digest=_conformance_digest(binding),
                options=PluginHostOptions(
                    prepare_hook_timeout_seconds=options.hook_timeout_seconds,
                    start_hook_timeout_seconds=options.hook_timeout_seconds,
                    cleanup_hook_timeout_seconds=options.hook_timeout_seconds,
                    task_cancel_timeout_seconds=options.task_cancel_timeout_seconds,
                    event_history_capacity=256,
                ),
            )
            await host.create()
        except BaseException as error:
            results.failed(
                PluginConformanceCheck.FACTORY_CREATE,
                _lifecycle_failure_code(error),
                "factory.create did not produce one Host-owned RuntimePlugin",
                _lifecycle_failure_type(error),
            )
        else:
            results.passed(
                PluginConformanceCheck.FACTORY_CREATE,
                "created",
                "factory.create produced one Host-owned RuntimePlugin",
            )
            plugin = capturing.plugin

    if plugin is not None and results.result(PluginConformanceCheck.FACTORY_CREATE).passed:  # type: ignore[union-attr]
        hooks_ok = _check_native_hooks(plugin, results)
        if hooks_ok and host is not None:
            await _exercise_lifecycle(host, results)
    else:
        hooks_ok = False

    if not hooks_ok:
        for check in (
            PluginConformanceCheck.LIFECYCLE_PREPARE,
            PluginConformanceCheck.LIFECYCLE_START,
            PluginConformanceCheck.LIFECYCLE_STOP,
        ):
            if not results.has(check):
                results.failed(check, "not_run", "lifecycle hook was not run because its contract failed")

    revoke_outcome = await _revoke(
        token=token,
        probe=probe,
        callback=revoke_services,
        timeout_seconds=options.service_revoke_timeout_seconds,
        cancel_timeout_seconds=options.task_cancel_timeout_seconds,
        setup_error=service_setup_error,
    )
    if revoke_outcome.code == "revoked":
        results.passed(
            PluginConformanceCheck.SERVICES_REVOCATION,
            "revoked",
            "service calls are denied with PluginServiceRevokedError after revocation",
        )
    else:
        results.failed(
            PluginConformanceCheck.SERVICES_REVOCATION,
            revoke_outcome.code,
            "service revocation did not complete within the conformance contract",
            revoke_outcome.error_type,
        )

    if host is not None:
        try:
            await host.close()
        except BaseException as error:
            if not results.has(PluginConformanceCheck.LIFECYCLE_CLOSE):
                results.failed(
                    PluginConformanceCheck.LIFECYCLE_CLOSE,
                    _lifecycle_failure_code(error),
                    "plugin close did not complete successfully within its wall-time budget",
                    _lifecycle_failure_type(error),
                )
        _record_terminal_checks(
            host,
            plugin is not None,
            revoke_outcome.task_pending,
            _has_other_pending_tasks(),
            results,
        )
    else:
        if not results.has(PluginConformanceCheck.LIFECYCLE_CLOSE):
            results.failed(
                PluginConformanceCheck.LIFECYCLE_CLOSE,
                "not_run",
                "plugin close was not run because factory creation did not succeed",
            )
        if _has_other_pending_tasks():
            results.failed(
                PluginConformanceCheck.TASK_CLEANUP,
                "unmanaged_task_leak",
                "plugin distribution or factory work left an unowned asyncio task active",
            )
        else:
            results.failed(
                PluginConformanceCheck.TASK_CLEANUP,
                "not_run",
                "managed-task cleanup was not run because no plugin instance was owned",
            )

    provisional = _make_report(binding, source, provenance, results, sanitization=False)
    if _portable_payload(provisional.to_dict()):
        results.passed(
            PluginConformanceCheck.FAILURE_SANITIZATION,
            "portable",
            "report contains only bounded portable values and retains no exception object",
        )
    else:
        results.failed(
            PluginConformanceCheck.FAILURE_SANITIZATION,
            "non_portable",
            "report portability validation failed",
        )
    return _make_report(binding, source, provenance, results, sanitization=True)


def _select_factory(
    factory: object | None,
    provenance: PluginFactoryProvenance | None,
    binding: PluginBinding,
    results: _ResultBuilder,
) -> object | None:
    if factory is not None:
        results.passed(
            PluginConformanceCheck.DISTRIBUTION_SELECTION,
            "direct_factory",
            "direct factory supplied; installed entry points were not enumerated or loaded",
        )
        return factory
    if provenance is None:
        results.failed(
            PluginConformanceCheck.DISTRIBUTION_SELECTION,
            "provenance_required",
            "distribution mode requires exact locked factory provenance",
        )
        return None
    try:
        installed = tuple(metadata.entry_points(group=_ENTRY_POINT_GROUP))
    except BaseException as error:
        results.failed(
            PluginConformanceCheck.DISTRIBUTION_SELECTION,
            "metadata_failed",
            "installed plugin entry-point metadata could not be enumerated",
            error,
        )
        return None
    candidates = tuple(entry_point for entry_point in installed if _entry_point_matches(entry_point, provenance))
    if not candidates:
        results.failed(
            PluginConformanceCheck.DISTRIBUTION_SELECTION,
            "selected_entry_point_missing",
            "no installed entry point exactly matched the locked distribution provenance",
        )
        return None
    if len(candidates) != 1:
        results.failed(
            PluginConformanceCheck.DISTRIBUTION_SELECTION,
            "selected_entry_point_ambiguous",
            "multiple installed entry points exactly matched the locked distribution provenance",
        )
        return None
    try:
        published = candidates[0].load()
        factories = _published_factories(published)
        selected = _matching_published_factory(factories, binding)
    except BaseException as error:
        results.failed(
            PluginConformanceCheck.DISTRIBUTION_SELECTION,
            "selected_entry_point_invalid",
            "the selected entry point did not publish one usable factory",
            error,
        )
        return None
    if selected is None:
        results.failed(
            PluginConformanceCheck.DISTRIBUTION_SELECTION,
            "selected_factory_ambiguous",
            "the selected entry point did not identify one factory for the requested plugin",
        )
        return None
    results.passed(
        PluginConformanceCheck.DISTRIBUTION_SELECTION,
        "selected_only",
        "exactly one locked entry point was loaded; unselected entry points were not loaded",
    )
    return selected


def _check_descriptor(
    factory: object | None,
    provenance: PluginFactoryProvenance | None,
    binding: PluginBinding,
    results: _ResultBuilder,
) -> PluginFactoryDescriptor | None:
    if factory is None:
        return None
    try:
        descriptor = factory.descriptor
    except BaseException as error:
        results.failed(
            PluginConformanceCheck.DESCRIPTOR_SHAPE,
            "descriptor_unreadable",
            "factory descriptor could not be read",
            error,
        )
        return None
    if type(descriptor) is not PluginFactoryDescriptor:
        results.failed(
            PluginConformanceCheck.DESCRIPTOR_SHAPE,
            "descriptor_type",
            "factory descriptor is not PluginFactoryDescriptor",
        )
        return None
    results.passed(
        PluginConformanceCheck.DESCRIPTOR_SHAPE,
        "descriptor_valid",
        "factory descriptor uses the canonical immutable descriptor type",
    )
    if type(descriptor.plugin_id) is str and descriptor.plugin_id == binding.plugin_id:
        results.passed(
            PluginConformanceCheck.DESCRIPTOR_IDENTITY,
            "identity_match",
            "factory identity exactly matches the requested PluginBinding",
        )
    else:
        results.failed(
            PluginConformanceCheck.DESCRIPTOR_IDENTITY,
            "identity_mismatch",
            "factory identity does not exactly match the requested PluginBinding",
        )
    if type(descriptor.plugin_version) is str and descriptor.plugin_version == binding.plugin_version:
        results.passed(
            PluginConformanceCheck.DESCRIPTOR_VERSION,
            "version_match",
            "factory version exactly matches the requested PluginBinding",
        )
    else:
        results.failed(
            PluginConformanceCheck.DESCRIPTOR_VERSION,
            "version_mismatch",
            "factory version does not exactly match the requested PluginBinding",
        )
    api_matches = type(descriptor.api_version) is str and descriptor.api_version == PLUGIN_API_VERSION
    if provenance is not None:
        api_matches = api_matches and descriptor.api_version == provenance.api_version
    if api_matches:
        results.passed(
            PluginConformanceCheck.DESCRIPTOR_API,
            "api_match",
            "factory API exactly matches the FastSim runtime and locked provenance",
        )
    else:
        results.failed(
            PluginConformanceCheck.DESCRIPTOR_API,
            "api_mismatch",
            "factory API does not exactly match the FastSim runtime and locked provenance",
        )
    return descriptor


def _check_native_hooks(plugin: object, results: _ResultBuilder) -> bool:
    valid = True
    for name, check in _HOOK_CHECKS.items():
        try:
            hook = getattr(plugin, name)
            native = inspect.iscoroutinefunction(hook)
        except BaseException as error:
            results.failed(
                check,
                "hook_unreadable",
                f"plugin {name} hook could not be read as a native coroutine function",
                error,
            )
            valid = False
            continue
        if native:
            results.passed(
                check,
                "native_coroutine",
                f"plugin {name} hook is a native coroutine function",
            )
        else:
            results.failed(
                check,
                "not_native_coroutine",
                f"plugin {name} hook is not a native coroutine function",
            )
            valid = False
    return valid


async def _exercise_lifecycle(host: PluginHost, results: _ResultBuilder) -> None:
    try:
        await host.prepare()
    except BaseException as error:
        results.failed(
            PluginConformanceCheck.LIFECYCLE_PREPARE,
            _lifecycle_failure_code(error),
            "plugin prepare did not complete successfully within its wall-time budget",
            _lifecycle_failure_type(error),
        )
        results.failed(
            PluginConformanceCheck.LIFECYCLE_START,
            "not_run",
            "plugin start was not run because prepare failed",
        )
        results.failed(
            PluginConformanceCheck.LIFECYCLE_STOP,
            "not_run",
            "plugin stop was not run because start was not entered",
        )
        return
    results.passed(
        PluginConformanceCheck.LIFECYCLE_PREPARE,
        "prepared",
        "plugin prepare completed within its wall-time budget",
    )

    try:
        await host.start()
    except BaseException as error:
        results.failed(
            PluginConformanceCheck.LIFECYCLE_START,
            _lifecycle_failure_code(error),
            "plugin start did not complete successfully within its wall-time budget",
            _lifecycle_failure_type(error),
        )
        _record_stop_after_start_failure(host, results)
        return
    results.passed(
        PluginConformanceCheck.LIFECYCLE_START,
        "started",
        "plugin start completed within its wall-time budget",
    )

    # Fixed loop turns let immediately scheduled child tasks publish completion
    # or failure without adding nondeterministic sleeps or durations to reports.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    try:
        await host.stop()
    except BaseException as error:
        results.failed(
            PluginConformanceCheck.LIFECYCLE_STOP,
            _lifecycle_failure_code(error),
            "plugin stop did not complete successfully within its wall-time budget",
            _lifecycle_failure_type(error),
        )
    else:
        results.passed(
            PluginConformanceCheck.LIFECYCLE_STOP,
            "stopped",
            "plugin stop completed within its wall-time budget",
        )


def _record_stop_after_start_failure(host: PluginHost, results: _ResultBuilder) -> None:
    stop_failure = next(
        (failure for failure in host.snapshot.failures if failure.phase is PluginLifecyclePhase.STOP),
        None,
    )
    stopped = any(event.kind is PluginEventKind.PLUGIN_STOPPED for event in host.events)
    if stop_failure is None and stopped:
        results.passed(
            PluginConformanceCheck.LIFECYCLE_STOP,
            "stopped_after_start_failure",
            "plugin stop completed during bounded startup-failure cleanup",
        )
    else:
        results.failed(
            PluginConformanceCheck.LIFECYCLE_STOP,
            "cleanup_failed",
            "plugin stop did not complete during startup-failure cleanup",
            None if stop_failure is None else stop_failure.error_type,
        )


async def _revoke(
    *,
    token: _RevocationToken,
    probe: _RevocableService,
    callback: Callable[[], Awaitable[None]] | None,
    timeout_seconds: float,
    cancel_timeout_seconds: float,
    setup_error: str | None,
) -> _BoundedOutcome:
    token.revoke()
    callback_outcome = _BoundedOutcome("completed")
    if callback is not None:
        try:
            native_callback = inspect.iscoroutinefunction(callback)
        except BaseException:
            native_callback = False
        if not native_callback:
            callback_outcome = _BoundedOutcome("revoke_not_native_coroutine")
        else:
            try:
                awaitable = callback()
            except BaseException as error:
                callback_outcome = _BoundedOutcome("revoke_failed", _portable_error_type(error, ()))
            else:
                if not inspect.iscoroutine(awaitable):
                    close = getattr(awaitable, "close", None)
                    if callable(close):
                        close()
                    callback_outcome = _BoundedOutcome("revoke_not_native_coroutine")
                else:
                    callback_outcome = await _bounded_coroutine(
                        awaitable,
                        timeout_seconds=timeout_seconds,
                        cancel_timeout_seconds=cancel_timeout_seconds,
                    )
    try:
        probe._probe()
    except PluginServiceRevokedError as error:
        probe_denied = error.__cause__ is None and error.__context__ is None
    except BaseException:
        probe_denied = False
    else:
        probe_denied = False
    if setup_error is not None:
        return _BoundedOutcome("service_catalog_invalid", setup_error, callback_outcome.task_pending)
    if callback_outcome.code != "completed":
        return callback_outcome
    if not probe_denied:
        return _BoundedOutcome("revocation_probe_failed")
    return _BoundedOutcome("revoked")


async def _bounded_coroutine(
    coroutine: Any,
    *,
    timeout_seconds: float,
    cancel_timeout_seconds: float,
) -> _BoundedOutcome:
    task = asyncio.create_task(coroutine, name="fastsim-conformance-service-revoke")
    done, _ = await asyncio.wait((task,), timeout=timeout_seconds)
    if not done:
        task.cancel()
        cancelled, pending = await asyncio.wait((task,), timeout=cancel_timeout_seconds)
        for completed in cancelled:
            if not completed.cancelled():
                with suppress(BaseException):
                    completed.exception()
        return _BoundedOutcome("revoke_timeout", "PluginHookTimeoutError", bool(pending))
    try:
        task.result()
    except BaseException as error:
        return _BoundedOutcome("revoke_failed", _portable_error_type(error, ()))
    return _BoundedOutcome("completed")


def _record_terminal_checks(
    host: PluginHost,
    plugin_owned: bool,
    runner_task_pending: bool,
    any_pending_task: bool,
    results: _ResultBuilder,
) -> None:
    close_failure = next(
        (failure for failure in host.snapshot.failures if failure.phase is PluginLifecyclePhase.CLOSE),
        None,
    )
    closed = any(event.kind is PluginEventKind.PLUGIN_CLOSED for event in host.events)
    if not results.has(PluginConformanceCheck.LIFECYCLE_CLOSE):
        if plugin_owned and close_failure is None and closed:
            results.passed(
                PluginConformanceCheck.LIFECYCLE_CLOSE,
                "closed",
                "plugin close completed exactly once within its wall-time budget",
            )
        elif plugin_owned:
            results.failed(
                PluginConformanceCheck.LIFECYCLE_CLOSE,
                "close_failed",
                "plugin close did not complete exactly once within its wall-time budget",
                None if close_failure is None else close_failure.error_type,
            )
        else:
            results.failed(
                PluginConformanceCheck.LIFECYCLE_CLOSE,
                "not_run",
                "plugin close was not run because factory creation did not return an owned instance",
            )

    task_failure = next(
        (
            failure
            for failure in host.snapshot.failures
            if failure.phase in {PluginLifecyclePhase.TASK, PluginLifecyclePhase.TASK_CLEANUP}
        ),
        None,
    )
    if host.snapshot.active_task_count:
        results.failed(
            PluginConformanceCheck.TASK_CLEANUP,
            "task_leak",
            "one or more plugin-owned asyncio tasks remained active after close",
            None if task_failure is None else task_failure.error_type,
        )
    elif runner_task_pending:
        results.failed(
            PluginConformanceCheck.TASK_CLEANUP,
            "runner_task_leak",
            "a service-revocation task remained active after bounded cancellation",
            "PluginHookTimeoutError",
        )
    elif any_pending_task:
        results.failed(
            PluginConformanceCheck.TASK_CLEANUP,
            "unmanaged_task_leak",
            "plugin distribution or factory work left an unowned asyncio task active",
        )
    elif task_failure is not None:
        results.failed(
            PluginConformanceCheck.TASK_CLEANUP,
            "managed_task_failed",
            "a managed plugin task failed or resisted bounded cleanup",
            task_failure.error_type,
        )
    else:
        results.passed(
            PluginConformanceCheck.TASK_CLEANUP,
            "no_task_leak",
            "all Host-owned asyncio tasks completed or were cancelled before close returned",
        )


def _wrapped_services(
    services: PluginServices | Mapping[str, PluginService] | None,
    token: _RevocationToken,
) -> tuple[PluginServices, _RevocableService, str | None]:
    probe = _RevocableService(_ProbeService(), token)
    try:
        catalog = PluginServices() if services is None else services
        if not isinstance(catalog, PluginServices):
            catalog = PluginServices(catalog)
        wrapped = {name: _RevocableService(catalog.require(name), token) for name in sorted(tuple(catalog))}
        return PluginServices(wrapped), probe, None
    except BaseException as error:
        return PluginServices(), probe, _portable_error_type(error, ())


def _published_factories(published: object) -> tuple[object, ...]:
    value = published
    if isinstance(value, type) or (callable(value) and not _looks_like_factory(value)):
        value = value()
    if _looks_like_factory(value):
        return (value,)
    if isinstance(value, Iterable) and not isinstance(value, (str, bytes, bytearray)):
        values = tuple(value)
        if values and all(_looks_like_factory(item) for item in values):
            return values
    raise TypeError("selected entry point did not publish a factory or a finite factory iterable")


def _matching_published_factory(factories: tuple[object, ...], binding: PluginBinding) -> object | None:
    if len(factories) == 1:
        return factories[0]
    matching: list[object] = []
    for factory in factories:
        try:
            descriptor = factory.descriptor
        except BaseException:
            continue
        if (
            type(descriptor) is PluginFactoryDescriptor
            and descriptor.plugin_id == binding.plugin_id
            and descriptor.plugin_version == binding.plugin_version
            and descriptor.api_version == PLUGIN_API_VERSION
        ):
            matching.append(factory)
    return matching[0] if len(matching) == 1 else None


def _looks_like_factory(value: object) -> bool:
    try:
        create = value.create
    except BaseException:
        return False
    descriptor = inspect.getattr_static(value, "descriptor", None)
    return descriptor is not None and callable(create)


def _entry_point_matches(entry_point: object, provenance: PluginFactoryProvenance) -> bool:
    try:
        distribution = entry_point.dist
        distribution_name = distribution.name
        distribution_version = distribution.version
        name = entry_point.name
        value = entry_point.value
    except BaseException:
        return False
    return (
        type(distribution_name) is str
        and _normalize_distribution(distribution_name) == _normalize_distribution(provenance.distribution)
        and type(distribution_version) is str
        and distribution_version == provenance.distribution_version
        and type(name) is str
        and name == provenance.entry_point
        and type(value) is str
        and value == provenance.entry_point_value
    )


def _normalize_distribution(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def _canonical_provenance(value: PluginFactoryProvenance) -> PluginFactoryProvenance:
    return PluginFactoryProvenance(
        distribution=str.__str__(value.distribution),
        distribution_version=str.__str__(value.distribution_version),
        entry_point=str.__str__(value.entry_point),
        entry_point_value=str.__str__(value.entry_point_value),
        api_version=str.__str__(value.api_version),
    )


def _lifecycle_failure_code(error: BaseException) -> str:
    error_type = _lifecycle_failure_type(error)
    return "timeout" if error_type == "PluginHookTimeoutError" else "hook_failed"


def _lifecycle_failure_type(error: BaseException) -> str:
    if isinstance(error, PluginLifecycleError) and error.failures:
        return _portable_error_type(error.failures[0].error_type, ()) or "PluginError"
    return _portable_error_type(error, ()) or "PluginError"


def _portable_error_type(error: BaseException | str | None, redactions: tuple[str, ...]) -> str | None:
    if error is None:
        return None
    if isinstance(error, str):
        value = str.__str__(error)
    else:
        try:
            value = type.__getattribute__(type(error), "__name__")
            value = str.__str__(value)
        except BaseException:
            return "PluginError"
    if _ERROR_TYPE.fullmatch(value) is None or any(secret in value for secret in redactions):
        return "PluginError"
    return value


def _private_text_values(value: object) -> tuple[str, ...]:
    found: set[str] = set()

    def visit(item: object) -> None:
        if isinstance(item, str):
            exact = str.__str__(item)
            if exact:
                found.add(exact)
            return
        if isinstance(item, tuple):
            for child in item:
                visit(child)
            return
        if isinstance(item, Mapping):
            for key, child in item.items():
                visit(key)
                visit(child)

    visit(value)
    return tuple(sorted(found))


def _make_report(
    binding: PluginBinding,
    source: PluginConformanceSource,
    provenance: PluginFactoryProvenance | None,
    results: _ResultBuilder,
    *,
    sanitization: bool,
) -> PluginConformanceReport:
    values = (
        results.values()
        if sanitization
        else tuple(
            result
            for check in _CHECK_ORDER
            if check is not PluginConformanceCheck.FAILURE_SANITIZATION
            for result in (results.result(check),)
            if result is not None
        )
    )
    if not sanitization:
        values += (
            PluginConformanceResult(
                check=PluginConformanceCheck.FAILURE_SANITIZATION,
                status=PluginConformanceStatus.PASS,
                code="portable_pending",
                message="report portability validation is pending",
            ),
        )
        ordered = {result.check: result for result in values}
        for check in _CHECK_ORDER:
            if check not in ordered:
                ordered[check] = PluginConformanceResult(
                    check=check,
                    status=PluginConformanceStatus.FAIL,
                    code="not_run",
                    message="check was not run because an earlier required contract failed",
                )
        values = tuple(ordered[check] for check in _CHECK_ORDER)
    return PluginConformanceReport(
        instance=_exact_text(binding.instance),
        role=_exact_text(binding.role),
        plugin_id=_exact_text(binding.plugin_id),
        plugin_version=_exact_text(binding.plugin_version),
        api_version=PLUGIN_API_VERSION,
        manifest_sha256=_exact_text(binding.manifest_sha256),
        variant=_exact_text(binding.variant),
        source=source,
        provenance=provenance,
        results=values,
    )


def _portable_payload(value: object) -> bool:
    value_type = type(value)
    if value is None or value_type in {bool, int, str}:
        return True
    if value_type is float:
        return math.isfinite(value)
    if value_type is list:
        return all(_portable_payload(item) for item in value)
    if value_type is dict:
        return all(type(key) is str and _portable_payload(item) for key, item in value.items())
    return False


def _has_other_pending_tasks() -> bool:
    current = asyncio.current_task()
    return any(task is not current and not task.done() for task in asyncio.all_tasks())


def _conformance_digest(binding: PluginBinding) -> str:
    fields = (
        _exact_text(binding.instance),
        _exact_text(binding.plugin_id),
        _exact_text(binding.plugin_version),
        _exact_text(binding.manifest_sha256),
    )
    return hashlib.sha256("\0".join(fields).encode("utf-8")).hexdigest()


def _exact_text(value: str) -> str:
    return str.__str__(value)


def _positive_seconds(value: object, name: str) -> float:
    if type(value) is int:
        result = float(int.__int__(value))
    elif type(value) is float:
        result = float.__float__(value)
    else:
        raise TypeError(f"{name} must be a finite positive number")
    if not math.isfinite(result) or result <= 0.0:
        raise ValueError(f"{name} must be a finite positive number")
    return result


def _bounded_loop_cleanup(loop: asyncio.AbstractEventLoop, timeout_seconds: float) -> None:
    async def cleanup() -> None:
        current = asyncio.current_task()
        pending = tuple(task for task in asyncio.all_tasks(loop) if task is not current and not task.done())
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait(pending, timeout=timeout_seconds)

    loop.run_until_complete(cleanup())


__all__ = (
    "PLUGIN_CONFORMANCE_REPORT_VERSION",
    "PluginConformanceCheck",
    "PluginConformanceError",
    "PluginConformanceOptions",
    "PluginConformanceReport",
    "PluginConformanceResult",
    "PluginConformanceSource",
    "PluginConformanceStatus",
    "run_plugin_conformance",
)
