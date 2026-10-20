from __future__ import annotations

import copy

import pytest

import fastsim.application.services as service_broker_module
from fastsim.config import dump_config, load_config_text, write_config_file
from fastsim.config.plugin_contract import PLUGIN_PUBLIC_SERVICE_KEYS
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import content_digest, thaw
from fastsim.plugins import PLUGIN_PUBLIC_SERVICE_KEYS as SPI_PUBLIC_SERVICE_KEYS


def _codes(error: ConfigCompileError) -> set[str]:
    return {diagnostic.code for diagnostic in error.diagnostics}


def _register_actor(component_world, identity: str, kind: str, groups: tuple[str, ...]) -> None:
    component_world.register(
        identity,
        kind,
        semantics={"groups": {group: [] for group in groups}, "joints": []},
    )


def _register_plugin(
    component_world,
    *,
    identity: str = "plugin://example/dynamic",
    role: str = "control_producer",
    required: tuple[str, ...] = ("control", "control.targets", "scenario.read"),
    optional: tuple[str, ...] = ("frame.query", "scene.geometry", "scene.query"),
    kinds: tuple[str, ...] = ("articulation", "robot"),
    scenario_input: bool = True,
) -> None:
    semantics: dict = {
        "bindings": {
            "allowed_entity_kinds": list(kinds),
            "implicit": "scenario_aliases",
            "mode": "dynamic",
        },
        "role": role,
        "services": {"optional": list(optional), "required": list(required)},
    }
    if scenario_input:
        semantics["scenario_inputs"] = {"scene": "required"}
    capabilities: list[str] = []
    if role == "control_producer":
        capabilities.append("plugin.control_producer")
        semantics["control"] = {"target_discovery": "bound_entities"}
    component_world.register(
        identity,
        "plugin",
        capabilities=capabilities,
        semantics={"plugin": semantics},
    )


def _run(scene: dict, plugin: dict | None = None) -> dict:
    result = {
        "backend": "mujoco",
        "name": "plugin-v2",
        "scenario": {"scene": scene},
        "schema": "fastsim/2",
    }
    if plugin is not None:
        result["plugins"] = {"dynamic": plugin}
    return result


def test_component_v1_plugin_is_explicitly_rejected(component_world) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            "plugin://example/legacy",
            "plugin",
            schema="fastsim-component/1",
        )
    assert _codes(caught.value) == {"PLUGIN_COMPONENT_SCHEMA_V2_REQUIRED"}


def test_config_public_service_catalog_is_the_exact_v2_product_target() -> None:
    expected = frozenset(
        {
            "artifact.read",
            "control",
            "control.audit",
                "control.targets",
                "checkpoint",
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
            "scene.geometry",
            "scene.command",
            "scene.query",
            "visualization",
        }
    )
    assert expected == PLUGIN_PUBLIC_SERVICE_KEYS
    assert expected == SPI_PUBLIC_SERVICE_KEYS
    assert expected == service_broker_module._SUPPORTED_EXPLICIT_SERVICES


