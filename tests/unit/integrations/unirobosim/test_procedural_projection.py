from __future__ import annotations

import math
from dataclasses import replace

import pytest

import fastsim.integrations.unirobosim.projection as projection_module
from fastsim.integrations.unirobosim.projection import observation_providers, project_execution_plan
from fastsim.plan import ExecutionPlan, ResolvedComponent, content_digest, freeze, thaw
from fastsim.plan.immutable import PortableValueError
from fastsim.runtime import RuntimeInvariantError


def _seal(plan: ExecutionPlan) -> ExecutionPlan:
    return replace(plan, digest=content_digest(plan.to_dict(include_digest=False, portable=True)))


def _fluid_params() -> dict[str, object]:
    return {
        "source": {
            "type": "box_grid",
            "min_xyz_m": [0.0, 0.0, 0.0],
            "max_xyz_m": [0.02, 0.01, 0.01],
            "spacing_m": 0.01,
        },
        "material": {
            "density_kg_m3": 1000.0,
            "dynamic_viscosity_pa_s": 0.001,
            "surface_tension_n_m": 0.072,
        },
    }


def _camera_params(modalities: tuple[str, ...] = ("rgb",)) -> dict[str, object]:
    return {
        "width_px": 1280,
        "height_px": 720,
        "modalities": list(modalities),
        "horizontal_fov_degrees": 58.0,
        "near_plane_m": 0.05,
        "far_plane_m": 20.0,
    }


def _camera_semantics(modalities: tuple[str, ...] = ("rgb",)) -> dict[str, object]:
    contracts: dict[str, dict[str, object]] = {
        "rgb": {
            "dtype": "uint8",
            "shape": [720, 1280, 3],
            "unit": "pixel",
            "frame": "sensor",
        },
        "depth": {
            "dtype": "float32",
            "shape": [720, 1280],
            "unit": "m",
            "frame": "sensor",
        },
        "normals": {
            "dtype": "float32",
            "shape": [720, 1280, 3],
            "unit": "1",
            "frame": "sensor",
        },
    }
    return {
        "sensor_type": "camera",
        "channels": {modality: contracts[modality] for modality in modalities},
    }


def _record_camera_semantics() -> dict[str, object]:
    return {
        "sensor_type": "camera",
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
                "schema": "sensor.camera.rgb@1",
                "shape": [720, 1280, 3],
                "unit": "pixel",
            },
        },
    }


def _with_camera_observation_demand(
    plan: ExecutionPlan,
    channels: tuple[str, ...],
    *,
    sensor_hz: dict[str, float] | None = None,
    role: str = "extension",
    recording: bool = False,
    horizontal_fov_degrees: float = 60.0,
) -> ExecutionPlan:
    params = _camera_params()
    params["horizontal_fov_degrees"] = horizontal_fov_degrees
    candidate = _replace_entity_data(
        _with_procedural_entities(plan),
        "sensors.scene_camera",
        params=params,
        semantics=_record_camera_semantics(),
    )
    plugin = {
        "access": {"observe": list(channels), "services": ["observations"]},
        "requirements": {
            "observation_demand": list(channels),
            "services": ["observations"],
        },
        "role": role,
    }
    if recording:
        plugin["requirements"]["recording_sources"] = ["observations"]
    runtime = thaw(candidate.runtime)
    runtime["sensor_hz"] = {} if sensor_hz is None else sensor_hz
    return _seal(replace(candidate, plugins=freeze({"observer": plugin}), runtime=freeze(runtime)))


def _component(
    plan: ExecutionPlan,
    *,
    identity: str,
    kind: str,
    digest_character: str,
    params: dict[str, object],
    semantics: dict[str, object],
    capabilities: tuple[str, ...] = (),
) -> ResolvedComponent:
    return ResolvedComponent(
        requested=identity,
        identity=identity,
        version="1.0.0",
        kind=kind,
        manifest_sha256=digest_character * 64,
        manifest_source=f"/components/{kind}.yaml",
        variant=plan.backend,
        capabilities=capabilities,
        requires=(),
        semantics=freeze(semantics),
        defaults=freeze({"params": params}),
        config_schema=freeze({}),
        resources=(),
    )


def _entity(
    component: ResolvedComponent,
    *,
    entity_id: str,
    params: dict[str, object],
    semantics: dict[str, object],
    xyz_m: tuple[float, float, float],
) -> dict[str, object]:
    return {
        "capabilities": list(component.capabilities),
        "component": {
            "identity": component.identity,
            "manifest_sha256": component.manifest_sha256,
            "variant": component.variant,
            "version": component.version,
        },
        "enabled": True,
        "id": entity_id,
        "initial_state": {},
        "kind": component.kind,
        "mount": None,
        "params": params,
        "pose": {"quat_xyzw": [0.0, 0.0, 0.0, 1.0], "xyz_m": list(xyz_m)},
        "resources": [],
        "scale": [1.0, 1.0, 1.0],
        "semantics": semantics,
    }


