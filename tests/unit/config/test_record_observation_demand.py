from __future__ import annotations

import copy

import pytest

from fastsim.config import write_config_file
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import CompiledObservationDemand, content_digest, thaw


def _codes(error: ConfigCompileError) -> set[str]:
    return {diagnostic.code for diagnostic in error.diagnostics}


def _register_camera(component_world) -> None:
    component_world.register(
        "sensor://example/overview",
        "sensor",
        semantics={
            "channels": {
                "camera.extrinsics.quaternion_xyzw": {
                    "dtype": "float64",
                    "frame": "world",
                    "schema": "sensor.camera.extrinsics-quaternion-xyzw@1",
                    "shape": [4],
                    "unit": "1",
                },
                "camera.extrinsics.translation": {
                    "dtype": "float64",
                    "frame": "world",
                    "schema": "sensor.camera.extrinsics-translation@1",
                    "shape": [3],
                    "unit": "m",
                },
                "camera.intrinsics": {
                    "dtype": "float64",
                    "frame": "sensor",
                    "schema": "sensor.camera.intrinsics@1",
                    "shape": [3, 3],
                    "unit": "pixel",
                },
                "camera.rgb": {
                    "dtype": "uint8",
                    "frame": "sensor",
                    "media": True,
                    "schema": "sensor.camera.rgb@1",
                    "shape": [720, 1280, 3],
                    "unit": "pixel",
                },
                "state.temperature": {
                    "dtype": "float64",
                    "frame": "none",
                    "schema": "sensor.temperature@1",
                    "shape": [1],
                    "unit": "1",
                },
            }
        },
    )


def _register_record(component_world) -> None:
    component_world.register(
        "plugin://fastsim/record",
        "plugin",
        defaults={
            "streams": {
                "cameras": {},
                "geometry": {"enabled": False},
                "observations": {"include": {}, "mode": "none"},
                "render_state": {"enabled": False},
            }
        },
        semantics={
            "plugin": {
                "bindings": {
                    "allowed_entity_kinds": ["articulation", "robot"],
                    "implicit": "scenario_aliases",
                    "mode": "dynamic",
                },
                "observation_demand": {
                    "expansion": {
                        "selector": "streams.observations.mode",
                        "values": {
                            "all_numeric": "all_numeric_scene_channels",
                            "explicit": "none",
                            "none": "none",
                        },
                    },
                    "selectors": [
                        "streams.observations.include.*.channel",
                        "streams.cameras.*.rgb",
                        "streams.cameras.*.intrinsics",
                        "streams.cameras.*.translation",
                        "streams.cameras.*.quaternion_xyzw",
                    ],
                },
                "recording_sources": [
                    "run.lifecycle",
                    "observations",
                    "event.subscribe",
                    "control.audit",
                    {
                        "service": "render.state.capture",
                        "when": {
                            "any": [
                                {"equals": True, "path": "streams.geometry.enabled"},
                                {"equals": True, "path": "streams.render_state.enabled"},
                            ]
                        },
                    },
                ],
                "role": "data_consumer",
                "services": {
                    "optional": [
                        "observations",
                    ],
                    "required": [
                        "control.audit",
                        "event.subscribe",
                        {
                            "service": "render.state.capture",
                            "when": {
                                "any": [
                                    {"equals": True, "path": "streams.geometry.enabled"},
                                    {"equals": True, "path": "streams.render_state.enabled"},
                                ]
                            },
                        },
                        "run.lifecycle",
                        "run.manifest",
                        "run.output",
                    ],
                },
            }
        },
    )


def _run(plugin: object) -> dict:
    return {
        "backend": "mujoco",
        "name": "record-demand",
        "plugins": {"record": plugin},
        "scenario": {"scene": {"sensors": {"overview": {"use": "sensor://example/overview"}}}},
        "schema": "fastsim/2",
    }