def test_complete_documented_v2_manifest_compiles_without_legacy_fields(component_world) -> None:
    _register_actor(component_world, "robot://example/alpha", "robot", ("arm", "gripper"))
    component_world.register(
        "plugin://example/rulebased",
        "plugin",
        capabilities=["plugin.control_producer"],
        defaults={
            "planner": {"provider": "external", "retry_count": 2, "timeout_s": 5.0},
            "worker": {"queue_capacity": 8},
        },
        semantics={
            "plugin": {
                "bindings": {
                    "allowed_entity_kinds": ["articulation", "robot"],
                    "implicit": "scenario_aliases",
                    "mode": "dynamic",
                },
                "control": {"target_discovery": "bound_entities"},
                "role": "control_producer",
                "runtime": {
                    "api_version": "fastsim-plugin-runtime/1",
                    "distribution": "example-rulebased-plugin",
                    "distribution_version": "1.0.0",
                    "entry_point": "example.rulebased",
                    "value": "example_rulebased.factory:plugin_factory",
                },
                "scenario_inputs": {
                    "behavior": "required",
                    "evaluation": "none",
                    "scene": "required",
                },
                "services": {
                    "optional": ["event.publish", "observations"],
                    "required": [
                        "control",
                        "control.targets",
                        "frame.query",
                        "scenario.read",
                        "scene.geometry",
                        "scene.query",
                    ],
                },
                "session": {
                    "defaults": {
                        "freshness": {"max_observation_age_sim_s": 0.25},
                        "heartbeat": {"timeout_s": 2.0},
                        "lease": {"timeout_s": 5.0},
                    }
                },
            }
        },
        config_schema={
            "type": "object",
            "properties": {
                "planner": {
                    "type": "object",
                    "properties": {
                        "provider": {"type": "string"},
                        "timeout_s": {
                            "type": "number",
                            "exclusiveMinimum": 0.0,
                            "maximum": 300.0,
                        },
                        "retry_count": {"type": "integer", "minimum": 0, "maximum": 100},
                    },
                    "required": ["provider", "timeout_s", "retry_count"],
                    "additionalProperties": False,
                },
                "worker": {
                    "type": "object",
                    "properties": {"queue_capacity": {"type": "integer", "minimum": 1, "maximum": 1024}},
                    "required": ["queue_capacity"],
                    "additionalProperties": False,
                },
            },
            "required": ["planner", "worker"],
            "additionalProperties": False,
        },
        variants={"*": {}},
    )

    compiled = component_world.compiler().compile_mapping(
        {
            "backend": "mujoco",
            "name": "documented-rulebased",
            "plugins": {"rulebased": {"use": "plugin://example/rulebased"}},
            "scenario": {
                "behavior": {"program": "inspect"},
                "scene": {"robots": {"alpha": {"use": "robot://example/alpha"}}},
            },
            "schema": "fastsim/2",
        }
    )
    plugin = thaw(compiled.effective)["plugins"]["rulebased"]
    assert plugin["bindings"] == {"alpha": "robots.alpha"}
    assert plugin["config"] == {
        "planner": {"provider": "external", "retry_count": 2, "timeout_s": 5.0},
        "worker": {"queue_capacity": 8},
    }
    assert plugin["access"]["services"] == [
        "control",
        "control.targets",
        "event.publish",
        "frame.query",
        "scenario.read",
        "scene.geometry",
        "scene.query",
    ]


def test_omitted_access_and_exact_all_have_identical_lock_and_digest(component_world) -> None:
    _register_actor(component_world, "robot://example/alpha", "robot", ("arm", "gripper"))
    _register_actor(component_world, "articulation://example/door", "articulation", ("hinge",))
    _register_plugin(component_world)
    run = _run(
        {
            "articulations": {"door": {"use": "articulation://example/door"}},
            "robots": {"alpha": {"use": "robot://example/alpha"}},
        },
        {"use": "plugin://example/dynamic"},
    )

    omitted = component_world.compiler().compile_mapping(run)
    explicit = copy.deepcopy(run)
    explicit["plugins"]["dynamic"]["access"] = "all"
    expanded = component_world.compiler().compile_mapping(explicit)

    assert omitted.effective == expanded.effective
    assert omitted.execution_plan.provenance == expanded.execution_plan.provenance
    assert omitted.execution_plan.authoring_sha256 == expanded.execution_plan.authoring_sha256
    assert omitted.execution_plan.digest == expanded.execution_plan.digest
    assert omitted.execution_plan.to_dict(portable=True) == expanded.execution_plan.to_dict(portable=True)
    assert omitted.lock_dict() == expanded.lock_dict()
    plugin = thaw(omitted.effective)["plugins"]["dynamic"]
    assert plugin["bindings"] == {"alpha": "robots.alpha", "door": "articulations.door"}
    assert plugin["access"] == {
        "control": {"alpha": ["arm", "gripper"], "door": ["hinge"]},
        "observe": [],
        "services": [
            "control",
            "control.targets",
            "frame.query",
            "scenario.read",
            "scene.geometry",
            "scene.query",
        ],
    }


@pytest.mark.parametrize("count", [0, 1, 3])
def test_implicit_binding_cardinality_is_unbounded_and_sorted(component_world, count: int) -> None:
    for index in range(count):
        _register_actor(component_world, f"articulation://example/a{index}", "articulation", ("shared",))
    _register_plugin(
        component_world,
        role="extension",
        required=("scenario.read",),
        optional=("scene.query",),
    )
    scene = {
        "articulations": {
            f"actor{index}": {"use": f"articulation://example/a{index}"} for index in reversed(range(count))
        }
    }
    compiled = component_world.compiler().compile_mapping(_run(scene, {"use": "plugin://example/dynamic"}))
    assert thaw(compiled.effective)["plugins"]["dynamic"]["bindings"] == {
        f"actor{index}": f"articulations.actor{index}" for index in range(count)
    }