def _with_procedural_entities(plan: ExecutionPlan) -> ExecutionPlan:
    fluid_params = _fluid_params()
    fluid_semantics = {"model": "particle_fluid"}
    camera_params = _camera_params()
    camera_semantics = _camera_semantics()
    fluid_component = _component(
        plan,
        identity="fluid://fastsim/water-box",
        kind="fluid",
        digest_character="d",
        params=fluid_params,
        semantics=fluid_semantics,
    )
    camera_component = _component(
        plan,
        identity="sensor://fastsim/scene-camera-rgb-720p",
        kind="sensor",
        digest_character="e",
        params=camera_params,
        semantics=camera_semantics,
    )
    entities = thaw(plan.entities)
    entities["fluids.water"] = _entity(
        fluid_component,
        entity_id="fluids.water",
        params=fluid_params,
        semantics=fluid_semantics,
        xyz_m=(0.0, 0.0, 1.3),
    )
    entities["sensors.scene_camera"] = _entity(
        camera_component,
        entity_id="sensors.scene_camera",
        params=camera_params,
        semantics=camera_semantics,
        xyz_m=(2.4, -3.6, 1.8),
    )
    scene = thaw(plan.scenario.scene)
    scene["fluids"] = {"water": entities["fluids.water"]}
    scene["sensors"] = {"scene_camera": entities["sensors.scene_camera"]}
    scenario = replace(
        plan.scenario,
        scene=freeze(scene),
        digest=content_digest(
            {
                "behavior": None,
                "evaluation": None,
                "scene": scene,
                "schema": plan.scenario.schema,
            }
        ),
    )
    return _seal(
        replace(
            plan,
            scenario=scenario,
            entities=freeze(entities),
            components=(*plan.components, fluid_component, camera_component),
        )
    )


def _with_surface_deformable(plan: ExecutionPlan, *, self_collision: bool = True) -> ExecutionPlan:
    params: dict[str, object] = {
        "source": {
            "type": "surface_grid",
            "size_xy_m": [0.4, 0.2],
            "resolution_xy": [3, 2],
        },
        "material": {
            "density_kg_m3": 200.0,
            "thickness_m": 0.01,
            "linear_damping_per_s": 0.25,
            "self_collision": self_collision,
        },
    }
    semantics = {"model": "surface_deformable"}
    component = _component(
        plan,
        identity="deformable://fastsim/cloth-grid",
        kind="deformable",
        digest_character="f",
        params=params,
        semantics=semantics,
        capabilities=("soft_body",),
    )
    entities = thaw(plan.entities)
    entities["deformables.cloth"] = _entity(
        component,
        entity_id="deformables.cloth",
        params=params,
        semantics=semantics,
        xyz_m=(0.0, 0.0, 1.2),
    )
    scene = thaw(plan.scenario.scene)
    scene["deformables"] = {"cloth": entities["deformables.cloth"]}
    scenario = replace(
        plan.scenario,
        scene=freeze(scene),
        digest=content_digest(
            {
                "behavior": None,
                "evaluation": None,
                "scene": scene,
                "schema": plan.scenario.schema,
            }
        ),
    )
    return _seal(
        replace(
            plan,
            scenario=scenario,
            entities=freeze(entities),
            components=(*plan.components, component),
        )
    )


def _replace_entity_data(
    plan: ExecutionPlan,
    entity_id: str,
    *,
    params: dict[str, object] | None = None,
    semantics: dict[str, object] | None = None,
    resources: tuple[object, ...] | None = None,
) -> ExecutionPlan:
    entities = thaw(plan.entities)
    group, name = entity_id.split(".", maxsplit=1)
    if params is not None:
        entities[entity_id]["params"] = params
    if semantics is not None:
        entities[entity_id]["semantics"] = semantics
    if resources is not None:
        entities[entity_id]["resources"] = [item.to_scenario_dict() for item in resources]
    scene = thaw(plan.scenario.scene)
    scene[group][name] = entities[entity_id]
    components = list(plan.components)
    identity = entities[entity_id]["component"]["identity"]
    for index, component in enumerate(components):
        if component.identity != identity:
            continue
        updates: dict[str, object] = {}
        if semantics is not None:
            updates["semantics"] = freeze(semantics)
        if resources is not None:
            updates["resources"] = resources
        components[index] = replace(component, **updates)
    scenario = replace(
        plan.scenario,
        scene=freeze(scene),
        digest=content_digest(
            {
                "behavior": None,
                "evaluation": None,
                "scene": scene,
                "schema": plan.scenario.schema,
            }
        ),
    )
    return _seal(replace(plan, scenario=scenario, entities=freeze(entities), components=tuple(components)))


def _with_camera_mount(
    plan: ExecutionPlan,
    mount: str,
    *,
    links: tuple[str, ...] = (),
    frames: tuple[str, ...] = (),
) -> ExecutionPlan:
    entities = thaw(plan.entities)
    robot_entity_id = next(entity_id for entity_id, entity in entities.items() if entity["kind"] == "robot")
    _, robot_name = robot_entity_id.split(".", maxsplit=1)
    entities["sensors.scene_camera"]["mount"] = mount
    robot_semantics = entities[robot_entity_id]["semantics"]
    if links:
        robot_semantics["links"] = list(links)
    if frames:
        robot_semantics["frames"] = list(frames)
    components = tuple(
        replace(component, semantics=freeze(robot_semantics))
        if component.identity == entities[robot_entity_id]["component"]["identity"]
        else component
        for component in plan.components
    )
    scene = thaw(plan.scenario.scene)
    scene["robots"][robot_name] = entities[robot_entity_id]
    scene["sensors"]["scene_camera"] = entities["sensors.scene_camera"]
    scenario = replace(
        plan.scenario,
        scene=freeze(scene),
        digest=content_digest(
            {
                "behavior": None,
                "evaluation": None,
                "scene": scene,
                "schema": plan.scenario.schema,
            }
        ),
    )
    return _seal(replace(plan, scenario=scenario, entities=freeze(entities), components=components))


