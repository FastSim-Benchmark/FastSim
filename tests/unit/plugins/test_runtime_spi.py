from __future__ import annotations

import asyncio
import gc
import weakref
from abc import ABCMeta
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType

import pytest

import fastsim.plan.immutable as immutable_module
import fastsim.plugins.spi as spi_module
from fastsim.api.frames import FRAME_QUERY_SERVICE_ID, FRAME_QUERY_SERVICE_KEY
from fastsim.api.geometry import SCENE_GEOMETRY_SERVICE_ID, SCENE_GEOMETRY_SERVICE_KEY
from fastsim.api.scene import SCENE_QUERY_SERVICE_ID, SCENE_QUERY_SERVICE_KEY
from fastsim.assets import ResourceResolver
from fastsim.config import ComponentRegistry, ConfigCompiler
from fastsim.plan import (
    ExecutionPlan,
    FrozenDict,
    ResolvedComponent,
    ResourceRecord,
    ScenarioPlan,
    content_digest,
    freeze,
    thaw,
)
from fastsim.plugins import (
    PLUGIN_API_VERSION,
    PLUGIN_PUBLIC_SERVICE_KEYS,
    InstalledPluginRegistry,
    PluginBinding,
    PluginContractError,
    PluginFactoryDescriptor,
    PluginRuntimeContext,
    PluginServices,
    PluginServiceUnavailableError,
    PluginStopReason,
)
from fastsim.plugins.events import PluginFactoryProvenance
from fastsim.plugins.host import PluginHost, PluginHostRegistration


class ExamplePlugin:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def prepare(self, context: PluginRuntimeContext) -> None:
        self.events.append(f"prepare:{context.binding.instance}")

    async def start(self) -> None:
        self.events.append("start")

    async def stop(self, reason: PluginStopReason) -> None:
        self.events.append(f"stop:{reason.value}")

    async def close(self) -> None:
        self.events.append("close")


class ExampleFactory:
    def __init__(self, plugin_id: str = "plugin://example/rulebased", version: str = "1.0.0") -> None:
        self._descriptor = PluginFactoryDescriptor(plugin_id, version)

    @property
    def descriptor(self) -> PluginFactoryDescriptor:
        return self._descriptor

    def create(self, binding: PluginBinding) -> ExamplePlugin:
        return ExamplePlugin()


class _NativeString(str):
    def __new__(cls, value: str) -> _NativeString:
        instance = super().__new__(cls, value)
        instance.native_handle = object()
        instance.mutable_state = []
        return instance

    def __str__(self) -> str:
        return "forged"


class _NativeSentinel:
    pass


class _HostileServiceName(str):
    def __new__(cls, value: str, retained: object) -> _HostileServiceName:
        instance = super().__new__(cls, value)
        instance.retained = retained
        instance.calls = []
        return instance

    def __hash__(self) -> int:
        self.calls.append("hash")
        raise RuntimeError("caller hash must not run")

    def __eq__(self, other: object) -> bool:
        self.calls.append("eq")
        raise RuntimeError("caller equality must not run")

    def __str__(self) -> str:
        self.calls.append("str")
        raise RuntimeError("caller string conversion must not run")

    def __repr__(self) -> str:
        self.calls.append("repr")
        raise RuntimeError("caller representation must not run")


class _HostileServiceKey:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __hash__(self) -> int:
        self.calls.append("hash")
        raise RuntimeError("caller hash must not run")

    def __str__(self) -> str:
        self.calls.append("str")
        raise RuntimeError("caller string conversion must not run")

    def __repr__(self) -> str:
        self.calls.append("repr")
        raise RuntimeError("caller representation must not run")


class _ExplodingRepresentationString(str):
    def __repr__(self) -> str:
        raise RuntimeError("private marker must not escape")


class _RaisingClassString(str):
    @property
    def __class__(self):
        raise RuntimeError("private marker must not escape")


class _RaisingClassObject:
    @property
    def __class__(self):
        raise RuntimeError("private marker must not escape")

    def get(self, *_args: object, **_kwargs: object) -> object:
        raise RuntimeError("private marker must not escape")


class _ForgedMroMeta(ABCMeta):
    @property
    def __mro__(cls):  # type: ignore[override]
        return (cls, str, object)


class _HiddenMroMeta(ABCMeta):
    @property
    def __mro__(cls):  # type: ignore[override]
        return (object,)


class _HiddenMroString(str, metaclass=_HiddenMroMeta):
    def __new__(cls, value: str) -> _HiddenMroString:
        instance = super().__new__(cls, value)
        instance.native_handle = object()
        instance.mutable_state = []
        return instance

    def __str__(self) -> str:
        return "forged"


class _ForgedMroList(list[object], metaclass=_ForgedMroMeta):
    pass


class _ForgedMroTuple(tuple[object, ...], metaclass=_ForgedMroMeta):
    pass


class _ForgedMroDict(dict[str, object], metaclass=_ForgedMroMeta):
    pass


class _ForgedMroMapping(Mapping[str, object], metaclass=_ForgedMroMeta):
    def __getitem__(self, key: str) -> object:
        if key != "mutable":
            raise KeyError(key)
        return []

    def __iter__(self):
        return iter(("mutable",))

    def __len__(self) -> int:
        return 1


class _SequentialIdentityMapping:
    """A mappingproxy source that can lie about duplicate private items."""

    def __init__(self, items: tuple[tuple[str, object], ...]) -> None:
        self._items = items
        self._positions: dict[str, int] = {}

    def __getitem__(self, key: str) -> object:
        matches = tuple(value for candidate, value in self._items if candidate == key)
        if not matches:
            raise KeyError(key)
        position = self._positions.get(key, 0)
        self._positions[key] = position + 1
        return matches[min(position, len(matches) - 1)]

    def __iter__(self):
        return (key for key, _ in self._items)

    def __len__(self) -> int:
        return len(self._items)


class _ReentrantItemsMapping:
    """Replace an owning FrozenDict after returning one admitted item."""

    def __init__(self, safe_value: object) -> None:
        self.owner: FrozenDict | None = None
        self.safe_value = safe_value

    def __getitem__(self, key: str) -> object:
        if key != "value" or self.owner is None:
            raise KeyError(key)
        object.__setattr__(self.owner, "_items", (("value", ["mutable"]),))
        return self.safe_value

    def __iter__(self):
        return iter(("value",))

    def __len__(self) -> int:
        return 1


class _ExplodingComponents:
    def __iter__(self):
        raise RuntimeError("private marker must not escape")


class _NeverInspectCatalogValue:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __iter__(self):
        self.calls.append("iter")
        raise RuntimeError("private marker must not escape")

    def __repr__(self) -> str:
        self.calls.append("repr")
        raise RuntimeError("private marker must not escape")


class _ExplodingMapping(Mapping[str, object]):
    def __getitem__(self, key: str) -> object:
        raise RuntimeError("private marker must not escape")

    def __iter__(self):
        raise RuntimeError("private marker must not escape")

    def __len__(self) -> int:
        raise RuntimeError("private marker must not escape")


def _forged_frozendict(items: tuple[tuple[str, object], ...]) -> FrozenDict:
    value = object.__new__(FrozenDict)
    object.__setattr__(value, "_items", items)
    object.__setattr__(value, "_mapping", MappingProxyType(_SequentialIdentityMapping(items)))
    object.__setattr__(value, "_hash", None)
    return value