def test_explicit_bindings_rename_restrict_and_allow_one_entity_in_multiple_roles(component_world) -> None:
    _register_actor(component_world, "robot://example/alpha", "robot", ("shared",))
    _register_actor(component_world, "articulation://example/beta", "articulation", ("shared",))
    _register_plugin(component_world)
    run = _run(
        {
            "articulations": {"beta": {"use": "articulation://example/beta"}},
            "robots": {"alpha": {"use": "robot://example/alpha"}},
        },
        {
            "bindings": {"primary": "alpha", "secondary": "alpha"},
            "use": "plugin://example/dynamic",
        },
    )
    plugin = thaw(component_world.compiler().compile_mapping(run).effective)["plugins"]["dynamic"]
    assert plugin["bindings"] == {"primary": "robots.alpha", "secondary": "robots.alpha"}
    assert plugin["access"]["control"] == {"primary": ["shared"], "secondary": ["shared"]}


def test_two_bound_entities_keep_same_named_groups_scoped_by_role(component_world) -> None:
    _register_actor(component_world, "robot://example/alpha", "robot", ("shared",))
    _register_actor(component_world, "articulation://example/beta", "articulation", ("shared",))
    _register_plugin(component_world)
    plugin = thaw(
        component_world.compiler()
        .compile_mapping(
            _run(
                {
                    "articulations": {"beta": {"use": "articulation://example/beta"}},
                    "robots": {"alpha": {"use": "robot://example/alpha"}},
                },
                {"use": "plugin://example/dynamic"},
            )
        )
        .effective
    )["plugins"]["dynamic"]
    assert plugin["access"]["control"] == {"alpha": ["shared"], "beta": ["shared"]}


def test_scenario_alias_collision_fails_before_implicit_binding(component_world) -> None:
    _register_actor(component_world, "robot://example/alpha", "robot", ("arm",))
    _register_actor(component_world, "articulation://example/beta", "articulation", ("hinge",))
    _register_plugin(component_world)
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(
            _run(
                {
                    "articulations": {"actor": {"use": "articulation://example/beta"}},
                    "robots": {"actor": {"use": "robot://example/alpha"}},
                },
                {"use": "plugin://example/dynamic"},
            )
        )
    assert "DUPLICATE_ENTITY_NAME" in _codes(caught.value)


def test_binding_kind_is_checked_at_manifest_and_run_boundaries(component_world) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        _register_plugin(component_world, kinds=("object",))
    assert "INVALID_PLUGIN_BINDING_ENTITY_KIND" in _codes(caught.value)

    component_world.register("object://example/cube", "object")
    _register_plugin(component_world)
    run = _run(
        {"objects": {"cube": {"use": "object://example/cube"}}},
        {"bindings": {"actor": "cube"}, "use": "plugin://example/dynamic"},
    )
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)
    assert "PLUGIN_BINDING_KIND_MISMATCH" in _codes(caught.value)


def test_required_service_is_fail_fast_and_optional_absence_is_not_a_grant(component_world) -> None:
    _register_plugin(
        component_world,
        role="extension",
        required=("artifact.read", "scenario.read"),
        optional=("scene.query",),
    )
    run = _run({}, {"use": "plugin://example/dynamic"})
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)
    assert "PLUGIN_REQUIRED_SERVICE_UNAVAILABLE" in _codes(caught.value)
    assert any(item.actual == "artifact.read" for item in caught.value.diagnostics)


def test_checkpoint_service_is_available_to_plugin_contracts(component_world) -> None:
    _register_plugin(
        component_world,
        role="extension",
        required=("checkpoint",),
        optional=(),
        scenario_input=False,
    )

    compiled = component_world.compiler().compile_mapping(
        _run({}, {"use": "plugin://example/dynamic"})
    )

    plugin = thaw(compiled.effective)["plugins"]["dynamic"]
    assert plugin["requirements"]["services"] == ["checkpoint"]
    assert plugin["access"]["services"] == ["checkpoint"]