def _rename_robot(plan: ExecutionPlan, name: str) -> ExecutionPlan:
    entities = thaw(plan.entities)
    robot = entities.pop("robots.franka")
    robot["id"] = f"robots.{name}"
    entities[f"robots.{name}"] = robot
    scene = thaw(plan.scenario.scene)
    scene["robots"] = {name: robot}
    scenario = replace(
        plan.scenario,
        scene=freeze(scene),
        digest=content_digest(
            {
                "behavior": None,
                "evaluation": None,
                "scene": scene,
                "schema": plan.scenario.schema,
            }
        ),
    )
    return _seal(
        replace(
            plan,
            scenario=scenario,
            entities=freeze(entities),
            control=freeze({"default_robot": name, "precedence": []}),
        )
    )


def test_fluid_and_camera_lower_to_zero_asset_world_entities_without_polluting_asset_projection(plan_factory) -> None:
    projection = project_execution_plan(_with_procedural_entities(plan_factory()))

    assert tuple(item.entity_id for item in projection.entities) == ("robots.franka",)
    assert tuple(item.entity_id for item in projection.fluids) == ("fluids.water",)
    assert tuple(item.entity_id for item in projection.cameras) == ("sensors.scene_camera",)
    assert projection.fluid("fluids.water").path.value == "/fluids/water"
    assert projection.camera("sensors.scene_camera").path.value == "/sensors/scene_camera"
    with pytest.raises(KeyError):
        projection.entity("fluids.water")

    world_entities = {item.path.value: item for item in projection.world_spec.entities}
    assert set(world_entities) == {"/robots/franka", "/fluids/water", "/sensors/scene_camera"}
    assert len(world_entities) == len(projection.world_spec.entities)
    fluid_entity = world_entities["/fluids/water"]
    assert fluid_entity.kind.value == "particle_fluid"
    assert fluid_entity.asset_uri is None
    camera_entity = world_entities["/sensors/scene_camera"]
    assert camera_entity.kind.value == "camera_sensor"
    assert camera_entity.asset_uri is None

    requirements = {item.capability.value for item in projection.world_spec.requirements}
    assert {"state.fluid.particles@1", "sensor.camera@1", "sensor.camera.rgb@1"} <= requirements
    assert "planning.scene@2" not in requirements


def test_surface_grid_deformable_lowers_to_deterministic_core_topology(plan_factory) -> None:
    first = project_execution_plan(_with_surface_deformable(plan_factory()))
    second = project_execution_plan(_with_surface_deformable(plan_factory()))
    cloth = first.deformable("deformables.cloth")

    assert tuple(item.entity_id for item in first.deformables) == ("deformables.cloth",)
    assert cloth.path.value == "/deformables/cloth"
    assert cloth.node_count == 6
    assert cloth.rest_positions_m.nested() == (
        (-0.2, -0.1, 0.0),
        (0.0, -0.1, 0.0),
        (0.2, -0.1, 0.0),
        (-0.2, 0.1, 0.0),
        (0.0, 0.1, 0.0),
        (0.2, 0.1, 0.0),
    )
    assert cloth.surface_triangles.nested() == (
        (0, 1, 3),
        (1, 4, 3),
        (1, 2, 4),
        (2, 5, 4),
    )
    assert cloth.node_mass_kg == pytest.approx(200.0 * 0.4 * 0.2 * 0.01 / 6)
    assert cloth.linear_damping_per_s == 0.25
    assert cloth.self_collision is True
    spec = next(item for item in first.world_spec.entities if item.path.value == "/deformables/cloth")
    assert spec.kind.value == "surface_deformable"
    assert spec.deformable is not None
    assert spec.deformable.rest_positions_m == cloth.rest_positions_m
    assert {item.capability.value for item in first.world_spec.requirements} >= {"state.deformable.surface@1"}
    assert first.world_spec.canonical_json == second.world_spec.canonical_json
    with pytest.raises(KeyError):
        first.entity("deformables.cloth")


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        ("resolution_xy", [1, 2], "must contain two integers of at least 2"),
        ("resolution_xy", [501, 500], "node count exceeds"),
        ("size_xy_m", [0.0, 0.2], "values must be positive"),
    ],
)
def test_surface_grid_deformable_rejects_invalid_grid(plan_factory, path: str, value: object, message: str) -> None:
    plan = _with_surface_deformable(plan_factory())
    entities = thaw(plan.entities)
    entities["deformables.cloth"]["params"]["source"][path] = value
    plan = _seal(replace(plan, entities=freeze(entities)))
    with pytest.raises(RuntimeInvariantError, match=message):
        project_execution_plan(plan)