class _NativeInteger(int):
    def __new__(cls, value: int) -> _NativeInteger:
        instance = super().__new__(cls, value)
        instance.native_handle = object()
        instance.mutable_state = []
        return instance


class _NativeFloat(float):
    def __new__(cls, value: float) -> _NativeFloat:
        instance = super().__new__(cls, value)
        instance.native_handle = object()
        instance.mutable_state = []
        return instance


def factory_provenance(
    *,
    distribution: str = "fastsim-example-rulebased",
    distribution_version: str = "1.0.0",
    entry_point: str = "example.rulebased",
    entry_point_value: str = "fastsim_example_rulebased:create_factory",
) -> PluginFactoryProvenance:
    return PluginFactoryProvenance(
        distribution=distribution,
        distribution_version=distribution_version,
        entry_point=entry_point,
        entry_point_value=entry_point_value,
        api_version=PLUGIN_API_VERSION,
    )


def configurable_compiled_plan(tmp_path: Path) -> ExecutionPlan:
    registry = ComponentRegistry()

    def register(manifest: dict[str, object]) -> None:
        identity = manifest["id"]
        assert isinstance(identity, str)
        registry.register(
            manifest,
            stable=True,
            source=str(tmp_path / f"{identity.replace('://', '-').replace('/', '-')}.yaml"),
            provider="runtime-boundary-test",
        )

    register(
        {
            "schema": "fastsim-component/2",
            "id": "plugin://example/rulebased",
            "version": "1.0.0",
            "kind": "plugin",
            "capabilities": [],
            "requires": [],
            "defaults": {"scheduling": {"mode": "servo"}},
            "semantics": {
                "plugin": {
                    "bindings": {
                        "allowed_entity_kinds": ["articulation", "robot"],
                        "implicit": "scenario_aliases",
                        "mode": "dynamic",
                    },
                    "configuration": {
                        "schema": "fastsim-plugin-configuration/1",
                        "components": ["policy"],
                    },
                    "role": "extension",
                    "runtime": {
                        "api_version": PLUGIN_API_VERSION,
                        "distribution": "fastsim-example-rulebased",
                        "distribution_version": "1.0.0",
                        "entry_point": "example.rulebased",
                        "value": "fastsim_example_rulebased:create_factory",
                    },
                    "services": {"optional": [], "required": []},
                }
            },
            "config_schema": {},
            "variants": {"*": {}},
        }
    )
    register(
        {
            "schema": "fastsim-component/1",
            "id": "model-adapter://fastsim/reference-droid",
            "version": "0.1.0",
            "kind": "config_component",
            "capabilities": [],
            "requires": [],
            "defaults": {"temperature": 0.0},
            "semantics": {
                "config_component": {
                    "schema": "fastsim-config-component/1",
                    "api_version": "fastsim-model-adapter/1",
                    "capability_digest": f"sha256:{'1' * 64}",
                    "runtime": {
                        "distribution": "fastsim-model-reference-remote",
                        "distribution_version": "0.1.0",
                        "entry_point_group": "fastsim.config_components",
                        "entry_point_name": "reference-droid",
                        "entry_point_value": "fastsim_model_reference_remote:create_adapter",
                    },
                }
            },
            "config_schema": {
                "type": "object",
                "properties": {"temperature": {"minimum": 0.0, "type": "number"}},
                "additionalProperties": False,
            },
            "variants": {"*": {}},
        }
    )
    register(
        {
            "schema": "fastsim-component/1",
            "id": "model-preset://fastsim/reference-droid",
            "version": "0.1.0",
            "kind": "config_preset",
            "capabilities": [],
            "requires": [],
            "defaults": {
                "policy": {
                    "use": "model-adapter://fastsim/reference-droid",
                    "config": {"temperature": 0.1},
                },
                "scheduling": {"mode": "chunk"},
            },
            "semantics": {
                "config_preset": {
                    "schema": "fastsim-config-preset/1",
                    "host": {"identity": "plugin://example/rulebased", "version": "1.0.0"},
                    "parameters": {},
                }
            },
            "config_schema": {"type": "object", "additionalProperties": False},
            "variants": {"*": {}},
        }
    )
    compiler = ConfigCompiler(
        registry,
        ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache"),
    )
    return compiler.compile_mapping(
        {
            "schema": "fastsim/2",
            "name": "plugin-configuration-runtime-boundary",
            "backend": "isaaclab",
            "scenario": {"scene": {}},
            "plugins": {
                "autonomy": {
                    "use": "plugin://example/rulebased",
                    "config": {"preset": "model-preset://fastsim/reference-droid"},
                }
            },
        }
    ).execution_plan


@dataclass(frozen=True)
class ExampleService:
    service_id: str