def test_fluid_audit_and_replay_services_are_available_only_with_an_enabled_fluid(component_world) -> None:
    component_world.register("fluid://water", "fluid")
    _register_actor(component_world, "robot://example/alpha", "robot", ("arm",))
    _register_plugin(
        component_world,
        identity="plugin://example/fluid-record",
        role="data_consumer",
        required=("fluid.audit",),
        optional=(),
        scenario_input=False,
    )
    _register_plugin(
        component_world,
        identity="plugin://example/fluid-replay",
        role="control_producer",
        required=("control", "control.targets", "fluid.replay"),
        optional=(),
        scenario_input=False,
    )
    record_plugin = {
        "access": {
            "control": {},
            "observe": [],
            "services": ["fluid.audit"],
        },
        "use": "plugin://example/fluid-record",
    }
    replay_plugin = {
        "access": {
            "control": {"alpha": ["arm"]},
            "observe": [],
            "services": ["control", "control.targets", "fluid.replay"],
        },
        "use": "plugin://example/fluid-replay",
    }
    fluid_scene = {"fluids": {"water": {"use": "fluid://water"}}}
    replay_scene = {
        **fluid_scene,
        "robots": {"alpha": {"use": "robot://example/alpha"}},
    }
    record_compiled = component_world.compiler().compile_mapping(_run(fluid_scene, record_plugin))
    replay_compiled = component_world.compiler().compile_mapping(_run(replay_scene, replay_plugin))
    assert thaw(record_compiled.effective)["plugins"]["dynamic"]["access"]["services"] == ["fluid.audit"]
    assert thaw(replay_compiled.effective)["plugins"]["dynamic"]["access"]["services"] == [
        "control",
        "control.targets",
        "fluid.replay",
    ]

    for scene, plugin, expected_service in (
        ({}, record_plugin, "fluid.audit"),
        ({"robots": replay_scene["robots"]}, replay_plugin, "fluid.replay"),
    ):
        with pytest.raises(ConfigCompileError) as caught:
            component_world.compiler().compile_mapping(_run(scene, plugin))
        assert "PLUGIN_REQUIRED_SERVICE_UNAVAILABLE" in _codes(caught.value)
        assert {
            item.actual
            for item in caught.value.diagnostics
            if item.code == "PLUGIN_REQUIRED_SERVICE_UNAVAILABLE"
        } == {expected_service}


def test_mapping_is_an_exact_restriction_and_overreach_is_rejected(component_world) -> None:
    _register_actor(component_world, "robot://example/alpha", "robot", ("arm", "gripper"))
    _register_plugin(component_world)
    base = _run(
        {"robots": {"alpha": {"use": "robot://example/alpha"}}},
        {
            "access": {
                "control": {"alpha": ["arm"]},
                "services": ["control", "control.targets", "scenario.read"],
                "observe": [],
            },
            "use": "plugin://example/dynamic",
        },
    )
    plugin = thaw(component_world.compiler().compile_mapping(base).effective)["plugins"]["dynamic"]
    assert plugin["access"] == {
        "control": {"alpha": ["arm"]},
        "observe": [],
        "services": ["control", "control.targets", "scenario.read"],
    }

    _register_plugin(
        component_world,
        identity="plugin://example/empty",
        role="extension",
        required=(),
        optional=("scene.query",),
        scenario_input=False,
    )
    empty = _run({}, {"access": {}, "use": "plugin://example/empty"})
    assert thaw(component_world.compiler().compile_mapping(empty).effective)["plugins"]["dynamic"]["access"] == {
        "control": {},
        "observe": [],
        "services": [],
    }

    overreach = copy.deepcopy(base)
    overreach["plugins"]["dynamic"]["access"]["control"]["alpha"] = ["native_handle"]
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(overreach)
    assert "PLUGIN_ACCESS_EXCEEDS_AVAILABLE_UNIVERSE" in _codes(caught.value)

    undeclared_service = copy.deepcopy(base)
    undeclared_service["plugins"]["dynamic"]["access"]["services"].append("event.publish")
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(undeclared_service)
    assert "PLUGIN_ACCESS_EXCEEDS_AVAILABLE_UNIVERSE" in _codes(caught.value)