def test_box_grid_order_radius_mass_and_zero_velocity_are_exact_and_repeatable(plan_factory) -> None:
    plan = _with_procedural_entities(plan_factory())
    first = project_execution_plan(plan)
    second = project_execution_plan(plan)
    fluid = first.fluid("fluids.water")

    assert fluid.particle_count == 12
    assert fluid.initial_positions_m.shape == (12, 3)
    assert fluid.initial_positions_m.nested() == (
        (0.0, 0.0, 0.0),
        (0.01, 0.0, 0.0),
        (0.02, 0.0, 0.0),
        (0.0, 0.01, 0.0),
        (0.01, 0.01, 0.0),
        (0.02, 0.01, 0.0),
        (0.0, 0.0, 0.01),
        (0.01, 0.0, 0.01),
        (0.02, 0.0, 0.01),
        (0.0, 0.01, 0.01),
        (0.01, 0.01, 0.01),
        (0.02, 0.01, 0.01),
    )
    assert fluid.initial_velocities_m_s.values == (0.0,) * 36
    assert fluid.particle_radius_m == 0.01 * 6.0 / 7.0
    assert fluid.particle_mass_kg == 1000.0 * 0.01**3
    assert first.world_spec.canonical_json == second.world_spec.canonical_json
    assert first.fluid("fluids.water").initial_positions_m == second.fluid("fluids.water").initial_positions_m


def test_fluid_color_is_optional_and_preserved_by_core_projection(plan_factory) -> None:
    params = _fluid_params()
    params["material"] = {**params["material"], "color_rgba": [0.62, 0.30, 0.10, 0.90]}
    projection = project_execution_plan(
        _replace_entity_data(_with_procedural_entities(plan_factory()), "fluids.water", params=params)
    )

    assert projection.fluid("fluids.water").color_rgba == (0.62, 0.30, 0.10, 0.90)
    spec = next(item for item in projection.world_spec.entities if item.path.value == "/fluids/water")
    assert spec.particle_fluid is not None
    assert spec.particle_fluid.color_rgba == (0.62, 0.30, 0.10, 0.90)


def test_camera_projection_is_exact_720p_rgb_world_pose(plan_factory) -> None:
    projection = project_execution_plan(_with_procedural_entities(plan_factory()))
    camera = projection.camera("sensors.scene_camera")
    spec = next(item for item in projection.world_spec.entities if item.path.value == "/sensors/scene_camera")

    assert camera.pose.position == (2.4, -3.6, 1.8)
    assert camera.width_px == 1280
    assert camera.height_px == 720
    assert camera.modalities == ("rgb",)
    assert camera.horizontal_fov_degrees == 58.0
    assert camera.near_plane_m == 0.05
    assert camera.far_plane_m == 20.0
    assert spec.camera is not None
    assert spec.camera.to_dict() == {
        "width_px": 1280,
        "height_px": 720,
        "modalities": ["rgb"],
        "horizontal_fov_degrees": 58.0,
        "near_plane_m": 0.05,
        "far_plane_m": 20.0,
    }


def test_camera_observation_providers_are_locked_demand_only_hwc_and_share_calibration_digest(
    plan_factory,
) -> None:
    keys = (
        "sensors.scene_camera.camera.extrinsics.quaternion_xyzw",
        "sensors.scene_camera.camera.extrinsics.translation",
        "sensors.scene_camera.camera.intrinsics",
        "sensors.scene_camera.camera.rgb",
    )
    no_demand = project_execution_plan(_with_procedural_entities(plan_factory()))
    assert not any(
        descriptor.key.value.startswith("sensors.scene_camera.")
        for descriptor in (provider.descriptor for provider in observation_providers(no_demand))
    )

    projection = project_execution_plan(
        _with_camera_observation_demand(
            plan_factory(),
            keys,
            sensor_hz={"sensors.scene_camera.camera.rgb": 120.0},
        )
    )
    descriptors = {
        provider.descriptor.key.value: provider.descriptor
        for provider in observation_providers(projection)
        if provider.descriptor.key.value.startswith("sensors.scene_camera.")
    }

    assert tuple(descriptors) == keys
    assert descriptors["sensors.scene_camera.camera.rgb"].shape == (720, 1280, 3)
    assert descriptors["sensors.scene_camera.camera.rgb"].dtype == "uint8"
    assert descriptors["sensors.scene_camera.camera.intrinsics"].shape == (3, 3)
    assert descriptors["sensors.scene_camera.camera.extrinsics.quaternion_xyzw"].unit == "dimensionless"
    digests = {descriptor.provenance["calibration_digest"] for descriptor in descriptors.values()}
    assert len(digests) == 1
    provenance = descriptors["sensors.scene_camera.camera.rgb"].provenance
    assert provenance["width_px"] == 1280
    assert provenance["height_px"] == 720
    assert provenance["projection_model"] == "pinhole"
    assert provenance["distortion_model"] == "none"
    assert provenance["optical_frame_convention"] == "opencv"
    assert projection.observation_once_channels == ("sensors.scene_camera.camera.intrinsics",)