def compiled_plan() -> ExecutionPlan:
    plugins = freeze(
        {
            "autonomy": {
                "access": {
                    "control": {"robot": ["arm"]},
                    "observe": ["robot.joint_position"],
                    "services": ["control", "observations"],
                },
                "bindings": {"robot": "robots.robot", "target": "rigid_objects.cube"},
                "component": {
                    "identity": "plugin://example/rulebased",
                    "manifest_sha256": "a" * 64,
                    "variant": "*",
                    "version": "1.0.0",
                },
                "config": {"program": "tasks/pick.yaml"},
                "requirements": {
                    "control_groups": {"robot": ["arm"]},
                    "observation_channels": ["robot.joint_position"],
                },
                "role": "control_producer",
                "session": {
                    "freshness": {"max_observation_age_sim_s": 0.25},
                    "lease": {"timeout_s": 2.0},
                },
            }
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
        name="plugin-spi",
        backend="mujoco",
        runtime=FrozenDict({"physics_hz": 120, "seed": 7}),
        scenario=scenario,
        entities=FrozenDict(),
        control=FrozenDict({"default_robot": "robot", "precedence": ("autonomy",)}),
        plugins=plugins,
        components=(),
        provenance=FrozenDict(),
        authoring_sha256="b" * 64,
        effective_sha256="c" * 64,
        digest="d" * 64,
    )


def compiled_artifact_plan() -> ExecutionPlan:
    plan = compiled_plan()
    raw = thaw(plan.plugins["autonomy"])
    raw["config"] = {"artifact": {"uri": "/private/cache/policy.onnx", "sha256": "e" * 64}}
    raw["requirements"]["artifacts"] = {
        "model": {
            "cache_hit": True,
            "format": "onnx",
            "local_path": "/private/cache/policy.onnx",
            "requested_uri": "file:///private/cache/policy.onnx",
            "resolved_uri": "file:///private/cache/policy.onnx",
            "sha256": "e" * 64,
        }
    }
    plugins = freeze({"autonomy": raw})
    assert isinstance(plugins, FrozenDict)
    component = ResolvedComponent(
        requested="plugin://example/rulebased",
        identity="plugin://example/rulebased",
        version="1.0.0",
        kind="plugin",
        manifest_sha256="a" * 64,
        manifest_source="/private/catalog/rulebased.yaml",
        variant="*",
        capabilities=("plugin.control_producer",),
        requires=(),
        semantics=FrozenDict(
            {
                "plugin": FrozenDict(
                    {
                        "artifacts": FrozenDict(
                            {
                                "model": FrozenDict(
                                    {
                                        "format": "onnx",
                                        "required": True,
                                        "sha256": "artifact.sha256",
                                        "uri": "artifact.uri",
                                    }
                                )
                            }
                        )
                    }
                )
            }
        ),
        defaults=FrozenDict(),
        config_schema=FrozenDict(),
        resources=(
            ResourceRecord(
                name="model",
                role="policy",
                format="onnx",
                requested_uri="file:///private/cache/policy.onnx",
                resolved_uri="file:///private/cache/policy.onnx",
                local_path="/private/cache/policy.onnx",
                sha256="e" * 64,
                cache_hit=True,
            ),
        ),
    )
    return replace(plan, plugins=plugins, components=(component,))


def test_binding_is_owned_immutable_projection_of_execution_plan() -> None:
    plan = compiled_plan()
    binding = PluginBinding.from_plan(plan, "autonomy")

    assert binding.plugin_id == "plugin://example/rulebased"
    assert binding.plugin_version == "1.0.0"
    assert binding.variant == "*"
    assert binding.manifest_sha256 == "a" * 64
    assert binding.role == "control_producer"
    assert binding.component == plan.plugins["autonomy"]["component"]
    assert binding.requirements == plan.plugins["autonomy"]["requirements"]
    assert binding.bindings == plan.plugins["autonomy"]["bindings"]
    assert binding.access == plan.plugins["autonomy"]["access"]
    assert binding.session == plan.plugins["autonomy"]["session"]
    assert binding.config == plan.plugins["autonomy"]["config"]
    assert binding.component is not plan.plugins["autonomy"]["component"]
    assert binding.config is not plan.plugins["autonomy"]["config"]
    assert set(binding.component) == {"identity", "manifest_sha256", "variant", "version"}
    assert binding.config["program"] == "tasks/pick.yaml"
    assert binding.bindings["robot"] == "robots.robot"
    assert binding.bindings["target"] == "rigid_objects.cube"
    assert binding.access["control"]["robot"] == ("arm",)
    assert binding.session["lease"]["timeout_s"] == 2.0
    assert binding.requirements["control_groups"]["robot"] == ("arm",)

    with pytest.raises(TypeError):
        binding.component["identity"] = "plugin://example/model"  # type: ignore[index]
    with pytest.raises(TypeError):
        binding.bindings["robot"] = "robots.other"  # type: ignore[index]
    with pytest.raises(TypeError):
        binding.session["lease"]["timeout_s"] = 100.0  # type: ignore[index]


def test_compile_time_configuration_join_is_not_exposed_across_the_plugin_host_boundary(tmp_path: Path) -> None:
    configurable_plan = configurable_compiled_plan(tmp_path)
    compiled_plugin = configurable_plan.plugins["autonomy"]
    assert isinstance(compiled_plugin, FrozenDict)
    assert "configuration" in compiled_plugin
    expanded_config = thaw(compiled_plugin["config"])
    binding = PluginBinding.from_plan(configurable_plan, "autonomy")

    assert thaw(binding.config) == expanded_config
    assert not hasattr(binding, "configuration")

    class BoundaryPlugin:
        def __init__(self) -> None:
            self.context: PluginRuntimeContext | None = None

        async def prepare(self, context: PluginRuntimeContext) -> None:
            self.context = context

        async def start(self) -> None:
            return None

        async def stop(self, reason: PluginStopReason) -> None:
            assert reason is PluginStopReason.RUNTIME_STOPPED

        async def close(self) -> None:
            return None

    class BoundaryFactory:
        descriptor = PluginFactoryDescriptor("plugin://example/rulebased", "1.0.0")

        def __init__(self) -> None:
            self.received: PluginBinding | None = None
            self.plugin = BoundaryPlugin()

        def create(self, received: PluginBinding) -> BoundaryPlugin:
            self.received = received
            return self.plugin

    async def run_host() -> None:
        factory = BoundaryFactory()
        registration = PluginHostRegistration(
            binding=binding,
            services=PluginServices(),
            factory=factory,
            provenance=factory_provenance(),
        )
        host = PluginHost(
            (registration,),
            run_id="configuration-boundary",
            plan_digest="d" * 64,
        )
        await host.create()
        await host.prepare()
        await host.start()
        assert factory.received is binding
        assert factory.plugin.context is not None
        assert factory.plugin.context.binding is binding
        assert thaw(factory.plugin.context.binding.config) == expanded_config
        assert not hasattr(factory.received, "configuration")
        assert not hasattr(factory.plugin.context.binding, "configuration")
        await host.stop()
        await host.close()

    asyncio.run(run_host())


def test_legacy_plugin_plan_without_configuration_join_remains_accepted() -> None:
    plan = compiled_plan()

    assert "configuration" not in plan.plugins["autonomy"]
    binding = PluginBinding.from_plan(plan, "autonomy")
    assert thaw(binding.config) == {"program": "tasks/pick.yaml"}
    assert not hasattr(binding, "configuration")


@pytest.mark.parametrize(
    "configuration",
    (
        ("not", "a", "mapping"),
        FrozenDict({"nested": {"mutable": True}}),
        _ExplodingMapping(),
    ),
    ids=("wrong-type", "mutable-nested-value", "hostile-mapping"),
)
def test_binding_rejects_invalid_compile_time_configuration_join(configuration: object) -> None:
    plan = compiled_plan()
    raw = dict(plan.plugins["autonomy"])
    raw["configuration"] = configuration
    plugins = FrozenDict({"autonomy": FrozenDict(raw)})

    with pytest.raises(PluginContractError, match="configuration block must be deeply immutable") as caught:
        PluginBinding.from_plan(replace(plan, plugins=plugins), "autonomy")

    assert "private marker" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_binding_rejects_split_compile_time_configuration_join() -> None:
    plan = compiled_plan()
    configuration = FrozenDict({"schema": "fastsim-plugin-configuration-lock/1"})
    object.__setattr__(configuration, "_mapping", MappingProxyType({"schema": "forged"}))
    raw = dict(plan.plugins["autonomy"])
    raw["configuration"] = configuration
    plugins = FrozenDict({"autonomy": FrozenDict(raw)})

    with pytest.raises(PluginContractError, match="configuration block must be deeply immutable"):
        PluginBinding.from_plan(replace(plan, plugins=plugins), "autonomy")


def test_binding_projects_artifact_locations_behind_the_scoped_service() -> None:
    binding = PluginBinding.from_plan(compiled_artifact_plan(), "autonomy")

    assert thaw(binding.requirements)["artifacts"] == {"model": {"format": "onnx", "sha256": "e" * 64}}
    assert thaw(binding.config)["artifact"] == {
        "sha256": "e" * 64,
        "uri": "artifact://model",
    }
    public_binding = repr({"requirements": thaw(binding.requirements), "config": thaw(binding.config)})
    assert "/private/" not in public_binding
    assert "file://" not in public_binding


def test_binding_artifact_projection_fails_closed_without_exact_manifest_selector() -> None:
    plan = compiled_artifact_plan()
    with pytest.raises(PluginContractError, match="one exact resolved component"):
        PluginBinding.from_plan(replace(plan, components=()), "autonomy")

    raw = thaw(plan.plugins["autonomy"])
    raw["config"] = {"artifact": {"sha256": "e" * 64}}
    plugins = freeze({"autonomy": raw})
    assert isinstance(plugins, FrozenDict)
    with pytest.raises(PluginContractError, match="URI selector does not match config"):
        PluginBinding.from_plan(replace(plan, plugins=plugins), "autonomy")


@pytest.mark.parametrize(
    "missing",
    ("component", "role", "requirements", "bindings", "access", "session", "config"),
)
def test_binding_rejects_a_missing_fixed_contract_block(missing: str) -> None:
    plan = compiled_plan()
    raw = dict(plan.plugins["autonomy"])
    del raw[missing]
    malformed_plugins = freeze({"autonomy": raw})
    assert isinstance(malformed_plugins, FrozenDict)
    malformed = replace(plan, plugins=malformed_plugins)

    with pytest.raises(PluginContractError, match=rf"missing: .*{missing}"):
        PluginBinding.from_plan(malformed, "autonomy")


def test_binding_rejects_unexpected_contract_sibling() -> None:
    plan = compiled_plan()
    raw = dict(plan.plugins["autonomy"])
    raw["program"] = "must-live-in-config"
    malformed_plugins = freeze({"autonomy": raw})
    assert isinstance(malformed_plugins, FrozenDict)

    with pytest.raises(PluginContractError, match="unexpected: program"):
        PluginBinding.from_plan(replace(plan, plugins=malformed_plugins), "autonomy")


def test_binding_rejects_a_mutable_nested_compiled_block() -> None:
    plan = compiled_plan()
    raw = dict(plan.plugins["autonomy"])
    raw["session"] = FrozenDict({"lease": {"timeout_s": 2.0}})
    malformed_plugins = FrozenDict({"autonomy": FrozenDict(raw)})

    with pytest.raises(PluginContractError, match="session block must be deeply immutable"):
        PluginBinding.from_plan(replace(plan, plugins=malformed_plugins), "autonomy")


@pytest.mark.parametrize("block", ("requirements", "bindings", "access", "session", "config"))
def test_binding_rejects_wrong_compiled_block_type(block: str) -> None:
    plan = compiled_plan()
    raw = dict(plan.plugins["autonomy"])
    raw[block] = ("not", "a", "mapping")
    malformed_plugins = FrozenDict({"autonomy": FrozenDict(raw)})

    with pytest.raises(PluginContractError, match=rf"compiled {block} block must be deeply immutable"):
        PluginBinding.from_plan(replace(plan, plugins=malformed_plugins), "autonomy")


def test_binding_direct_construction_rejects_mutable_nested_values() -> None:
    with pytest.raises(PluginContractError, match="bindings must be deeply immutable"):
        PluginBinding(
            instance="autonomy",
            component=FrozenDict(
                {
                    "identity": "plugin://example/rulebased",
                    "manifest_sha256": "a" * 64,
                    "variant": "*",
                    "version": "1.0.0",
                }
            ),
            role="control_producer",
            requirements=FrozenDict(),
            bindings=FrozenDict({"robot": ["robots.robot"]}),
            access=FrozenDict(),
            session=FrozenDict(),
            config=FrozenDict(),
        )


@pytest.mark.parametrize(
    "native_value",
    (
        _NativeString("native"),
        _NativeInteger(7),
        _NativeFloat(1.25),
    ),
)
@pytest.mark.parametrize("block", ("requirements", "bindings", "access", "session", "config"))
def test_binding_direct_construction_detaches_native_scalar_sidecars(
    native_value: object,
    block: str,
) -> None:
    values = {
        "instance": "autonomy",
        "component": FrozenDict(
            {
                "identity": "plugin://example/rulebased",
                "manifest_sha256": "a" * 64,
                "variant": "*",
                "version": "1.0.0",
            }
        ),
        "role": "control_producer",
        "requirements": FrozenDict(),
        "bindings": FrozenDict(),
        "access": FrozenDict(),
        "session": FrozenDict(),
        "config": FrozenDict(),
    }
    values[block] = FrozenDict({"nested": (native_value,)})
    binding = PluginBinding(**values)  # type: ignore[arg-type]
    detached = getattr(binding, block)["nested"][0]
    assert type(detached) is type(native_value).__base__
    assert detached == native_value
    assert not hasattr(detached, "native_handle")
    assert not hasattr(detached, "mutable_state")


def test_binding_direct_construction_detaches_native_identity_fields() -> None:
    component = FrozenDict(
        {
            "identity": _NativeString("plugin://example/rulebased"),
            "manifest_sha256": "a" * 64,
            "variant": "*",
            "version": "1.0.0",
        }
    )
    binding = PluginBinding(
        instance="autonomy",
        component=component,
        role="control_producer",
        requirements=FrozenDict(),
        bindings=FrozenDict(),
        access=FrozenDict(),
        session=FrozenDict(),
        config=FrozenDict(),
    )
    assert type(binding.plugin_id) is str
    assert binding.plugin_id == "plugin://example/rulebased"


@pytest.mark.parametrize(
    ("field", "message"),
    (
        ("instance", "plugin instance name is invalid"),
        ("role", "plugin role is invalid"),
    ),
)
def test_binding_direct_construction_detaches_native_top_level_strings(field: str, message: str) -> None:
    values = {
        "instance": "autonomy",
        "component": FrozenDict(
            {
                "identity": "plugin://example/rulebased",
                "manifest_sha256": "a" * 64,
                "variant": "*",
                "version": "1.0.0",
            }
        ),
        "role": "control_producer",
        "requirements": FrozenDict(),
        "bindings": FrozenDict(),
        "access": FrozenDict(),
        "session": FrozenDict(),
        "config": FrozenDict(),
    }
    values[field] = _NativeString(values[field])
    binding = PluginBinding(**values)  # type: ignore[arg-type]
    assert type(getattr(binding, field)) is str
    assert getattr(binding, field) == values[field]


def test_factory_descriptor_detaches_native_string_sidecars() -> None:
    descriptor = PluginFactoryDescriptor(
        _NativeString("plugin://example/rulebased"),
        _NativeString("1.0.0"),
        _NativeString(PLUGIN_API_VERSION),
    )
    assert type(descriptor.plugin_id) is str
    assert type(descriptor.plugin_version) is str
    assert type(descriptor.api_version) is str


def test_factory_descriptor_invalid_api_never_formats_rejected_object() -> None:
    with pytest.raises(PluginContractError, match="factory API") as caught:
        PluginFactoryDescriptor(
            "plugin://example/rulebased",
            "1.0.0",
            _ExplodingRepresentationString("wrong-api"),
        )
    assert "private marker" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_factory_and_binding_reject_forged_class_without_inspection_leak() -> None:
    hostile = _RaisingClassObject()
    calls = (
        lambda: PluginFactoryDescriptor(hostile, "1.0.0"),  # type: ignore[arg-type]
        lambda: PluginBinding(
            instance=hostile,  # type: ignore[arg-type]
            component=FrozenDict(
                {
                    "identity": "plugin://example/rulebased",
                    "manifest_sha256": "a" * 64,
                    "variant": "*",
                    "version": "1.0.0",
                }
            ),
            role="control_producer",
            requirements=FrozenDict(),
            bindings=FrozenDict(),
            access=FrozenDict(),
            session=FrozenDict(),
            config=FrozenDict(),
        ),
        lambda: PluginBinding(
            instance="autonomy",
            component=FrozenDict(
                {
                    "identity": "plugin://example/rulebased",
                    "manifest_sha256": "a" * 64,
                    "variant": "*",
                    "version": "1.0.0",
                }
            ),
            role="control_producer",
            requirements=FrozenDict(),
            bindings=FrozenDict(),
            access=FrozenDict(),
            session=FrozenDict(),
            config=FrozenDict({"hostile": hostile}),
        ),
    )
    for call in calls:
        with pytest.raises(PluginContractError) as caught:
            call()
        assert "private marker" not in str(caught.value)
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None


def test_valid_string_subclasses_with_forged_class_are_detached_before_storage_and_lookup() -> None:
    binding = PluginBinding(
        instance=_RaisingClassString("autonomy"),
        component=FrozenDict(
            {
                "identity": _RaisingClassString("plugin://example/rulebased"),
                "manifest_sha256": _RaisingClassString("a" * 64),
                "variant": _RaisingClassString("*"),
                "version": _RaisingClassString("1.0.0"),
            }
        ),
        role=_RaisingClassString("control_producer"),
        requirements=FrozenDict(),
        bindings=FrozenDict(),
        access=FrozenDict(),
        session=FrozenDict(),
        config=FrozenDict({"value": _RaisingClassString("detached")}),
    )
    descriptor = PluginFactoryDescriptor(
        _RaisingClassString("plugin://example/rulebased"),
        _RaisingClassString("1.0.0"),
        _RaisingClassString(PLUGIN_API_VERSION),
    )
    from_plan = PluginBinding.from_plan(compiled_plan(), _RaisingClassString("autonomy"))

    for value in (
        binding.instance,
        binding.plugin_id,
        binding.manifest_sha256,
        binding.variant,
        binding.plugin_version,
        binding.role,
        binding.config["value"],
        descriptor.plugin_id,
        descriptor.plugin_version,
        descriptor.api_version,
        from_plan.instance,
    ):
        assert type(value) is str
        assert not hasattr(value, "native_handle")


def test_real_string_subclass_is_detached_even_when_metaclass_hides_its_mro() -> None:
    native = _HiddenMroString
    binding = PluginBinding(
        instance=native("autonomy"),
        component=FrozenDict(
            {
                "identity": native("plugin://example/rulebased"),
                "manifest_sha256": native("a" * 64),
                "variant": native("*"),
                "version": native("1.0.0"),
            }
        ),
        role=native("control_producer"),
        requirements=FrozenDict(),
        bindings=FrozenDict(),
        access=FrozenDict(),
        session=FrozenDict(),
        config=FrozenDict({"value": native("detached")}),
    )
    descriptor = PluginFactoryDescriptor(
        native("plugin://example/rulebased"),
        native("1.0.0"),
        native(PLUGIN_API_VERSION),
    )
    from_plan = PluginBinding.from_plan(compiled_plan(), native("autonomy"))

    for value in (
        binding.instance,
        binding.plugin_id,
        binding.manifest_sha256,
        binding.variant,
        binding.plugin_version,
        binding.role,
        binding.config["value"],
        descriptor.plugin_id,
        descriptor.plugin_version,
        descriptor.api_version,
        from_plan.instance,
    ):
        assert type(value) is str
        assert not hasattr(value, "native_handle")
        assert not hasattr(value, "mutable_state")


def test_from_plan_rejects_invalid_or_split_plugin_catalog_before_lookup() -> None:
    plan = compiled_plan()
    malformed = replace(plan, plugins=_RaisingClassObject())  # type: ignore[arg-type]
    split = FrozenDict({"autonomy": plan.plugins["autonomy"]})
    object.__setattr__(split, "_mapping", MappingProxyType({"other": plan.plugins["autonomy"]}))

    for candidate in (malformed, replace(plan, plugins=split)):
        with pytest.raises(PluginContractError, match="plugin catalog is invalid") as caught:
            PluginBinding.from_plan(candidate, "autonomy")
        assert "private marker" not in str(caught.value)
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None


@pytest.mark.parametrize("private_shape", ["duplicate_catalog", "unsorted_catalog", "duplicate_record_field"])
def test_from_plan_rejects_forged_frozendict_key_order(private_shape: str) -> None:
    plan = compiled_plan()
    raw = plan.plugins["autonomy"]
    if private_shape == "duplicate_catalog":
        plugins = _forged_frozendict((("autonomy", raw), ("autonomy", raw)))
        expected = "plugin catalog is invalid"
    elif private_shape == "unsorted_catalog":
        plugins = _forged_frozendict((("later", raw), ("autonomy", raw)))
        expected = "plugin catalog is invalid"
    else:
        raw_items = object.__getattribute__(raw, "_items")
        role_index = next(index for index, pair in enumerate(raw_items) if pair[0] == "role")
        duplicate_items = (
            *raw_items[: role_index + 1],
            raw_items[role_index],
            *raw_items[role_index + 1 :],
        )
        plugins = FrozenDict({"autonomy": _forged_frozendict(duplicate_items)})
        expected = "invalid compiled contract"

    with pytest.raises(PluginContractError, match=expected) as caught:
        PluginBinding.from_plan(replace(plan, plugins=plugins), "autonomy")

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "value",
    [
        _ForgedMroList(["mutable"]),
        _ForgedMroTuple(("custom",)),
        _ForgedMroDict({"mutable": []}),
        _ForgedMroMapping(),
    ],
)
def test_binding_rejects_mutable_or_custom_containers_with_forged_metaclass_mro(value: object) -> None:
    with pytest.raises(PluginContractError, match="config must be deeply immutable") as caught:
        PluginBinding(
            instance="autonomy",
            component=FrozenDict(
                {
                    "identity": "plugin://example/rulebased",
                    "manifest_sha256": "a" * 64,
                    "variant": "*",
                    "version": "1.0.0",
                }
            ),
            role="control_producer",
            requirements=FrozenDict(),
            bindings=FrozenDict(),
            access=FrozenDict(),
            session=FrozenDict(),
            config=FrozenDict({"value": value}),
        )
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize("invalid_key", ["invalid\x00key", "invalid\ud800key"])
def test_from_plan_rejects_nonportable_unselected_catalog_key(invalid_key: str) -> None:
    plan = compiled_plan()
    raw = plan.plugins["autonomy"]
    items = tuple(sorted((("autonomy", raw), (invalid_key, raw)), key=lambda pair: pair[0]))
    plugins = _forged_frozendict(items)

    with pytest.raises(PluginContractError, match="plugin catalog is invalid") as caught:
        PluginBinding.from_plan(replace(plan, plugins=plugins), "autonomy")

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_binding_rejects_split_frozendict_representations() -> None:
    for config in (FrozenDict({"safe": 1}), FrozenDict({"native": _NativeString("native")})):
        if "safe" in config:
            object.__setattr__(config, "_mapping", MappingProxyType({"native": _NativeString("native")}))
        else:
            object.__setattr__(config, "_items", (("safe", 1),))
        with pytest.raises(PluginContractError, match="config must be deeply immutable"):
            PluginBinding(
                instance="autonomy",
                component=FrozenDict(
                    {
                        "identity": "plugin://example/rulebased",
                        "manifest_sha256": "a" * 64,
                        "variant": "*",
                        "version": "1.0.0",
                    }
                ),
                role="control_producer",
                requirements=FrozenDict(),
                bindings=FrozenDict(),
                access=FrozenDict(),
                session=FrozenDict(),
                config=config,
            )