def test_explicit_selectors_materialize_exact_plan_demand(component_world) -> None:
    _register_camera(component_world)
    _register_record(component_world)
    compiled = component_world.compiler().compile_mapping(
        _run(
            {
                "config": {
                    "streams": {
                        "cameras": {
                            "overview": {
                                "intrinsics": "sensors.overview.camera.intrinsics",
                                "quaternion_xyzw": "sensors.overview.camera.extrinsics.quaternion_xyzw",
                                "rgb": "sensors.overview.camera.rgb",
                                "translation": "sensors.overview.camera.extrinsics.translation",
                            }
                        }
                    }
                },
                "use": "plugin://fastsim/record",
            }
        )
    )

    plugin = thaw(compiled.execution_plan.plugins)["record"]
    expected = [
        "sensors.overview.camera.extrinsics.quaternion_xyzw",
        "sensors.overview.camera.extrinsics.translation",
        "sensors.overview.camera.intrinsics",
        "sensors.overview.camera.rgb",
    ]
    assert plugin["requirements"]["observation_demand"] == expected
    assert plugin["requirements"]["recording_sources"] == [
        "control.audit",
        "event.subscribe",
        "observations",
        "run.lifecycle",
    ]
    assert plugin["requirements"]["observation_channels"] == expected
    assert plugin["access"]["observe"] == expected
    assert "observations" in plugin["access"]["services"]

    demand = CompiledObservationDemand.from_plan(compiled.execution_plan)
    assert demand.channels == tuple(expected)
    assert demand.source_instances == ("record",)


def test_all_numeric_expansion_excludes_media_and_is_sorted(component_world) -> None:
    _register_camera(component_world)
    _register_record(component_world)
    compiled = component_world.compiler().compile_mapping(
        _run(
            {
                "config": {"streams": {"observations": {"mode": "all_numeric"}}},
                "use": "plugin://fastsim/record",
            }
        )
    )

    assert CompiledObservationDemand.from_plan(compiled.execution_plan).channels == (
        "sensors.overview.camera.extrinsics.quaternion_xyzw",
        "sensors.overview.camera.extrinsics.translation",
        "sensors.overview.camera.intrinsics",
        "sensors.overview.state.temperature",
    )


def test_empty_compiled_demand_removes_optional_observation_capture_source(component_world) -> None:
    _register_camera(component_world)
    _register_record(component_world)
    compiled = component_world.compiler().compile_mapping(_run({"use": "plugin://fastsim/record"}))

    record = thaw(compiled.execution_plan.plugins)["record"]
    assert record["requirements"]["observation_demand"] == []
    assert "observations" not in record["requirements"]["services"]
    assert record["requirements"]["recording_sources"] == [
        "control.audit",
        "event.subscribe",
        "run.lifecycle",
    ]


def test_conditioned_render_state_capture_materializes_only_when_enabled(component_world) -> None:
    _register_camera(component_world)
    _register_record(component_world)

    enabled = component_world.compiler().compile_mapping(
        _run(
            {
                "config": {"streams": {"render_state": {"enabled": True}}},
                "use": "plugin://fastsim/record",
            }
        )
    )

    record = thaw(enabled.execution_plan.plugins)["record"]
    assert "render.state.capture" in record["requirements"]["services"]
    assert "render.state.capture" in record["requirements"]["recording_sources"]

    geometry_enabled = component_world.compiler().compile_mapping(
        _run(
            {
                "config": {"streams": {"geometry": {"enabled": True}}},
                "use": "plugin://fastsim/record",
            }
        )
    )
    geometry_record = thaw(geometry_enabled.execution_plan.plugins)["record"]
    assert "render.state.capture" in geometry_record["requirements"]["services"]
    assert "render.state.capture" in geometry_record["requirements"]["recording_sources"]