def test_camera_projection_preserves_ordered_rgb_depth_normals_contract(plan_factory) -> None:
    plan = _with_procedural_entities(plan_factory())
    modalities = ("normals", "rgb", "depth")
    candidate = _replace_entity_data(
        plan,
        "sensors.scene_camera",
        params=_camera_params(modalities),
        semantics=_camera_semantics(modalities),
    )

    projection = project_execution_plan(candidate)
    camera = projection.camera("sensors.scene_camera")
    spec = next(item for item in projection.world_spec.entities if item.path == camera.path)

    assert camera.modalities == modalities
    assert spec.camera is not None
    assert tuple(modality.value for modality in spec.camera.modalities) == modalities
    assert {"sensor.camera.rgb@1", "sensor.camera.depth@1", "sensor.camera.normals@1"} <= {
        item.capability.value for item in projection.world_spec.requirements
    }


@pytest.mark.parametrize(
    ("mount", "robot_name", "links", "parent_path", "parent_link_name"),
    [
        ("robot", "robot", (), "/robots/robot", None),
        ("robot.links.panda_link8", "robot", ("panda_link8",), "/robots/robot", "panda_link8"),
        ("robots.franka", "franka", (), "/robots/franka", None),
        (
            "robots.franka.links.panda_hand",
            "franka",
            ("panda_hand",),
            "/robots/franka",
            "panda_hand",
        ),
    ],
)
def test_camera_mount_projects_robot_root_or_declared_link(
    plan_factory,
    mount: str,
    robot_name: str,
    links: tuple[str, ...],
    parent_path: str,
    parent_link_name: str | None,
) -> None:
    plan = _with_procedural_entities(plan_factory())
    if robot_name != "franka":
        plan = _rename_robot(plan, robot_name)
    plan = _with_camera_mount(plan, mount, links=links)

    projection = project_execution_plan(plan)
    camera = projection.camera("sensors.scene_camera")
    spec = next(item for item in projection.world_spec.entities if item.path == camera.path)

    assert projection.world_spec.schema_version == "unirobosim.world/v0alpha5"
    assert projection.build_input is not None
    assert camera.pose.position == (2.4, -3.6, 1.8)
    assert spec.mount is not None
    assert spec.mount.parent_path.value == parent_path
    assert spec.mount.parent_link_name == parent_link_name


@pytest.mark.parametrize(
    ("mount", "links", "frames", "message"),
    [
        ("robots.missing", (), (), "must target an enabled robot"),
        ("robots.franka.links.missing", ("panda_hand",), (), "is not declared by the robot"),
        (
            "robots.franka.frames.camera_mount",
            (),
            ("camera_mount",),
            "must target a robot root or robot link",
        ),
    ],
)
def test_camera_mount_fails_closed_without_an_exact_robot_link_mapping(
    plan_factory,
    mount: str,
    links: tuple[str, ...],
    frames: tuple[str, ...],
    message: str,
) -> None:
    plan = _with_camera_mount(
        _with_procedural_entities(plan_factory()),
        mount,
        links=links,
        frames=frames,
    )

    with pytest.raises(RuntimeInvariantError, match=message):
        project_execution_plan(plan)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda value: value["source"].update({"min_xyz_m": [0.0, 0.0]}), "min_xyz_m"),
        (lambda value: value["source"].update({"max_xyz_m": [0.0, 0.01, 0.01]}), "greater than"),
        (lambda value: value["source"].update({"spacing_m": 0.0}), "spacing_m"),
        (lambda value: value["source"].update({"spacing_m": True}), "spacing_m"),
        (lambda value: value["source"].update({"type": "sphere"}), "source.type"),
        (lambda value: value["source"].update({"unknown": 1}), "source must contain exactly"),
        (
            lambda value: value["source"].update(
                {"min_xyz_m": [0.0, 0.0, 0.0], "max_xyz_m": [1.0, 1.0, 1.0], "spacing_m": 0.001}
            ),
            "generated particle count",
        ),
        (lambda value: value["material"].update({"density_kg_m3": 0.0}), "density_kg_m3"),
        (lambda value: value["material"].update({"dynamic_viscosity_pa_s": -1.0}), "dynamic_viscosity"),
        (lambda value: value.update({"unknown": {}}), "exactly source and material"),
    ],
)
def test_fluid_params_fail_closed_before_allocation(plan_factory, mutate, message: str) -> None:
    plan = _with_procedural_entities(plan_factory())
    params = _fluid_params()
    mutate(params)

    with pytest.raises(RuntimeInvariantError, match=message):
        project_execution_plan(_replace_entity_data(plan, "fluids.water", params=params))


@pytest.mark.parametrize(
    ("entity_id", "params", "message"),
    [
        (
            "fluids.water",
            {
                **_fluid_params(),
                "source": {**_fluid_params()["source"], "max_xyz_m": [math.inf, 1.0, 1.0]},
            },
            "finite",
        ),
        (
            "fluids.water",
            {
                **_fluid_params(),
                "material": {**_fluid_params()["material"], "surface_tension_n_m": math.nan},
            },
            "finite",
        ),
        (
            "sensors.scene_camera",
            {**_camera_params(), "horizontal_fov_degrees": math.nan},
            "finite",
        ),
    ],
)
def test_nonfinite_procedural_values_are_rejected_by_immutable_plan_boundary(
    plan_factory, entity_id: str, params: dict[str, object], message: str
) -> None:
    plan = _with_procedural_entities(plan_factory())
    with pytest.raises(PortableValueError, match=message):
        _replace_entity_data(plan, entity_id, params=params)