def test_binding_rejects_reentrant_source_change_between_admission_and_copy() -> None:
    proxy = _ReentrantItemsMapping(1)
    config = object.__new__(FrozenDict)
    object.__setattr__(config, "_items", (("value", proxy.safe_value),))
    object.__setattr__(config, "_mapping", MappingProxyType(proxy))
    object.__setattr__(config, "_hash", None)
    proxy.owner = config

    with pytest.raises(PluginContractError, match="config must be deeply immutable") as caught:
        PluginBinding(
            instance="autonomy",
            component=FrozenDict(
                {
                    "identity": "plugin://example/rulebased",
                    "manifest_sha256": "a" * 64,
                    "variant": "*",
                    "version": "1.0.0",
                }
            ),
            role="control_producer",
            requirements=FrozenDict(),
            bindings=FrozenDict(),
            access=FrozenDict(),
            session=FrozenDict(),
            config=config,
        )

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_artifact_projection_contains_malformed_component_catalog_failure() -> None:
    plan = compiled_artifact_plan()
    object.__setattr__(plan, "components", _ExplodingComponents())

    with pytest.raises(PluginContractError) as caught:
        PluginBinding.from_plan(plan, "autonomy")

    assert "private marker" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_nested_reentrant_source_change_is_rejected_from_the_captured_snapshot() -> None:
    proxy = _ReentrantItemsMapping(1)
    nested = object.__new__(FrozenDict)
    object.__setattr__(nested, "_items", (("value", proxy.safe_value),))
    object.__setattr__(nested, "_mapping", MappingProxyType(proxy))
    object.__setattr__(nested, "_hash", None)
    proxy.owner = nested

    with pytest.raises(PluginContractError, match="config must be deeply immutable") as caught:
        PluginBinding(
            instance="autonomy",
            component=FrozenDict(
                {
                    "identity": "plugin://example/rulebased",
                    "manifest_sha256": "a" * 64,
                    "variant": "*",
                    "version": "1.0.0",
                }
            ),
            role="control_producer",
            requirements=FrozenDict(),
            bindings=FrozenDict(),
            access=FrozenDict(),
            session=FrozenDict(),
            config=FrozenDict({"nested": nested}),
        )

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_unselected_catalog_key_uses_v7_per_key_budget_without_inspecting_value() -> None:
    plan = compiled_plan()
    other = _NeverInspectCatalogValue()
    items = tuple(sorted((("autonomy", plan.plugins["autonomy"]), ("x" * 1025, other))))
    plugins = _forged_frozendict(items)

    with pytest.raises(PluginContractError, match="plugin catalog is invalid") as caught:
        PluginBinding.from_plan(replace(plan, plugins=plugins), "autonomy")

    assert other.calls == []
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_all_catalog_keys_share_v7_aggregate_text_budget_without_inspecting_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = compiled_plan()
    other = _NeverInspectCatalogValue()
    plugins = _forged_frozendict((("autonomy", plan.plugins["autonomy"]), ("other", other)))
    monkeypatch.setattr(immutable_module, "MAX_PORTABLE_AGGREGATE_TEXT_BYTES", 12)

    with pytest.raises(PluginContractError, match="plugin catalog is invalid") as caught:
        PluginBinding.from_plan(replace(plan, plugins=plugins), "autonomy")

    assert other.calls == []
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_selected_nested_key_uses_v7_per_key_budget() -> None:
    plan = compiled_plan()
    raw = dict(plan.plugins["autonomy"])
    raw["config"] = _forged_frozendict((("x" * 1025, 1),))
    plugins = FrozenDict({"autonomy": FrozenDict(raw)})

    with pytest.raises(PluginContractError, match="compiled config block must be deeply immutable") as caught:
        PluginBinding.from_plan(replace(plan, plugins=plugins), "autonomy")

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_selected_mapping_uses_v7_aggregate_text_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    config = FrozenDict({"left": "x" * 128, "right": "y" * 128})
    monkeypatch.setattr(immutable_module, "MAX_PORTABLE_AGGREGATE_TEXT_BYTES", 200)

    with pytest.raises(PluginContractError, match="config must be deeply immutable") as caught:
        PluginBinding(
            instance="autonomy",
            component=FrozenDict(
                {
                    "identity": "plugin://example/rulebased",
                    "manifest_sha256": "a" * 64,
                    "variant": "*",
                    "version": "1.0.0",
                }
            ),
            role="control_producer",
            requirements=FrozenDict(),
            bindings=FrozenDict(),
            access=FrozenDict(),
            session=FrozenDict(),
            config=config,
        )

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_selected_mapping_uses_v7_per_string_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    config = FrozenDict({"value": "x" * 65})
    monkeypatch.setattr(immutable_module, "MAX_PORTABLE_STRING_BYTES", 64)

    with pytest.raises(PluginContractError, match="config must be deeply immutable") as caught:
        PluginBinding(
            instance="autonomy",
            component=FrozenDict(
                {
                    "identity": "plugin://example/rulebased",
                    "manifest_sha256": "a" * 64,
                    "variant": "*",
                    "version": "1.0.0",
                }
            ),
            role="control_producer",
            requirements=FrozenDict(),
            bindings=FrozenDict(),
            access=FrozenDict(),
            session=FrozenDict(),
            config=config,
        )

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_component_semantics_uses_v7_per_key_budget() -> None:
    plan = compiled_artifact_plan()
    component = plan.components[0]
    object.__setattr__(component, "semantics", _forged_frozendict((("x" * 1025, 1),)))

    with pytest.raises(PluginContractError, match="resolved component catalog is invalid") as caught:
        PluginBinding.from_plan(plan, "autonomy")

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_component_semantics_uses_one_v7_aggregate_text_budget() -> None:
    plan = compiled_artifact_plan()
    component = plan.components[0]
    plugin = component.semantics["plugin"]
    repeated = "x" * immutable_module.MAX_PORTABLE_STRING_BYTES
    object.__setattr__(
        component,
        "semantics",
        FrozenDict({"padding": (repeated,) * 17, "plugin": plugin}),
    )

    with pytest.raises(PluginContractError, match="resolved component catalog is invalid") as caught:
        PluginBinding.from_plan(plan, "autonomy")

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_component_semantics_inspection_failure_is_contained() -> None:
    plan = compiled_artifact_plan()
    component = plan.components[0]
    semantics = FrozenDict()
    object.__setattr__(semantics, "_mapping", MappingProxyType(_ExplodingMapping()))
    object.__setattr__(component, "semantics", semantics)

    with pytest.raises(PluginContractError, match="resolved component catalog is invalid") as caught:
        PluginBinding.from_plan(plan, "autonomy")

    assert "private marker" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize("shape", ("wrong-record-type", "invalid-record-sha", "missing-record-field"))