def test_disabled_record_and_legacy_plugin_do_not_create_compiled_demand(component_world) -> None:
    _register_camera(component_world)
    _register_record(component_world)
    disabled = component_world.compiler().compile_mapping(_run(False))
    assert thaw(disabled.execution_plan.plugins) == {}
    assert CompiledObservationDemand.from_plan(disabled.execution_plan).channels == ()
    assert CompiledObservationDemand.from_plan(disabled.execution_plan).source_instances == ()

    component_world.register(
        "plugin://example/legacy-observer",
        "plugin",
        semantics={
            "plugin": {
                "bindings": {
                    "allowed_entity_kinds": ["articulation", "robot"],
                    "implicit": "scenario_aliases",
                    "mode": "dynamic",
                },
                "role": "data_consumer",
                "services": {"optional": ["observations"], "required": []},
            }
        },
    )
    legacy = component_world.compiler().compile_mapping(_run({"use": "plugin://example/legacy-observer"}))
    legacy_plugin = thaw(legacy.execution_plan.plugins)["record"]
    assert legacy_plugin["requirements"]["observation_channels"]
    assert "observation_demand" not in legacy_plugin["requirements"]
    assert CompiledObservationDemand.from_plan(legacy.execution_plan).channels == ()


def test_unknown_selected_channel_is_rejected(component_world) -> None:
    _register_camera(component_world)
    _register_record(component_world)
    run = _run(
        {
            "config": {
                "streams": {
                    "observations": {
                        "include": {"missing": {"channel": "sensors.overview.camera.missing"}},
                        "mode": "explicit",
                    }
                }
            },
            "use": "plugin://fastsim/record",
        }
    )

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)
    assert "PLUGIN_OBSERVATION_DEMAND_CHANNEL_NOT_FOUND" in _codes(caught.value)


def test_manifest_observation_demand_shape_is_strict(component_world) -> None:
    malformed = {
        "expansion": {"selector": "streams.mode", "values": {"all": "everything"}},
        "selectors": ["streams.*", "streams.*"],
    }
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            "plugin://example/malformed-demand",
            "plugin",
            semantics={
                "plugin": {
                    "observation_demand": malformed,
                    "role": "data_consumer",
                }
            },
        )
    assert {
        "DUPLICATE_PLUGIN_OBSERVATION_DEMAND_SELECTOR",
        "INVALID_PLUGIN_OBSERVATION_DEMAND_EXPANSION",
    } <= _codes(caught.value)


def test_demand_is_narrowed_by_explicit_access(component_world) -> None:
    _register_camera(component_world)
    _register_record(component_world)
    run = _run(
        {
            "access": {
                "control": {},
                "observe": ["sensors.overview.camera.intrinsics"],
                "services": [
                    "control.audit",
                    "event.subscribe",
                    "observations",
                    "run.lifecycle",
                    "run.manifest",
                    "run.output",
                ],
            },
            "config": {
                "streams": {
                    "observations": {"mode": "all_numeric"},
                }
            },
            "use": "plugin://fastsim/record",
        }
    )
    compiled = component_world.compiler().compile_mapping(copy.deepcopy(run))

    assert CompiledObservationDemand.from_plan(compiled.execution_plan).channels == (
        "sensors.overview.camera.intrinsics",
    )


def test_recording_sources_are_narrowed_by_author_and_deployment_access(component_world) -> None:
    _register_camera(component_world)
    _register_record(component_world)
    plugin = {
        "access": {
            "control": {},
            "observe": [],
            "services": [
                "control.audit",
                "event.subscribe",
                "observations",
                "run.lifecycle",
                "run.manifest",
                "run.output",
            ],
        },
        "config": {
            "streams": {
                "cameras": {
                    "overview": {
                        "intrinsics": "sensors.overview.camera.intrinsics",
                        "quaternion_xyzw": "sensors.overview.camera.extrinsics.quaternion_xyzw",
                        "rgb": "sensors.overview.camera.rgb",
                        "translation": "sensors.overview.camera.extrinsics.translation",
                    }
                }
            }
        },
        "use": "plugin://fastsim/record",
    }
    authored = component_world.compiler().compile_mapping(_run(plugin))
    authored_record = thaw(authored.execution_plan.plugins)["record"]
    assert authored_record["requirements"]["recording_sources"] == [
        "control.audit",
        "event.subscribe",
        "run.lifecycle",
    ]

    deployment = component_world.compiler(
        plugin_access_limits={
            "plugin://fastsim/record": {
                "control": {},
                "observe": [],
                "services": [
                    "control.audit",
                    "event.subscribe",
                    "run.lifecycle",
                    "run.manifest",
                    "run.output",
                ],
            }
        }
    ).compile_mapping(
        _run(
            {
                "config": plugin["config"],
                "use": "plugin://fastsim/record",
            }
        )
    )
    deployment_record = thaw(deployment.execution_plan.plugins)["record"]
    assert deployment_record["requirements"]["recording_sources"] == [
        "control.audit",
        "event.subscribe",
        "run.lifecycle",
    ]