def test_fluid_derived_underflow_and_unresolvable_grid_precision_fail_closed(plan_factory) -> None:
    plan = _with_procedural_entities(plan_factory())
    underflow = _fluid_params()
    underflow["source"] = {
        "type": "box_grid",
        "min_xyz_m": [0.0, 0.0, 0.0],
        "max_xyz_m": [2e-200, 2e-200, 2e-200],
        "spacing_m": 1e-200,
    }
    with pytest.raises(RuntimeInvariantError, match="derived particle properties"):
        project_execution_plan(_replace_entity_data(plan, "fluids.water", params=underflow))

    precision = _fluid_params()
    precision["source"] = {
        "type": "box_grid",
        "min_xyz_m": [1e16, 0.0, 0.0],
        "max_xyz_m": [1e16 + 2.0, 0.02, 0.02],
        "spacing_m": 1.0,
    }
    with pytest.raises(RuntimeInvariantError, match="too small for axis 0"):
        project_execution_plan(_replace_entity_data(plan, "fluids.water", params=precision))


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda value: value.update({"width_px": True}), "width_px"),
        (lambda value: value.update({"height_px": 0}), "height_px"),
        (lambda value: value.update({"modalities": []}), "modalities"),
        (lambda value: value.update({"modalities": ["rgb", "rgb"]}), "modalities"),
        (lambda value: value.update({"modalities": ["segmentation"]}), "modalities"),
        (lambda value: value.update({"horizontal_fov_degrees": 180.0}), "horizontal_fov_degrees"),
        (lambda value: value.update({"near_plane_m": 0.0}), "near_plane_m"),
        (lambda value: value.update({"far_plane_m": 0.01}), "far_plane_m"),
        (lambda value: value.update({"width_px": 100_000, "height_px": 100_000}), "payload exceeds"),
        (lambda value: value.update({"unknown": 1}), "camera params must contain exactly"),
    ],
)
def test_camera_params_fail_closed(plan_factory, mutate, message: str) -> None:
    plan = _with_procedural_entities(plan_factory())
    params = _camera_params()
    mutate(params)

    with pytest.raises(RuntimeInvariantError, match=message):
        project_execution_plan(_replace_entity_data(plan, "sensors.scene_camera", params=params))


@pytest.mark.parametrize(
    ("semantics", "message"),
    [
        ({"sensor_type": "lidar", "channels": _camera_semantics()["channels"]}, "sensor_type"),
        ({"sensor_type": "camera", "channels": {}}, "must declare each params.modalities channel exactly once"),
        (
            {
                "sensor_type": "camera",
                "channels": {
                    "rgb": {"dtype": "float32", "shape": [1, 720, 1280, 3], "unit": "pixel", "frame": "sensor"}
                },
            },
            "must use dtype uint8",
        ),
        (
            {
                "sensor_type": "camera",
                "channels": {"rgb": {"dtype": "uint8", "shape": [1, 720, 1280, 3], "unit": "pixel", "frame": "sensor"}},
            },
            "channels.rgb must use",
        ),
    ],
)
def test_camera_semantics_fail_closed(plan_factory, semantics: dict[str, object], message: str) -> None:
    plan = _with_procedural_entities(plan_factory())
    with pytest.raises(RuntimeInvariantError, match=message):
        project_execution_plan(_replace_entity_data(plan, "sensors.scene_camera", semantics=semantics))


def test_procedural_entities_reject_resources_and_invalid_params_before_api_import(plan_factory, monkeypatch) -> None:
    plan = _with_procedural_entities(plan_factory())
    robot_resource = plan.components[0].resources[0]
    with pytest.raises(RuntimeInvariantError, match="procedural component must have zero resources"):
        project_execution_plan(_replace_entity_data(plan, "fluids.water", resources=(robot_resource,)))

    params = _fluid_params()
    params["source"]["spacing_m"] = 0.0
    imported = False

    def fail_import(name: str):
        nonlocal imported
        imported = True
        raise AssertionError(name)

    monkeypatch.setattr(projection_module, "import_module", fail_import)
    with pytest.raises(RuntimeInvariantError, match="spacing_m"):
        project_execution_plan(_replace_entity_data(plan, "fluids.water", params=params))
    assert imported is False


def test_disabled_procedural_entities_do_not_allocate_or_enter_projection(plan_factory, monkeypatch) -> None:
    plan = _with_procedural_entities(plan_factory())
    entities = thaw(plan.entities)
    entities["fluids.water"]["enabled"] = False
    entities["sensors.scene_camera"]["enabled"] = False
    scene = thaw(plan.scenario.scene)
    scene["fluids"]["water"] = entities["fluids.water"]
    scene["sensors"]["scene_camera"] = entities["sensors.scene_camera"]
    scenario = replace(
        plan.scenario,
        scene=freeze(scene),
        digest=content_digest(
            {
                "behavior": None,
                "evaluation": None,
                "scene": scene,
                "schema": plan.scenario.schema,
            }
        ),
    )
    plan = _seal(replace(plan, entities=freeze(entities), scenario=scenario))

    def unexpected(*args, **kwargs):
        raise AssertionError((args, kwargs))

    monkeypatch.setattr(projection_module, "_project_particle_fluid", unexpected)
    monkeypatch.setattr(projection_module, "_project_camera", unexpected)
    projection = project_execution_plan(plan)
    assert projection.fluids == ()
    assert projection.cameras == ()
    assert tuple(item.path.value for item in projection.world_spec.entities) == ("/robots/franka",)