def test_deployment_ceiling_intersects_all_and_cannot_name_unknown_targets(component_world) -> None:
    _register_actor(component_world, "robot://example/alpha", "robot", ("arm", "gripper"))
    _register_plugin(component_world)
    run = _run(
        {"robots": {"alpha": {"use": "robot://example/alpha"}}},
        {"access": "all", "use": "plugin://example/dynamic"},
    )
    compiler = component_world.compiler(
        plugin_access_limits={
            "plugin://example/dynamic": {
                "control": {"alpha": ["arm"]},
                "observe": [],
                "services": ["control", "control.targets", "scenario.read"],
            }
        }
    )
    access = thaw(compiler.compile_mapping(run).effective)["plugins"]["dynamic"]["access"]
    assert access == {
        "control": {"alpha": ["arm"]},
        "observe": [],
        "services": ["control", "control.targets", "scenario.read"],
    }

    invalid_ceiling = {
        "plugin://example/dynamic": {
            "control": {"alpha": ["native_handle"], "missing": ["arm"]},
            "observe": ["camera.private"],
            "services": ["artifact.read"],
        }
    }
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler(plugin_access_limits=invalid_ceiling).compile_mapping(run)
    assert {
        "PLUGIN_ACCESS_LIMIT_UNKNOWN_CONTROL_GROUP",
        "PLUGIN_ACCESS_LIMIT_UNKNOWN_CONTROL_ROLE",
        "PLUGIN_ACCESS_LIMIT_UNKNOWN_OBSERVATION",
        "PLUGIN_ACCESS_LIMIT_UNKNOWN_SERVICE",
    } <= _codes(caught.value)


def test_yaml_json_toml_equivalent_v2_authoring_has_identical_lock(component_world) -> None:
    _register_actor(component_world, "robot://example/alpha", "robot", ("arm",))
    _register_plugin(component_world)
    run = _run(
        {"robots": {"alpha": {"use": "robot://example/alpha"}}},
        {"access": "all", "use": "plugin://example/dynamic"},
    )
    locks = []
    for config_format in ("yaml", "json", "toml"):
        encoded = dump_config(run, config_format=config_format)
        parsed = load_config_text(encoded, config_format=config_format, source="equivalent.run")
        locks.append(component_world.compiler().compile_mapping(parsed.data, source="equivalent.run").lock_dict())
    assert locks[0] == locks[1] == locks[2]


@pytest.mark.parametrize("config_format", ("yaml", "json", "toml"))
@pytest.mark.parametrize("binding_mode", ("inferred", "explicit"))
def test_dynamic_multi_actor_bindings_roundtrip_through_lock(
    component_world,
    tmp_path,
    config_format: str,
    binding_mode: str,
) -> None:
    _register_actor(component_world, "robot://example/alpha", "robot", ("arm", "gripper"))
    _register_actor(component_world, "robot://example/beta", "robot", ("left_arm", "right_arm"))
    _register_actor(component_world, "articulation://example/door", "articulation", ("hinge",))
    _register_plugin(component_world)
    plugin = {"use": "plugin://example/dynamic"}
    expected_bindings = {
        "alpha": "robots.alpha",
        "beta": "robots.beta",
        "door": "articulations.door",
    }
    if binding_mode == "explicit":
        plugin["bindings"] = {"fixture": "door", "primary": "alpha", "secondary": "beta"}
        expected_bindings = {
            "fixture": "articulations.door",
            "primary": "robots.alpha",
            "secondary": "robots.beta",
        }
    run = _run(
        {
            "articulations": {"door": {"use": "articulation://example/door"}},
            "robots": {
                "alpha": {"use": "robot://example/alpha"},
                "beta": {"use": "robot://example/beta"},
            },
        },
        plugin,
    )
    run_path = write_config_file(tmp_path / f"run.{config_format}", run)
    compiler = component_world.compiler()
    compiled = compiler.compile_file(run_path)

    assert thaw(compiled.execution_plan.plugins)["dynamic"]["bindings"] == expected_bindings
    for role, entity in expected_bindings.items():
        origin = thaw(compiled.execution_plan.provenance)[f"plugins.dynamic.bindings.{role}"]
        if binding_mode == "inferred":
            assert origin == {
                "component": "plugin://example/dynamic",
                "kind": "derived",
                "source": "scenario_aliases",
                "value": entity,
            }
        else:
            assert origin == {
                "authoring_path": f"plugins.dynamic.bindings.{role}",
                "kind": "authoring",
                "source": compiled.source,
            }

    lock_path = compiled.write_lock(tmp_path / f"run-{binding_mode}-{config_format}.lock.yaml")
    verification = compiler.verify_lock(lock_path)
    assert verification.valid, verification.problems
    locked = compiler.compile_locked(run_path, lock_path)
    assert locked.execution_plan.to_dict(portable=True) == compiled.execution_plan.to_dict(portable=True)