@pytest.mark.parametrize(
    ("role", "sources", "services", "observation_demand", "expected"),
    [
        (
            "data_consumer",
            [],
            {"optional": [], "required": []},
            None,
            "PLUGIN_RECORDING_SOURCES_EMPTY",
        ),
        (
            "extension",
            ["run.lifecycle"],
            {"optional": ["run.lifecycle"], "required": []},
            None,
            "PLUGIN_RECORDING_SOURCES_ROLE_REQUIRED",
        ),
        (
            "data_consumer",
            ["run.output"],
            {"optional": ["run.output"], "required": []},
            None,
            "PLUGIN_RECORDING_SOURCE_UNSUPPORTED",
        ),
        (
            "data_consumer",
            ["run.lifecycle"],
            {"optional": [], "required": []},
            None,
            "PLUGIN_RECORDING_SOURCE_SERVICE_UNDECLARED",
        ),
        (
            "data_consumer",
            ["observations"],
            {"optional": ["observations"], "required": []},
            None,
            "PLUGIN_RECORDING_OBSERVATION_DEMAND_REQUIRED",
        ),
    ],
)
def test_recording_source_manifest_diagnostics_are_specific(
    component_world,
    role: str,
    sources: list[str],
    services: dict[str, list[str]],
    observation_demand: dict | None,
    expected: str,
) -> None:
    plugin = {
        "recording_sources": sources,
        "role": role,
        "services": services,
    }
    if observation_demand is not None:
        plugin["observation_demand"] = observation_demand
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            f"plugin://example/invalid-recording-{expected.lower().replace('_', '-')}",
            "plugin",
            semantics={"plugin": plugin},
        )
    assert expected in _codes(caught.value)


def test_observation_demand_roundtrips_through_verified_lock(component_world, tmp_path) -> None:
    _register_camera(component_world)
    _register_record(component_world)
    run_path = write_config_file(
        tmp_path / "record.run.yaml",
        _run(
            {
                "config": {"streams": {"observations": {"mode": "all_numeric"}}},
                "use": "plugin://fastsim/record",
            }
        ),
    )
    compiler = component_world.compiler()
    compiled = compiler.compile_file(run_path)
    lock_path = compiled.write_lock(tmp_path / "record.lock.yaml")

    verification = compiler.verify_lock(lock_path)
    locked = compiler.compile_locked(run_path, lock_path)

    assert verification.valid, verification.problems
    assert CompiledObservationDemand.from_plan(locked.execution_plan) == (
        CompiledObservationDemand.from_plan(compiled.execution_plan)
    )


def test_recomputed_lock_cannot_forge_recording_source_ownership(component_world, tmp_path) -> None:
    _register_camera(component_world)
    _register_record(component_world)
    compiled = component_world.compiler().compile_mapping(
        _run(
            {
                "config": {"streams": {"observations": {"mode": "all_numeric"}}},
                "use": "plugin://fastsim/record",
            }
        )
    )
    lock = compiled.lock_dict()
    lock["plan"]["plugins"]["record"]["requirements"]["recording_sources"].append("run.output")
    lock["plan"]["plugins"]["record"]["requirements"]["recording_sources"].sort()
    plan_without_digest = copy.deepcopy(lock["plan"])
    plan_without_digest.pop("digest")
    lock["plan"]["digest"] = content_digest(plan_without_digest)
    lock["lock_digest"] = content_digest({"plan": lock["plan"], "resource_locations": lock["resource_locations"]})
    path = write_config_file(tmp_path / "forged-recording.lock.yaml", lock)

    verification = component_world.compiler().verify_lock(path)
    assert not verification.valid
    assert any(
        "recording_sources must equal the authorized locked Manifest declaration" in problem
        for problem in verification.problems
    )