def _with_volume_deformable(plan: ExecutionPlan, *, self_collision: bool = True) -> ExecutionPlan:
    params: dict[str, object] = {
        "source": {
            "type": "volume_grid",
            "size_xyz_m": [0.4, 0.2, 0.3],
            "resolution_xyz": [3, 2, 2],
        },
        "material": {
            "density_kg_m3": 200.0,
            "linear_damping_per_s": 0.25,
            "self_collision": self_collision,
        },
    }
    semantics = {"model": "volume_deformable"}
    component = _component(
        plan,
        identity="deformable://fastsim/cloth-grid",
        kind="deformable",
        digest_character="f",
        params=params,
        semantics=semantics,
        capabilities=("soft_body",),
    )
    entities = thaw(plan.entities)
    entities["deformables.cloth"] = _entity(
        component,
        entity_id="deformables.cloth",
        params=params,
        semantics=semantics,
        xyz_m=(0.0, 0.0, 1.2),
    )
    scene = thaw(plan.scenario.scene)
    scene["deformables"] = {"cloth": entities["deformables.cloth"]}
    scenario = replace(
        plan.scenario,
        scene=freeze(scene),
        digest=content_digest(
            {
                "behavior": None,
                "evaluation": None,
                "scene": scene,
                "schema": plan.scenario.schema,
            }
        ),
    )
    return _seal(
        replace(
            plan,
            scenario=scenario,
            entities=freeze(entities),
            components=(*plan.components, component),
        )
    )


def test_volume_grid_has_positive_tetrahedra_closed_surface_and_conserved_mass(plan_factory):
    projection = project_execution_plan(_with_volume_deformable(plan_factory()))
    body = projection.deformable("deformables.cloth")
    assert body.node_count == 12
    assert body.tetrahedra.shape == (12, 4)
    points = body.rest_positions_m.nested()
    total_volume = 0.0
    for a, b, c, d in body.tetrahedra.nested():
        u = [points[b][i] - points[a][i] for i in range(3)]
        v = [points[c][i] - points[a][i] for i in range(3)]
        w = [points[d][i] - points[a][i] for i in range(3)]
        det = (
            u[0] * (v[1] * w[2] - v[2] * w[1]) - u[1] * (v[0] * w[2] - v[2] * w[0]) + u[2] * (v[0] * w[1] - v[1] * w[0])
        )
        assert det > 0
        total_volume += det / 6
    assert total_volume == pytest.approx(0.4 * 0.2 * 0.3)
    assert body.node_count * body.node_mass_kg == pytest.approx(200 * total_volume)
    edges = {}
    for face in body.surface_triangles.nested():
        for i in range(3):
            edge = tuple(sorted((face[i], face[(i + 1) % 3])))
            edges[edge] = edges.get(edge, 0) + 1
    assert set(edges.values()) == {2}
    spec = next(e for e in projection.world_spec.entities if e.path == body.path)
    assert spec.kind.value == "volume_deformable"
    assert "state.deformable.volume@1" in {r.capability.value for r in projection.world_spec.requirements}


@pytest.mark.parametrize("coupling", ["solver", "kinematic_boundary"])
def test_volume_pad_projects_typed_material_and_structural_mount(plan_factory, coupling):
    plan = _with_volume_deformable(plan_factory(backend="isaaclab"))
    entities = thaw(plan.entities)
    params = entities["deformables.cloth"]["params"]
    params["material"]["elastic"] = {"youngs_modulus_pa": 200000, "static_friction": 0.8}
    params["material"]["contact_offset_m"] = 0.0005
    params["rigid_mount"] = {
        "parent_entity_id": "robots.franka",
        "parent_link_name": "finger",
        "node_indices": [0, 1, 2],
        "coupling": coupling,
    }
    projected = project_execution_plan(_seal(replace(plan, entities=freeze(entities))))
    body = next(e.deformable for e in projected.world_spec.entities if e.deformable is not None)
    assert body.elastic_material.youngs_modulus_pa == 200000
    assert body.rigid_mount.parent_path.value == "/robots/franka"
    assert body.rigid_mount.parent_link_name == "finger"
    assert body.rigid_mount.coupling == coupling
    assert body.contact_offset_m == 0.0005
    assert "physics.deformable.rigid-mount@1" in {r.capability.value for r in projected.world_spec.requirements}
    required = {r.capability.value for r in projected.world_spec.requirements}
    mode = coupling.replace("_", "-")
    assert f"physics.deformable.rigid-mount.{mode}@1" in required
    assert "physics.deformable.elastic-material@1" in required
    assert "physics.deformable.contact-offsets@1" in required


