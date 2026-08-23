"""Plan-locked, selected-only discovery of installed runtime factories."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from importlib import metadata
from typing import Any

from fastsim.plan import ExecutionPlan, FrozenDict, ResolvedComponent

from .events import PluginFactoryProvenance
from .spi import (
    PLUGIN_API_VERSION,
    PluginBinding,
    PluginContractError,
    PluginFactory,
    PluginFactoryDescriptor,
    RuntimePlugin,
)

_ENTRY_POINT_GROUP = "fastsim.plugins"
_RUNTIME_FIELDS = frozenset(
    {
        "api_version",
        "distribution",
        "distribution_version",
        "entry_point",
        "value",
    }
)
_ENTRY_POINT_RE = re.compile(r"^[A-Za-z](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")
_ENTRY_POINT_VALUE_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*:"
    r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$"
)
_DISTRIBUTION_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")
_DISTRIBUTION_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.!+_-]*$")


@dataclass(frozen=True, slots=True)
class InstalledPluginFactory:
    """A validated factory plus its exact installed-package provenance."""

    factory: PluginFactory
    provenance: PluginFactoryProvenance

    @property
    def distribution(self) -> str:
        return self.provenance.distribution

    @property
    def distribution_version(self) -> str:
        return self.provenance.distribution_version

    @property
    def entry_point(self) -> str:
        return self.provenance.entry_point

    @property
    def entry_point_value(self) -> str:
        return self.provenance.entry_point_value

    @property
    def api_version(self) -> str:
        return self.provenance.api_version

    def create(self, binding: PluginBinding) -> RuntimePlugin:
        descriptor = _factory_descriptor(self.factory)
        if descriptor.plugin_id != binding.plugin_id:
            raise PluginContractError(f"factory {descriptor.plugin_id!r} cannot create binding {binding.plugin_id!r}")
        if descriptor.plugin_version != binding.plugin_version:
            raise PluginContractError(
                f"installed plugin {descriptor.plugin_id} is {descriptor.plugin_version}, "
                f"but the execution plan locked {binding.plugin_version}"
            )
        if descriptor.api_version != self.provenance.api_version:
            raise PluginContractError(
                f"installed plugin API is {descriptor.api_version!r}, "
                f"but the execution plan locked {self.provenance.api_version!r}"
            )
        plugin = self.factory.create(binding)
        if not isinstance(plugin, RuntimePlugin):
            raise PluginContractError(
                f"factory {descriptor.plugin_id!r} returned an object that does not implement RuntimePlugin"
            )
        return plugin


class InstalledPluginRegistry:
    """Exact selected-factory registry; runtime discovery never loads unselected code."""

    def __init__(self) -> None:
        self._factories: dict[str, InstalledPluginFactory] = {}
        self._sealed = False

    @property
    def identities(self) -> tuple[str, ...]:
        return tuple(sorted(self._factories))

    @property
    def sealed(self) -> bool:
        return self._sealed

    def register(
        self,
        factory: PluginFactory,
        *,
        provenance: PluginFactoryProvenance,
    ) -> InstalledPluginFactory:
        """Register one already-selected factory before this registry is sealed."""

        if self._sealed:
            raise PluginContractError("selected plugin registry is sealed")
        descriptor = _factory_descriptor(factory)
        if not isinstance(provenance, PluginFactoryProvenance):
            raise PluginContractError("plugin factory provenance must be PluginFactoryProvenance")
        if provenance.api_version != descriptor.api_version:
            raise PluginContractError(
                f"factory API {descriptor.api_version!r} differs from provenance {provenance.api_version!r}"
            )
        installed = InstalledPluginFactory(factory, provenance)
        existing = self._factories.get(descriptor.plugin_id)
        if existing is not None:
            raise PluginContractError(
                f"plugin {descriptor.plugin_id!r} is published by both "
                f"{existing.distribution!r} and {provenance.distribution!r}"
            )
        self._factories[descriptor.plugin_id] = installed
        return installed

    def inspect(self, plugin_id: str) -> InstalledPluginFactory:
        """Return selected package provenance without creating plugin code."""

        try:
            return self._factories[plugin_id]
        except KeyError as error:
            raise PluginContractError(f"runtime package for {plugin_id!r} is not selected") from error

    def resolve(self, binding: PluginBinding) -> InstalledPluginFactory:
        factory = self._factories.get(binding.plugin_id)
        if factory is None:
            selected = ", ".join(self.identities) or "<none>"
            raise PluginContractError(
                f"runtime package for {binding.plugin_id!r} is not selected; selected plugins: {selected}"
            )
        descriptor = _factory_descriptor(factory.factory)
        if descriptor.plugin_version != binding.plugin_version:
            raise PluginContractError(
                f"installed plugin {binding.plugin_id} is {descriptor.plugin_version}, "
                f"but the execution plan locked {binding.plugin_version}"
            )
        return factory

    def load_selected(self, plan: ExecutionPlan) -> None:
        """Load exactly the entry points locked by ``plan`` and then seal the registry."""

        if not isinstance(plan, ExecutionPlan):
            raise TypeError("selected plugin discovery requires an ExecutionPlan")
        if self._sealed or self._factories:
            raise PluginContractError("selected plugin discovery may run only once on an empty registry")

        bindings = tuple(PluginBinding.from_plan(plan, instance) for instance in sorted(plan.plugins))
        if not bindings:
            self._sealed = True
            return

        selections: dict[tuple[str, str, str, str], tuple[PluginBinding, PluginFactoryProvenance]] = {}
        for binding in bindings:
            key = (binding.plugin_id, binding.plugin_version, binding.variant, binding.manifest_sha256)
            provenance = _locked_runtime_provenance(plan, binding)
            existing = selections.get(key)
            if existing is not None and existing[1] != provenance:
                raise PluginContractError(f"plugin component {binding.plugin_id!r} has inconsistent runtime provenance")
            selections[key] = (binding, provenance)

        try:
            entry_points = tuple(metadata.entry_points(group=_ENTRY_POINT_GROUP))
        except BaseException as error:
            raise PluginContractError(
                f"plugin entry-point metadata enumeration failed: {type(error).__name__}"
            ) from None

        pending = InstalledPluginRegistry()
        for _, (binding, locked) in sorted(selections.items()):
            candidates = [entry_point for entry_point in entry_points if _entry_point_matches(entry_point, locked)]
            if not candidates:
                raise PluginContractError(
                    f"no installed {_ENTRY_POINT_GROUP} entry point exactly matches the locked runtime "
                    f"for {binding.plugin_id!r}"
                )
            if len(candidates) != 1:
                raise PluginContractError(
                    f"multiple installed {_ENTRY_POINT_GROUP} entry points exactly match the locked runtime "
                    f"for {binding.plugin_id!r}"
                )
            candidate = candidates[0]
            try:
                loaded = candidate.load()
            except BaseException as error:
                raise PluginContractError(
                    f"selected plugin entry point {locked.entry_point!r} failed to load: {type(error).__name__}"
                ) from None
            factories = _factory_values(loaded)
            matching = tuple(
                factory for factory in factories if _descriptor_matches(_factory_descriptor(factory), binding, locked)
            )
            if not matching:
                raise PluginContractError(
                    f"selected entry point {locked.entry_point!r} published no factory matching "
                    f"{binding.plugin_id}@{binding.plugin_version} and API {locked.api_version!r}"
                )
            if len(matching) != 1:
                raise PluginContractError(
                    f"selected entry point {locked.entry_point!r} published multiple factories matching "
                    f"{binding.plugin_id}@{binding.plugin_version} and API {locked.api_version!r}"
                )
            pending.register(matching[0], provenance=locked)

        self._factories = dict(pending._factories)
        self._sealed = True


def _locked_runtime_provenance(plan: ExecutionPlan, binding: PluginBinding) -> PluginFactoryProvenance:
    matches = tuple(component for component in plan.components if _component_matches_binding(component, binding))
    if len(matches) != 1:
        raise PluginContractError(
            f"plugin binding {binding.instance!r} must join exactly one resolved component; found {len(matches)}"
        )
    component = matches[0]
    plugin_semantics = component.semantics.get("plugin")
    if not isinstance(plugin_semantics, FrozenDict):
        raise PluginContractError(f"plugin component {binding.plugin_id!r} has no immutable semantics.plugin mapping")
    runtime = plugin_semantics.get("runtime")
    if not isinstance(runtime, FrozenDict) or frozenset(runtime) != _RUNTIME_FIELDS:
        raise PluginContractError(
            f"plugin component {binding.plugin_id!r} has invalid locked semantics.plugin.runtime metadata"
        )
    values = {field: runtime.get(field) for field in _RUNTIME_FIELDS}
    if not all(isinstance(value, str) for value in values.values()):
        raise PluginContractError(f"plugin component {binding.plugin_id!r} runtime metadata must contain strings")
    entry_point = values["entry_point"]
    entry_point_value = values["value"]
    distribution = values["distribution"]
    distribution_version = values["distribution_version"]
    api_version = values["api_version"]
    assert isinstance(entry_point, str)
    assert isinstance(entry_point_value, str)
    assert isinstance(distribution, str)
    assert isinstance(distribution_version, str)
    assert isinstance(api_version, str)
    if (
        _ENTRY_POINT_RE.fullmatch(entry_point) is None
        or _ENTRY_POINT_VALUE_RE.fullmatch(entry_point_value) is None
        or _DISTRIBUTION_RE.fullmatch(distribution) is None
        or _DISTRIBUTION_VERSION_RE.fullmatch(distribution_version) is None
        or api_version != PLUGIN_API_VERSION
    ):
        raise PluginContractError(f"plugin component {binding.plugin_id!r} runtime metadata is not canonical")
    return PluginFactoryProvenance(
        distribution=distribution,
        distribution_version=distribution_version,
        entry_point=entry_point,
        entry_point_value=entry_point_value,
        api_version=api_version,
    )


def _component_matches_binding(component: ResolvedComponent, binding: PluginBinding) -> bool:
    return (
        isinstance(component, ResolvedComponent)
        and component.kind == "plugin"
        and component.identity == binding.plugin_id
        and component.version == binding.plugin_version
        and component.variant == binding.variant
        and component.manifest_sha256 == binding.manifest_sha256
    )


def _entry_point_matches(entry_point: Any, locked: PluginFactoryProvenance) -> bool:
    try:
        distribution = entry_point.dist
        distribution_name = distribution.name
        distribution_version = distribution.version
        name = entry_point.name
        value = entry_point.value
    except BaseException:
        return False
    return (
        isinstance(distribution_name, str)
        and _normalize_distribution_name(distribution_name) == _normalize_distribution_name(locked.distribution)
        and distribution_version == locked.distribution_version
        and name == locked.entry_point
        and value == locked.entry_point_value
    )


def _normalize_distribution_name(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def _factory_values(value: object) -> tuple[PluginFactory, ...]:
    published = value
    if isinstance(published, type) or (not isinstance(published, PluginFactory) and callable(published)):
        try:
            published = published()
        except BaseException as error:
            raise PluginContractError(f"selected plugin factory provider failed: {type(error).__name__}") from None
    if isinstance(published, PluginFactory):
        factories = (published,)
    elif isinstance(published, Iterable) and not isinstance(published, (str, bytes)):
        try:
            factories = tuple(published)
        except BaseException as error:
            raise PluginContractError(f"selected plugin factory iterable failed: {type(error).__name__}") from None
        if not factories:
            raise PluginContractError("selected plugin entry point published an empty factory iterable")
        if not all(isinstance(factory, PluginFactory) for factory in factories):
            raise PluginContractError("selected plugin entry point published a mixed non-factory iterable")
    else:
        raise PluginContractError(
            "selected fastsim.plugins entry point must publish a factory, factory provider, or factory iterable"
        )
    for factory in factories:
        _factory_descriptor(factory)
    return factories


def _factory_descriptor(factory: PluginFactory) -> PluginFactoryDescriptor:
    if not isinstance(factory, PluginFactory):
        raise PluginContractError("fastsim.plugins entry point did not publish a PluginFactory")
    try:
        descriptor = factory.descriptor
    except BaseException as error:
        raise PluginContractError(f"plugin factory descriptor could not be read: {type(error).__name__}") from None
    if not isinstance(descriptor, PluginFactoryDescriptor):
        raise PluginContractError("plugin factory descriptor must be PluginFactoryDescriptor")
    return descriptor


def _descriptor_matches(
    descriptor: PluginFactoryDescriptor,
    binding: PluginBinding,
    locked: PluginFactoryProvenance,
) -> bool:
    return (
        descriptor.plugin_id == binding.plugin_id
        and descriptor.plugin_version == binding.plugin_version
        and descriptor.api_version == locked.api_version
    )


__all__ = (
    "InstalledPluginFactory",
    "InstalledPluginRegistry",
)