@pytest.mark.parametrize(
    ("field", "value", "problem_fragment"),
    (
        ("source", "control_binding_inference", "locked inferred Plugin binding"),
        ("value", "robots.beta", "locked inferred Plugin binding"),
        ("component", "plugin://example/forged", "canonical component metadata"),
        ("fabricated", True, "unexpected origin field 'fabricated'"),
    ),
)
def test_rehashed_lock_rejects_inferred_binding_provenance_tamper(
    component_world,
    tmp_path,
    field: str,
    value: object,
    problem_fragment: str,
) -> None:
    _register_actor(component_world, "robot://example/alpha", "robot", ("arm",))
    _register_actor(component_world, "robot://example/beta", "robot", ("arm",))
    _register_plugin(component_world)
    run_path = write_config_file(
        tmp_path / "run.yaml",
        _run(
            {
                "robots": {
                    "alpha": {"use": "robot://example/alpha"},
                    "beta": {"use": "robot://example/beta"},
                }
            },
            {"use": "plugin://example/dynamic"},
        ),
    )
    compiler = component_world.compiler()
    lock = compiler.compile_file(run_path).lock_dict()
    lock["plan"]["provenance"]["plugins.dynamic.bindings.alpha"][field] = value
    plan_without_digest = copy.deepcopy(lock["plan"])
    plan_without_digest.pop("digest")
    lock["plan"]["digest"] = content_digest(plan_without_digest)
    lock["lock_digest"] = content_digest({"plan": lock["plan"], "resource_locations": lock["resource_locations"]})
    lock_path = write_config_file(tmp_path / f"tampered-{field}.lock.yaml", lock)

    verification = compiler.verify_lock(lock_path)

    assert not verification.valid
    assert any(problem_fragment in problem for problem in verification.problems)


def test_observe_all_discovers_but_does_not_author_subscription_semantics(component_world) -> None:
    component_world.register(
        "sensor://example/camera",
        "sensor",
        semantics={
            "channels": {
                "depth": {"dtype": "float32", "frame": "camera", "shape": [4, 4], "unit": "m"},
                "rgb": {"dtype": "uint8", "frame": "camera", "shape": [4, 4, 3], "unit": "1"},
            },
            "frames": ["camera"],
        },
    )
    _register_plugin(
        component_world,
        role="extension",
        required=("scenario.read",),
        optional=("observations",),
    )
    run = _run(
        {"sensors": {"camera": {"use": "sensor://example/camera"}}},
        {"use": "plugin://example/dynamic"},
    )
    plugin = thaw(component_world.compiler().compile_mapping(run).effective)["plugins"]["dynamic"]
    assert plugin["access"]["observe"] == ["camera.depth", "camera.rgb"]
    assert plugin["access"]["services"] == ["observations", "scenario.read"]
    assert "subscriptions" not in plugin and "annotation" not in plugin


def test_v2_rejects_legacy_manifest_fields_and_unknown_services(component_world) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            "plugin://example/legacy-semantics",
            "plugin",
            semantics={
                "plugin": {
                    "access": {"allowed": {}},
                    "services": {"optional": ["private.semantic"], "required": []},
                }
            },
        )
    assert {
        "PLUGIN_SERVICE_UNSUPPORTED",
        "UNKNOWN_PLUGIN_SEMANTIC_FIELD",
    } <= _codes(caught.value)


def test_unknown_optional_service_is_rejected_at_manifest_boundary(component_world) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        _register_plugin(
            component_world,
            role="extension",
            required=("scenario.read",),
            optional=("private.native",),
        )
    assert "PLUGIN_SERVICE_UNSUPPORTED" in _codes(caught.value)