@pytest.mark.parametrize(
    "field,value",
    [
        ("youngs_modulus_pa", 0),
        ("poissons_ratio", 0.5),
        ("static_friction", -1),
        ("unknown", 1),
    ],
)
def test_volume_pad_rejects_invalid_elastic_material(plan_factory, field, value):
    plan = _with_volume_deformable(plan_factory())
    entities = thaw(plan.entities)
    entities["deformables.cloth"]["params"]["material"]["elastic"] = {"youngs_modulus_pa": 100, field: value}
    with pytest.raises(RuntimeInvariantError):
        project_execution_plan(_seal(replace(plan, entities=freeze(entities))))


def test_volume_pad_rejects_missing_mount_parent(plan_factory):
    plan = _with_volume_deformable(plan_factory())
    entities = thaw(plan.entities)
    entities["deformables.cloth"]["params"]["rigid_mount"] = {
        "parent_entity_id": "robots.missing",
        "node_indices": [0],
    }
    with pytest.raises(RuntimeInvariantError, match="physical parent"):
        project_execution_plan(_seal(replace(plan, entities=freeze(entities))))


@pytest.mark.parametrize(
    "override",
    [
        {"node_indices": []},
        {"node_indices": [0, 0]},
        {"node_indices": [1000000]},
        {"node_indices": [True]},
        {"coupling": {}},
        {"parent_link_name": ""},
    ],
)
def test_volume_pad_rejects_invalid_mount_definition(plan_factory, override):
    plan = _with_volume_deformable(plan_factory())
    entities = thaw(plan.entities)
    entities["deformables.cloth"]["params"]["rigid_mount"] = {
        "parent_entity_id": "robots.franka",
        "parent_link_name": "finger",
        "node_indices": [0],
        **override,
    }
    with pytest.raises(RuntimeInvariantError):
        project_execution_plan(_seal(replace(plan, entities=freeze(entities))))


@pytest.mark.parametrize(
    "offsets", [{"contact_offset_m": 0}, {"contact_offset_m": 0.001, "rest_offset_m": 0.001}, {"rest_offset_m": 0.001}]
)
def test_volume_pad_rejects_invalid_contact_offsets(plan_factory, offsets):
    plan = _with_volume_deformable(plan_factory())
    entities = thaw(plan.entities)
    entities["deformables.cloth"]["params"]["material"].update(offsets)
    with pytest.raises(RuntimeInvariantError):
        project_execution_plan(_seal(replace(plan, entities=freeze(entities))))


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("resolution_xyz", [2, 2], "three integers"),
        ("resolution_xyz", [2, True, 2], "three integers"),
        ("resolution_xyz", [501, 500, 2], "node count exceeds"),
        ("size_xyz_m", [0.1, 0, 0.2], "must be positive"),
        ("type", "surface_grid", "volume source requires"),
    ],
)
def test_volume_grid_rejects_invalid_source(plan_factory, field, value, message):
    plan = _with_volume_deformable(plan_factory())
    entities = thaw(plan.entities)
    entities["deformables.cloth"]["params"]["source"][field] = value
    plan = _seal(replace(plan, entities=freeze(entities)))
    with pytest.raises(RuntimeInvariantError, match=message):
        project_execution_plan(plan)


def test_explicit_fluid_radius_preserves_grid_particle_mass(plan_factory):
    plan = _with_procedural_entities(plan_factory())
    entities = thaw(plan.entities)
    radius = 0.01 / (2 * 0.8 ** (1 / 3))
    entities["fluids.water"]["params"]["material"]["particle_radius_m"] = radius
    projected = project_execution_plan(_seal(replace(plan, entities=freeze(entities))))
    spec = next(e for e in projected.world_spec.entities if e.path.value == "/fluids/water")
    assert spec.particle_fluid.particle_radius_m == radius
    assert spec.particle_fluid.particle_mass_kg == pytest.approx(1000 * 0.01**3)
    assert spec.particle_fluid.particle_mass_kg == pytest.approx(1000 * 0.8 * (2 * radius) ** 3)


def test_per_particle_rgba_preserves_order_and_alpha(plan_factory):
    plan = _with_procedural_entities(plan_factory())
    entities = thaw(plan.entities)
    colors = [[1.0, 0.0, 0.25, 1.0], [0.0, 0.5, 1.0, 0.5]] * 6
    entities["fluids.water"]["params"]["material"]["particle_colors_rgba"] = colors
    projection = project_execution_plan(_seal(replace(plan, entities=freeze(entities))))
    spec = next(e for e in projection.world_spec.entities if e.path.value == "/fluids/water")
    assert spec.particle_fluid.initial_particle_colors_rgba.shape == (12, 4)
    assert spec.particle_fluid.initial_particle_colors_rgba.dtype == "float32"
    assert spec.particle_fluid.initial_particle_colors_rgba.nested() == tuple(tuple(row) for row in colors)


@pytest.mark.parametrize("colors", [[], [[1, 0, 0, 1]] * 11, [[1, 0, 0]] * 12, [[1.1, 0, 0, 1]] * 12])
def test_per_particle_rgba_rejects_invalid_shape_or_range(plan_factory, colors):
    plan = _with_procedural_entities(plan_factory())
    entities = thaw(plan.entities)
    entities["fluids.water"]["params"]["material"]["particle_colors_rgba"] = colors
    with pytest.raises(RuntimeInvariantError, match="particle_colors_rgba"):
        project_execution_plan(_seal(replace(plan, entities=freeze(entities))))
