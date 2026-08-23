from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from fastsim.plan import ExecutionPlan, FrozenDict, ResolvedComponent, ScenarioPlan, content_digest, freeze
from fastsim.plugins import (
    PLUGIN_API_VERSION,
    InstalledPluginRegistry,
    PluginBinding,
    PluginContractError,
    PluginFactoryDescriptor,
    PluginRuntimeContext,
    PluginStopReason,
)
from fastsim.plugins.events import PluginFactoryProvenance

_PLUGIN_ID = "plugin://example/interface"
_PLUGIN_VERSION = "1.0.0"
_MANIFEST_SHA256 = "a" * 64
_RUNTIME = {
    "api_version": PLUGIN_API_VERSION,
    "distribution": "fastsim-plugin-suite",
    "distribution_version": "4.2.0",
    "entry_point": "fastsim.suite",
    "value": "fastsim_plugin_suite.plugin:create_factories",
}


class ExamplePlugin:
    async def prepare(self, context: PluginRuntimeContext) -> None:
        del context

    async def start(self) -> None:
        return None

    async def stop(self, reason: PluginStopReason) -> None:
        del reason

    async def close(self) -> None:
        return None


class ExampleFactory:
    def __init__(self, plugin_id: str = _PLUGIN_ID, version: str = _PLUGIN_VERSION) -> None:
        self._descriptor = PluginFactoryDescriptor(plugin_id, version)

    @property
    def descriptor(self) -> PluginFactoryDescriptor:
        return self._descriptor

    def create(self, binding: PluginBinding) -> ExamplePlugin:
        del binding
        return ExamplePlugin()


class FakeEntryPoint:
    def __init__(
        self,
        published,
        *,
        name: str = _RUNTIME["entry_point"],
        value: str = _RUNTIME["value"],
        distribution: str = "FastSim.Plugin_Suite",
        distribution_version: str = _RUNTIME["distribution_version"],
    ) -> None:
        self.name = name
        self.value = value
        self.dist = SimpleNamespace(name=distribution, version=distribution_version)
        self.published = published
        self.load_calls = 0

    def load(self):
        self.load_calls += 1
        if isinstance(self.published, BaseException):
            raise self.published
        return self.published


def _component(runtime: dict[str, str] | None = None) -> ResolvedComponent:
    semantics = freeze({"plugin": {"role": "interface", "runtime": runtime or _RUNTIME}})
    assert isinstance(semantics, FrozenDict)
    return ResolvedComponent(
        requested=_PLUGIN_ID,
        identity=_PLUGIN_ID,
        version=_PLUGIN_VERSION,
        kind="plugin",
        manifest_sha256=_MANIFEST_SHA256,
        manifest_source="manifest.yaml",
        variant="*",
        capabilities=("plugin.control_producer",),
        requires=(),
        semantics=semantics,
        defaults=FrozenDict(),
        config_schema=FrozenDict(),
        resources=(),
    )


def _plan(*instances: str) -> ExecutionPlan:
    plugins = freeze(
        {
            instance: {
                "access": {"control": {}, "observe": [], "services": []},
                "bindings": {},
                "component": {
                    "identity": _PLUGIN_ID,
                    "manifest_sha256": _MANIFEST_SHA256,
                    "variant": "*",
                    "version": _PLUGIN_VERSION,
                },
                "config": {},
                "requirements": {
                    "bindings": {},
                    "control_groups": {},
                    "observation_channels": [],
                    "services": [],
                },
                "role": "interface",
                "session": {},
            }
            for instance in instances
        }
    )
    assert isinstance(plugins, FrozenDict)
    scenario = ScenarioPlan(
        schema="fastsim-scenario-plan/1",
        source=FrozenDict({"authoring_path": "scenario", "kind": "inline"}),
        scene=FrozenDict(),
        behavior=None,
        evaluation=None,
        digest=content_digest({"behavior": None, "evaluation": None, "scene": {}, "schema": "fastsim-scenario-plan/1"}),
    )
    return ExecutionPlan(
        schema="fastsim-execution-plan/2",
        name="selected-discovery",
        backend="pybullet",
        runtime=FrozenDict(),
        scenario=scenario,
        entities=FrozenDict(),
        control=FrozenDict({"precedence": ()}),
        plugins=plugins,
        components=(_component(),) if instances else (),
        provenance=FrozenDict(),
        authoring_sha256="b" * 64,
        effective_sha256="c" * 64,
        digest="d" * 64,
    )


def _install_entry_points(monkeypatch, entry_points: list[FakeEntryPoint]) -> None:
    monkeypatch.setattr(
        "fastsim.plugins.discovery.metadata.entry_points",
        lambda *, group: entry_points if group == "fastsim.plugins" else [],
    )