def test_component_resource_record_must_be_exact_and_complete(shape: str) -> None:
    plan = compiled_artifact_plan()
    component = plan.components[0]
    if shape == "wrong-record-type":
        resources: tuple[object, ...] = (object(),)
    else:
        resource = component.resources[0]
        if shape == "invalid-record-sha":
            object.__setattr__(resource, "sha256", "not-a-digest")
        else:
            object.__delattr__(resource, "local_path")
        resources = (resource,)
    object.__setattr__(component, "resources", resources)

    with pytest.raises(PluginContractError, match="resolved component catalog is invalid") as caught:
        PluginBinding.from_plan(plan, "autonomy")

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_binding_owned_snapshot_is_unchanged_when_source_storage_is_replaced() -> None:
    source = FrozenDict({"safe": 1})
    binding = PluginBinding(
        instance="autonomy",
        component=FrozenDict(
            {
                "identity": "plugin://example/rulebased",
                "manifest_sha256": "a" * 64,
                "variant": "*",
                "version": "1.0.0",
            }
        ),
        role="control_producer",
        requirements=FrozenDict(),
        bindings=FrozenDict(),
        access=FrozenDict(),
        session=FrozenDict(),
        config=source,
    )
    object.__setattr__(source, "_items", (("native", _NativeString("native")),))
    object.__setattr__(source, "_mapping", MappingProxyType({"native": _NativeString("native")}))

    assert binding.config is not source
    assert binding.config == FrozenDict({"safe": 1})
    assert tuple(binding.config) == ("safe",)