def test_selected_only_loads_exact_locked_entry_point_once_for_multiple_instances(monkeypatch) -> None:
    other = ExampleFactory("plugin://example/other")
    selected = FakeEntryPoint(lambda: (other, ExampleFactory()))
    unselected = FakeEntryPoint(
        AssertionError("unselected entry point executed"),
        name="fastsim.unselected",
        value="fastsim_unselected:create_factory",
        distribution="fastsim-plugin-unselected",
    )
    _install_entry_points(monkeypatch, [unselected, selected])

    plan = _plan("web", "mcp")
    registry = InstalledPluginRegistry()
    registry.load_selected(plan)

    assert registry.sealed
    assert registry.identities == (_PLUGIN_ID,)
    assert selected.load_calls == 1
    assert unselected.load_calls == 0
    installed = registry.resolve(PluginBinding.from_plan(plan, "web"))
    assert installed.distribution == _RUNTIME["distribution"]
    assert installed.distribution_version == _RUNTIME["distribution_version"]
    assert installed.entry_point == _RUNTIME["entry_point"]
    assert installed.entry_point_value == _RUNTIME["value"]
    assert installed.api_version == PLUGIN_API_VERSION


def test_empty_plan_seals_without_enumerating_installed_metadata(monkeypatch) -> None:
    def forbidden(*, group: str):
        raise AssertionError(f"metadata enumeration was not allowed for {group}")

    monkeypatch.setattr("fastsim.plugins.discovery.metadata.entry_points", forbidden)
    registry = InstalledPluginRegistry()
    registry.load_selected(_plan())
    assert registry.sealed
    assert registry.identities == ()


@pytest.mark.parametrize(
    "override",
    (
        {"name": "fastsim.other"},
        {"value": "fastsim_plugin_suite.plugin:other"},
        {"distribution": "fastsim-plugin-other"},
        {"distribution_version": "4.2.1"},
    ),
)
def test_wrong_entry_point_metadata_is_never_loaded(monkeypatch, override: dict[str, str]) -> None:
    candidate = FakeEntryPoint(ExampleFactory(), **override)
    _install_entry_points(monkeypatch, [candidate])
    with pytest.raises(PluginContractError, match="no installed"):
        InstalledPluginRegistry().load_selected(_plan("web"))
    assert candidate.load_calls == 0


def test_duplicate_exact_entry_point_metadata_fails_before_loading(monkeypatch) -> None:
    first = FakeEntryPoint(ExampleFactory())
    second = FakeEntryPoint(ExampleFactory())
    _install_entry_points(monkeypatch, [first, second])
    with pytest.raises(PluginContractError, match="multiple installed"):
        InstalledPluginRegistry().load_selected(_plan("web"))
    assert first.load_calls == second.load_calls == 0


@pytest.mark.parametrize(
    ("published", "message"),
    (
        ((), "empty factory iterable"),
        ((ExampleFactory(), object()), "mixed non-factory iterable"),
        ((ExampleFactory("plugin://example/other"),), "published no factory matching"),
        ((ExampleFactory(), ExampleFactory()), "published multiple factories matching"),
    ),
)
def test_selected_factory_publication_must_have_exactly_one_matching_factory(
    monkeypatch,
    published,
    message: str,
) -> None:
    _install_entry_points(monkeypatch, [FakeEntryPoint(published)])
    with pytest.raises(PluginContractError, match=message):
        InstalledPluginRegistry().load_selected(_plan("web"))


@pytest.mark.parametrize("published", (ExampleFactory(), ExampleFactory, lambda: ExampleFactory()))
def test_selected_entry_point_accepts_factory_object_class_and_zero_arg_provider(monkeypatch, published) -> None:
    entry_point = FakeEntryPoint(published)
    _install_entry_points(monkeypatch, [entry_point])
    registry = InstalledPluginRegistry()
    registry.load_selected(_plan("web"))
    assert registry.identities == (_PLUGIN_ID,)
    assert entry_point.load_calls == 1


def test_binding_must_join_exactly_one_resolved_component(monkeypatch) -> None:
    selected = FakeEntryPoint(ExampleFactory())
    _install_entry_points(monkeypatch, [selected])
    missing = replace(_plan("web"), components=())
    duplicate = replace(_plan("web"), components=(_component(), _component()))
    for plan in (missing, duplicate):
        with pytest.raises(PluginContractError, match="join exactly one resolved component"):
            InstalledPluginRegistry().load_selected(plan)
    assert selected.load_calls == 0


def test_selected_registry_is_frozen_after_preflight(monkeypatch) -> None:
    _install_entry_points(monkeypatch, [FakeEntryPoint(ExampleFactory())])
    registry = InstalledPluginRegistry()
    registry.load_selected(_plan("web"))
    provenance = PluginFactoryProvenance(
        distribution="fastsim-plugin-other",
        distribution_version="1.0.0",
        entry_point="fastsim.other",
        entry_point_value="fastsim_plugin_other:create_factory",
    )
    with pytest.raises(PluginContractError, match="sealed"):
        registry.register(ExampleFactory("plugin://example/other"), provenance=provenance)