def test_binding_rejects_portable_limit_and_unicode_violations_without_recursion_leak() -> None:
    nested: FrozenDict = FrozenDict()
    for _ in range(130):
        nested = FrozenDict({"next": nested})

    for invalid in (nested, FrozenDict({"integer": 1 << 4096}), FrozenDict({"text": "bad\0value"})):
        with pytest.raises(PluginContractError, match="config must be deeply immutable") as caught:
            PluginBinding(
                instance="autonomy",
                component=FrozenDict(
                    {
                        "identity": "plugin://example/rulebased",
                        "manifest_sha256": "a" * 64,
                        "variant": "*",
                        "version": "1.0.0",
                    }
                ),
                role="control_producer",
                requirements=FrozenDict(),
                bindings=FrozenDict(),
                access=FrozenDict(),
                session=FrozenDict(),
                config=invalid,
            )
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None


def test_binding_rejects_mutable_component_metadata() -> None:
    plan = compiled_plan()
    raw = dict(plan.plugins["autonomy"])
    component = dict(raw["component"])
    component["variant"] = ["mutable"]
    raw["component"] = FrozenDict(component)
    malformed_plugins = FrozenDict({"autonomy": FrozenDict(raw)})

    with pytest.raises(PluginContractError, match="invalid compiled component identity"):
        PluginBinding.from_plan(replace(plan, plugins=malformed_plugins), "autonomy")


@pytest.mark.parametrize(
    "digest",
    (
        "a" * 63,
        "a" * 65,
        "A" * 64,
        "g" * 64,
        "+" + "a" * 63,
        chr(0xFF10) * 64,
    ),
)
def test_binding_rejects_noncanonical_manifest_digest(digest: str) -> None:
    plan = compiled_plan()
    raw = dict(plan.plugins["autonomy"])
    component = dict(raw["component"])
    component["manifest_sha256"] = digest
    raw["component"] = component
    malformed_plugins = freeze({"autonomy": raw})
    assert isinstance(malformed_plugins, FrozenDict)

    with pytest.raises(PluginContractError, match=r"lowercase \[0-9a-f\]\{64\}"):
        PluginBinding.from_plan(replace(plan, plugins=malformed_plugins), "autonomy")


def test_binding_accepts_exact_lowercase_manifest_digest() -> None:
    assert PluginBinding.from_plan(compiled_plan(), "autonomy").manifest_sha256 == "a" * 64


def test_binding_cannot_read_another_or_unknown_instance() -> None:
    plan = compiled_plan()
    with pytest.raises(PluginContractError, match="unknown plugin instance"):
        PluginBinding.from_plan(plan, "not-installed")


def test_registry_resolves_exact_locked_factory_and_creates_plugin() -> None:
    binding = PluginBinding.from_plan(compiled_plan(), "autonomy")
    registry = InstalledPluginRegistry()
    registered = registry.register(
        ExampleFactory(),
        provenance=factory_provenance(),
    )

    assert registry.identities == ("plugin://example/rulebased",)
    assert registry.resolve(binding) is registered
    assert isinstance(registered.create(binding), ExamplePlugin)


def test_registry_rejects_missing_duplicate_and_version_mismatch() -> None:
    binding = PluginBinding.from_plan(compiled_plan(), "autonomy")
    registry = InstalledPluginRegistry()
    with pytest.raises(PluginContractError, match="is not selected"):
        registry.resolve(binding)

    registry.register(
        ExampleFactory(version="2.0.0"),
        provenance=factory_provenance(
            distribution="first",
            distribution_version="2.0.0",
            entry_point="first",
        ),
    )
    with pytest.raises(PluginContractError, match=r"execution plan locked 1\.0\.0"):
        registry.resolve(binding)
    with pytest.raises(PluginContractError, match="published by both"):
        registry.register(
            ExampleFactory(),
            provenance=factory_provenance(distribution="second", entry_point="second"),
        )


def test_factory_cannot_create_a_different_plugin_identity() -> None:
    binding = PluginBinding.from_plan(compiled_plan(), "autonomy")
    registry = InstalledPluginRegistry()
    installed = registry.register(
        ExampleFactory("plugin://example/model"),
        provenance=factory_provenance(distribution="model", entry_point="model"),
    )
    with pytest.raises(PluginContractError, match="cannot create binding"):
        installed.create(binding)


@pytest.mark.parametrize(
    "name",
    (
        "observations",
        "control",
        "recording",
        "camera.rgb",
        "teleop-input",
        "asset_catalog",
        "runtime_events",
        "metrics/v1",
    ),
)
def test_service_catalog_accepts_capability_limited_extensible_names(name: str) -> None:
    service = ExampleService(f"fastsim.{name}/1")
    services = PluginServices({name: service})
    assert services.require(name) is service


def test_service_catalog_reports_missing_capability_without_exposing_internals() -> None:
    services = PluginServices({"observations": ExampleService("fastsim.observations/1")})
    with pytest.raises(PluginServiceUnavailableError, match="unavailable") as known:
        services.require("control")
    assert isinstance(known.value, PluginContractError)
    assert known.value.code == "SERVICE_ACCESS_DENIED"
    assert known.value.service_id == "fastsim.control@1"
    assert known.value.run_id is None
    assert known.value.generation is None

    with pytest.raises(PluginServiceUnavailableError) as unknown:
        services.require("future.capability")
    assert unknown.value.code == "SERVICE_ACCESS_DENIED"
    assert unknown.value.service_id == "fastsim.plugin-services@1"
    assert unknown.value.requested_service == "future.capability"


def test_known_grantable_service_keys_are_the_exact_r2_set() -> None:
    expected = (
        "artifact.read",
        "checkpoint",
        "control",
        "control.audit",
        "control.targets",
        "event.publish",
        "event.subscribe",
        "fluid.audit",
        "fluid.emitters",
        "fluid.replay",
        "frame.query",
        "media",
        "observations",
        "physics.pause",
        "planning.capture",
        "render.state.apply",
        "render.state.capture",
        "run.info",
        "run.lifecycle",
        "run.manifest",
        "run.output",
        "scenario.read",
        "scene.command",
            "scene.geometry",
            "scene.query",
            "visualization",
        )
    assert tuple(sorted(spi_module._PUBLIC_SERVICE_IDS)) == expected
    assert tuple(sorted(PLUGIN_PUBLIC_SERVICE_KEYS)) == expected


@pytest.mark.parametrize(
    ("requested_service", "service_id"),
    (
        ("artifact.read", "fastsim.artifact.read@1"),
        ("control", "fastsim.control@1"),
        ("control.targets", "fastsim.control.targets@1"),
        ("event.publish", "fastsim.event.publish@1"),
        ("fluid.audit", "fastsim.fluid.audit@1"),
        ("fluid.replay", "fastsim.fluid.replay@1"),
        ("observations", "fastsim.observations@1"),
        ("physics.pause", "fastsim.physics.pause@1"),
        ("planning.capture", "fastsim.planning.capture@1"),
        ("run.info", "fastsim.run.info@1"),
        ("scenario.read", "fastsim.scenario.read@1"),
        ("scene.command", "fastsim.scene.command@1"),
    ),
)
def test_all_known_denied_services_raise_exact_portable_errors(
    requested_service: str,
    service_id: str,
) -> None:
    with pytest.raises(PluginServiceUnavailableError) as caught:
        PluginServices().require(requested_service)

    error = caught.value
    expected_message = f"plugin service {requested_service!r} is unavailable; available: <none>"
    assert type(error) is PluginServiceUnavailableError
    assert type(error.code) is str
    assert error.code == "SERVICE_ACCESS_DENIED"
    assert type(error.message) is str
    assert error.message == expected_message
    assert type(error.service_id) is str
    assert error.service_id == service_id
    assert error.run_id is None
    assert error.generation is None
    assert type(error.requested_service) is str
    assert error.requested_service == requested_service
    assert error.args == (expected_message,)
    assert error.__cause__ is None
    assert error.__context__ is None


@pytest.mark.parametrize(
    ("requested_service", "canonical"),
    (
        ("future.capability", "future.capability"),
        ("", "<invalid>"),
        (" observations", "<invalid>"),
        ("123control", "<invalid>"),
        ("x" * 257, "<invalid>"),
        (None, "<invalid>"),
        (17, "<invalid>"),
        (("control",), "<invalid>"),
        (["control"], "<invalid>"),
        ({"control": True}, "<invalid>"),
    ),
)
def test_unknown_invalid_and_unhashable_service_keys_raise_portable_errors(
    requested_service: object,
    canonical: str,
) -> None:
    with pytest.raises(PluginServiceUnavailableError) as caught:
        PluginServices().require(requested_service)  # type: ignore[arg-type]

    error = caught.value
    expected_message = f"plugin service {canonical!r} is unavailable; available: <none>"
    assert type(error) is PluginServiceUnavailableError
    assert error.code == "SERVICE_ACCESS_DENIED"
    assert type(error.code) is str
    assert error.message == expected_message
    assert type(error.message) is str
    assert error.service_id == "fastsim.plugin-services@1"
    assert type(error.service_id) is str
    assert error.run_id is None
    assert error.generation is None
    assert error.requested_service == canonical
    assert type(error.requested_service) is str
    assert error.args == (expected_message,)
    assert error.__cause__ is None
    assert error.__context__ is None


def test_hostile_non_string_service_key_is_invalid_without_running_caller_hooks() -> None:
    requested_service = _HostileServiceKey()

    with pytest.raises(PluginServiceUnavailableError) as caught:
        PluginServices().require(requested_service)  # type: ignore[arg-type]

    error = caught.value
    assert requested_service.calls == []
    assert error.requested_service == "<invalid>"
    assert error.service_id == "fastsim.plugin-services@1"
    assert error.message == "plugin service '<invalid>' is unavailable; available: <none>"
    assert error.__cause__ is None
    assert error.__context__ is None


def test_hostile_string_subclass_is_detached_before_successful_lookup() -> None:
    sentinel = _NativeSentinel()
    requested_service = _HostileServiceName("control", sentinel)
    service = ExampleService("fastsim.control@1")

    assert PluginServices({"control": service}).require(requested_service) is service
    assert requested_service.calls == []


def _capture_detached_denial() -> tuple[PluginServiceUnavailableError, weakref.ReferenceType[_NativeSentinel]]:
    sentinel: _NativeSentinel | None = _NativeSentinel()
    reference = weakref.ref(sentinel)
    requested_service: _HostileServiceName | None = _HostileServiceName("control", sentinel)
    try:
        PluginServices().require(requested_service)  # type: ignore[arg-type]
    except PluginServiceUnavailableError as error:
        assert requested_service.calls == []
        requested_service = None
        sentinel = None
        error.__traceback__ = None
        return error, reference
    raise AssertionError("the empty service catalog must deny control")


def test_denied_string_subclass_does_not_retain_caller_or_lookup_traceback() -> None:
    error, reference = _capture_detached_denial()
    gc.collect()

    assert reference() is None
    assert type(error.requested_service) is str
    assert error.requested_service == "control"
    assert error.code == "SERVICE_ACCESS_DENIED"
    assert error.service_id == "fastsim.control@1"
    assert error.message == "plugin service 'control' is unavailable; available: <none>"
    assert error.__traceback__ is None
    assert error.__cause__ is None
    assert error.__context__ is None


@pytest.mark.parametrize(
    ("service_key", "service_id"),
    (
        (FRAME_QUERY_SERVICE_KEY, FRAME_QUERY_SERVICE_ID),
        (SCENE_GEOMETRY_SERVICE_KEY, SCENE_GEOMETRY_SERVICE_ID),
        (SCENE_QUERY_SERVICE_KEY, SCENE_QUERY_SERVICE_ID),
    ),
)
def test_denied_planning_services_report_exact_public_id(
    service_key: str,
    service_id: str,
) -> None:
    with pytest.raises(PluginServiceUnavailableError) as denied:
        PluginServices().require(service_key)

    assert denied.value.service_id == service_id
    assert denied.value.requested_service == service_key
    assert denied.value.code == "SERVICE_ACCESS_DENIED"
    assert denied.value.__cause__ is None
    assert denied.value.__context__ is None


@pytest.mark.parametrize(
    "forbidden",
    (
        "backend",
        "Backend",
        "BACKEND",
        "world",
        "control_session",
        "observation-provider",
        "authority",
        "safe.authority.proxy",
        "native_handle",
        "native-handle",
        "native/handle",
        "NativeHandle",
        "nativehandle",
        "runtime_backend",
        "runtime-backend",
        "runtime.backend",
        "runtime/backend",
        "runtime:backend",
        "RuntimeBackend",
        "runtimebackend",
        "submit_authority",
        "submit-authority",
        "submitAuthority",
        "SUBMIT_AUTHORITY",
        "submitauthority",
        "back_end",
        "auth_ority",
    ),
)
def test_service_catalog_rejects_privileged_names_across_case_and_separators(forbidden: str) -> None:
    with pytest.raises(PluginContractError, match="privileged or backend-affine"):
        PluginServices({forbidden: ExampleService("forbidden")})


@pytest.mark.parametrize(
    "invalid",
    (
        " observations",
        "observations ",
        "observation service",
        "observations..rgb",
        "observations//rgb",
        "_control",
        "control_",
        "123control",
        "contr" + chr(0x03BF) + "l",
    ),
)
def test_service_catalog_rejects_ambiguous_or_non_ascii_names(invalid: str) -> None:
    with pytest.raises(PluginContractError, match="stable ASCII identifiers"):
        PluginServices({invalid: ExampleService("invalid")})


def test_factory_descriptor_rejects_incompatible_api() -> None:
    assert PLUGIN_API_VERSION == "fastsim-plugin-runtime/1"
    with pytest.raises(PluginContractError, match="factory API"):
        PluginFactoryDescriptor(
            "plugin://example/rulebased",
            "1.0.0",
            api_version="fastsim-plugin-runtime/99",
        )
