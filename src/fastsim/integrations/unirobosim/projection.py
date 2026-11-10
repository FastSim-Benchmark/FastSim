"""Pure, strict lowering from an immutable FastSim Plan to UniRoboSim values."""

from __future__ import annotations

import math
import re
import struct
from dataclasses import dataclass, field, replace
from importlib import import_module
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from fastsim.plan import (
    CompiledObservationDemand,
    ExecutionPlan,
    FrozenDict,
    ResolvedComponent,
    ResourceRecord,
    content_digest,
    thaw,
)
from fastsim.plan._planning_capture_tolerances import validate_locked_planning_capture_tolerances
from fastsim.runtime import (
    BackendObservationProvider,
    EncodedMediaDescriptor,
    EntityId,
    ObservationDescriptor,
    ObservationKey,
    ProviderFailurePolicy,
    RuntimeInvariantError,
    derive_generation_seed,
)

from ._resource_validation import (
    local_provenance_is_lexically_consistent,
    requested_uri_is_canonical,
    streaming_file_sha256,
)
from .aliases import BackendAlias, backend_alias
from .asset_validation import LocalArticulationAssetError, validate_local_articulation_asset

if TYPE_CHECKING:
    from collections.abc import Mapping

    from unirobosim.api import ArrayValue, CameraCalibrationSpec, EntityPath, Pose, WorldSpec

_ENTITY_FIELDS = frozenset(
    {
        "capabilities",
        "component",
        "enabled",
        "id",
        "initial_state",
        "kind",
        "mount",
        "params",
        "pose",
        "resources",
        "scale",
        "semantics",
    }
)
_ENVIRONMENT_OPTIONAL_ENTITY_FIELDS = frozenset({"static"})
_COMPONENT_IDENTITY_FIELDS = frozenset({"identity", "manifest_sha256", "variant", "version"})
_RESOURCE_SEMANTIC_FIELDS = frozenset({"format", "name", "role", "sha256"})
_RESOURCE_SEMANTIC_OPTIONAL_FIELDS = frozenset({"dependencies"})
_RUNTIME_REQUIRED_FIELDS = frozenset(
    {"control_hz", "launch_profile", "physics_hz", "rate_policy", "seed", "sensor_hz"}
)
_RUNTIME_OPTIONAL_FIELDS = frozenset({"physics_activation", "physics_profile", "physics_substeps", "render"})
_RUNTIME_FIELDS = _RUNTIME_REQUIRED_FIELDS | _RUNTIME_OPTIONAL_FIELDS
_RENDER_FIELDS = frozenset({"enable_global_illumination", "enable_ambient_occlusion"})
_PHYSICS_ACTIVATION_FIELDS = frozenset({"hysteresis_m", "mode", "radius_m", "update_hz"})
_PHYSICS_ACTIVATION_CAPABILITY = "physics.activation.proximity@1"
_LAUNCH_PROFILES = frozenset({"visible", "headless", "headless-physics"})
_PHYSICS_PROFILES = frozenset({"accurate", "balanced"})
_MAX_PHYSICS_SUBSTEPS = 64
_CONTROL_FIELDS = frozenset({"default_robot", "precedence"})
_ARTICULATION_REQUIRED_SEMANTIC_FIELDS = frozenset({"groups", "joint_units", "joints"})
_ARTICULATION_OPTIONAL_SEMANTIC_FIELDS = frozenset({"embedded_base_joints", "embedded_binding"})
_PHYSICAL_DECLARATION_SEMANTIC_FIELDS = frozenset({"frames", "links", "planning_frames"})
_NO_CAPABILITIES: frozenset[str] = frozenset()
_BASE_KINEMATIC_MODELS = frozenset({"ackermann", "differential_drive", "holonomic"})
_SUPPORTED_PHYSICAL_KINDS = frozenset(
    {"articulation", "deformable", "environment", "fluid", "object", "robot", "sensor"}
)
_ENTITY_GROUP_BY_KIND = {
    "articulation": "articulations",
    "deformable": "deformables",
    "fluid": "fluids",
    "object": "objects",
    "robot": "robots",
    "sensor": "sensors",
}
# The clean dependency graph intentionally forbids integrations -> api imports.
# Application/CompositionRoot parity tests below this projection boundary prevent
# these compiled service keys from drifting from the public service catalog.
_PLANNING_READ_SERVICE_KEYS = frozenset({"frame.query", "planning.capture", "scene.geometry", "scene.query"})
_PLANNING_SCENE_CAPABILITY = "planning.scene@2"
_RESOURCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_RESOURCE_MEDIA_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9!#$%&'*+.^_`|~-]{0,63}/[a-z0-9][a-z0-9!#$%&'*+.^_`|~-]{0,63}$")
_RESOURCE_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_RESOURCE_SUFFIX_RE = re.compile(r"^\.[a-z0-9][a-z0-9._-]{0,31}$")
_JOINT_POSITION_UNITS = frozenset({"m", "rad"})
_MAX_RESOURCE_PATH_CHARACTERS = 4_096
_MAX_RESOURCE_URI_CHARACTERS = 2_048
_MAX_PARTICLE_FLUID_PARTICLES = 250_000
_MAX_DEFORMABLE_NODES = 250_000
_MAX_CAMERA_PAYLOAD_BYTES = 64 * 1024 * 1024
_CAMERA_MODALITY_BYTES_PER_PIXEL = MappingProxyType({"depth": 4, "normals": 12, "rgb": 3})
_PLANNING_FRAMES_SCHEMA = "fastsim-planning-frames/2"
_COMPOSITE_SCENE_SCHEMA = "fastsim-composite-scene/1"
_COMPOSITE_SCENE_FIELDS = frozenset({"schema", "unbound_rigid_mode"})
_COMPOSITE_UNBOUND_RIGID_MODES = frozenset({"authored", "kinematic", "static"})
_COMPOSITE_UNBOUND_RIGID_CAPABILITY = "scene.composite.unbound-rigid-mode@1"
_EMBEDDED_ENTITY_BINDING_SCHEMA = "fastsim-embedded-entity/1"
_FASTSIM_ARTICULATION_DRIVE_PROFILE_SCHEMA = "fastsim-articulation-drive-profile/1"
_UNIROBOSIM_ARTICULATION_DRIVE_PROFILE_SCHEMA = "unirobosim-articulation-drive-profile/1"
_UNIROBOSIM_ARTICULATION_DRIVE_PROFILE_METADATA_KEY = "unirobosim_articulation_drive_profile"
_PLANNING_FRAME_DECLARATIONS_SCHEMA = "unirobosim.planning-frame-declarations/v2"
_PLANNING_FRAME_KINDS = frozenset({"ee", "reference", "sensor", "tool"})
_PLANNING_FRAME_SOURCE_KINDS = frozenset({"joint", "link", "native_named"})
_PLANNING_FRAME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
_EMBEDDED_LOGICAL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_EMBEDDED_PRIM_SEGMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MAX_PLANNING_FRAME_ENTRIES = 4_096
_MAX_PLANNING_FRAME_TEXT_CODEPOINTS = 512
_MAX_PLANNING_FRAME_NAME_BYTES = 1_024
_MAX_PLANNING_FRAME_TEXT_BYTES = 4_096
_RESOURCE_MEDIA_SUFFIXES = {
    "application/xml": frozenset({".mjcf", ".xml"}),
    "image/jpeg": frozenset({".jpeg", ".jpg"}),
    "image/png": frozenset({".png"}),
    "model/gltf+json": frozenset({".gltf"}),
    "model/gltf-binary": frozenset({".glb"}),
    "model/obj": frozenset({".obj"}),
    "model/stl": frozenset({".stl"}),
    "model/vnd.mujoco.mjcf+xml": frozenset({".mjcf", ".xml"}),
    "model/vnd.urdf+xml": frozenset({".urdf"}),
    "model/vnd.usd": frozenset({".usd", ".usda", ".usdc"}),
}


@dataclass(frozen=True, slots=True)
class ProjectedResource:
    """One exact resolved component resource retained outside public World values."""

    name: str
    role: str
    media_type: str
    local_path: str
    sha256: str
    requested_uri: str
    resolved_uri: str
    cache_hit: bool
    dependencies: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ProjectedPhysicalEntity:
    """Exact FastSim identity/provenance paired with one UniRoboSim EntitySpec."""

    entity_id: str
    entity_kind: str
    path: EntityPath
    component_requested: str
    component_identity: str
    component_version: str
    component_variant: str
    component_digest: str
    component_manifest_source: str
    scale_xyz: tuple[float, float, float]
    resources: tuple[ProjectedResource, ...]
    simulation_resource_name: str | None


@dataclass(frozen=True, slots=True)
class ProjectedParticleFluid:
    """One procedural particle fluid kept outside asset revalidation."""

    entity_id: str
    path: EntityPath
    component_requested: str
    component_identity: str
    component_version: str
    component_variant: str
    component_digest: str
    component_manifest_source: str
    pose: Pose
    particle_count: int
    initial_positions_m: ArrayValue
    initial_velocities_m_s: ArrayValue
    particle_radius_m: float
    rest_density_kg_m3: float
    particle_mass_kg: float
    dynamic_viscosity_pa_s: float
    surface_tension_n_m: float
    color_rgba: tuple[float, float, float, float] | None


@dataclass(frozen=True, slots=True)
class ProjectedDeformable:
    """One procedural surface deformable retained for state validation."""

    entity_id: str
    path: EntityPath
    component_requested: str
    component_identity: str
    component_version: str
    component_variant: str
    component_digest: str
    component_manifest_source: str
    pose: Pose
    node_count: int
    rest_positions_m: ArrayValue
    surface_triangles: ArrayValue
    node_mass_kg: float
    linear_damping_per_s: float
    self_collision: bool
    tetrahedra: ArrayValue | None = None


@dataclass(frozen=True, slots=True)
class _SurfaceDeformableValues:
    position: tuple[float, float, float]
    orientation: tuple[float, float, float, float]
    size_xy_m: tuple[float, float]
    resolution_xy: tuple[int, int]
    node_mass_kg: float
    linear_damping_per_s: float
    self_collision: bool


@dataclass(frozen=True, slots=True)
class ProjectedCamera:
    """One procedural camera kept outside asset revalidation.

    ``pose`` is an environment-local world pose when the EntitySpec has no mount,
    and is parent-link local when a camera mount is present.
    """

    entity_id: str
    path: EntityPath
    component_requested: str
    component_identity: str
    component_version: str
    component_variant: str
    component_digest: str
    component_manifest_source: str
    pose: Pose
    width_px: int
    height_px: int
    modalities: tuple[str, ...]
    horizontal_fov_degrees: float
    near_plane_m: float
    far_plane_m: float
    channels: tuple[ProjectedCameraChannel, ...]
    parent_entity_id: str | None
    parent_link_name: str | None
    calibration: CameraCalibrationSpec | None = None


@dataclass(frozen=True, slots=True)
class ProjectedCameraChannel:
    """One declared FastSim observation channel for a projected camera."""

    key: str
    schema: str
    shape: tuple[int, ...]
    dtype: str
    frame: str
    unit: str


@dataclass(frozen=True, slots=True)
class ProjectedFrameObservation:
    entity_id: str
    name: str
    owner_link: str
    source_name: str
    reference_name: str | None = None
    source_kind: str = "native_named"

    @property
    def prefix(self) -> str:
        base = f"{self.entity_id}.frames.{self.name}"
        return base if self.reference_name is None else f"{base}.relative_to.{self.reference_name}"


@dataclass(frozen=True, slots=True)
class ProjectedEmbeddedBaseJoints:
    """Locked manifest declaration projected onto one physical control group."""

    declaration_id: str
    group: str
    physical_joint_names: tuple[str, str, str]
    units: tuple[str, str, str]
    supported_models: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ProjectedArticulation:
    """Portable Plan identity and named-axis table for one private handle."""

    entity_id: str
    entity_kind: str
    path: EntityPath
    joint_names: tuple[str, ...]
    joint_position_units: tuple[str, ...]
    groups: tuple[tuple[str, tuple[str, ...]], ...]
    embedded_base_joints: ProjectedEmbeddedBaseJoints | None
    component_identity: str
    component_version: str
    component_variant: str
    component_digest: str
    scale_xyz: tuple[float, float, float]
    resources: tuple[ProjectedResource, ...]
    asset_path: str | None
    asset_sha256: str | None
    asset_media_type: str | None
    asset_requested_uri: str | None
    asset_resolved_uri: str | None
    asset_cache_hit: bool | None
    embedded: bool

    def group(self, name: str) -> tuple[str, ...]:
        for candidate, joints in self.groups:
            if candidate == name:
                return joints
        raise KeyError(name)

    @property
    def joint_indices(self) -> Mapping[str, int]:
        return MappingProxyType({name: index for index, name in enumerate(self.joint_names)})

    @property
    def joint_units(self) -> Mapping[str, str]:
        return MappingProxyType(dict(zip(self.joint_names, self.joint_position_units, strict=True)))


@dataclass(frozen=True, slots=True)
class UniRoboSimProjection:
    """Provider-free result safe to construct before Runtime authority exists."""

    plan_digest: str
    plan_content_digest: str
    backend: BackendAlias
    world_spec: WorldSpec
    build_input: object | None
    entities: tuple[ProjectedPhysicalEntity, ...]
    articulations: tuple[ProjectedArticulation, ...]
    deformables: tuple[ProjectedDeformable, ...]
    fluids: tuple[ProjectedParticleFluid, ...]
    cameras: tuple[ProjectedCamera, ...]
    default_entity_id: str | None
    launch_profile: str
    physics_profile: str
    physics_hz: float
    physics_dt_seconds: float
    control_hz: float
    rate_policy: str
    sensor_hz: FrozenDict[str, float]
    initial_generation_seed: int
    planning_reads_demanded: bool
    observation_demand: tuple[str, ...]
    observation_once_channels: tuple[str, ...]
    media_demand: tuple[EncodedMediaDescriptor, ...] = ()
    frame_observations: tuple[ProjectedFrameObservation, ...] = ()
    planning_services_demanded: bool = False
    render_quality: tuple[bool, bool] | None = None
    render_quality_overrides: FrozenDict[str, bool] = field(default_factory=FrozenDict)

    def articulation(self, entity_id: str) -> ProjectedArticulation:
        for articulation in self.articulations:
            if articulation.entity_id == entity_id:
                return articulation
        raise KeyError(entity_id)

    def entity(self, entity_id: str) -> ProjectedPhysicalEntity:
        for entity in self.entities:
            if entity.entity_id == entity_id:
                return entity
        raise KeyError(entity_id)

    def fluid(self, entity_id: str) -> ProjectedParticleFluid:
        for fluid in self.fluids:
            if fluid.entity_id == entity_id:
                return fluid
        raise KeyError(entity_id)

    def deformable(self, entity_id: str) -> ProjectedDeformable:
        for deformable in self.deformables:
            if deformable.entity_id == entity_id:
                return deformable
        raise KeyError(entity_id)

    def camera(self, entity_id: str) -> ProjectedCamera:
        for camera in self.cameras:
            if camera.entity_id == entity_id:
                return camera
        raise KeyError(entity_id)

    def world_spec_dict(self) -> dict[str, Any]:
        return cast(dict[str, Any], self.world_spec.to_dict())


def project_execution_plan(
    plan: ExecutionPlan,
    *,
    base_seed: int | None = None,
    planning_read_demand: bool | None = None,
) -> UniRoboSimProjection:
    """Validate and lower the first real-backend slice without loading a Provider."""

    if not isinstance(plan, ExecutionPlan):
        raise _lowering_error("input must be an immutable ExecutionPlan")
    if plan.schema != "fastsim-execution-plan/2":
        raise _lowering_error("ExecutionPlan.schema must be 'fastsim-execution-plan/2'")
    alias = backend_alias(plan.backend)
    content = content_digest(plan.to_dict(include_digest=False, portable=True))
    if plan.digest != content:
        raise _lowering_error("ExecutionPlan.digest does not match its portable content")
    if not _RUNTIME_REQUIRED_FIELDS.issubset(plan.runtime) or set(plan.runtime) - _RUNTIME_FIELDS:
        raise _lowering_error("ExecutionPlan.runtime has an unsupported shape")
    if set(plan.control) != _CONTROL_FIELDS:
        raise _lowering_error("ExecutionPlan.control has an unsupported shape")
    if not isinstance(plan.plugins, FrozenDict):
        raise _lowering_error("ExecutionPlan.plugins must be an immutable mapping")
    if planning_read_demand is not None and type(planning_read_demand) is not bool:
        raise _lowering_error("planning_read_demand must be boolean or null")
    planning_reads_demanded = (
        _planning_reads_demanded(plan.plugins) if planning_read_demand is None else planning_read_demand
    )

    physics_hz = _positive_float(plan.runtime["physics_hz"], "runtime.physics_hz")
    control_hz = _positive_float(plan.runtime["control_hz"], "runtime.control_hz")
    rate_policy = plan.runtime["rate_policy"]
    if not isinstance(rate_policy, str) or rate_policy not in {"exact", "accumulate"}:
        raise _lowering_error("runtime.rate_policy is unsupported")
    if rate_policy == "exact" and not _integer_ratio(physics_hz, control_hz):
        raise _lowering_error("runtime.physics_hz/control_hz must be an integer for rate_policy=exact")
    sensor_hz = plan.runtime["sensor_hz"]
    if not isinstance(sensor_hz, FrozenDict):
        raise _lowering_error("runtime.sensor_hz must be an immutable mapping")
    canonical_sensor_hz: dict[str, float] = {}
    for channel, raw_rate in sensor_hz.items():
        rate = _positive_float(raw_rate, f"runtime.sensor_hz.{channel}")
        if rate > physics_hz:
            raise _lowering_error(f"runtime.sensor_hz.{channel} cannot exceed runtime.physics_hz")
        if rate_policy == "exact" and not _integer_ratio(physics_hz, rate):
            raise _lowering_error(
                f"runtime.physics_hz/runtime.sensor_hz.{channel} must be an integer for rate_policy=exact"
            )
        canonical_sensor_hz[channel] = rate
    observation_demand = CompiledObservationDemand.from_plan(plan)
    launch_profile = plan.runtime["launch_profile"]
    if not isinstance(launch_profile, str) or launch_profile not in _LAUNCH_PROFILES:
        raise _lowering_error("runtime.launch_profile is unsupported")
    physics_profile = plan.runtime.get("physics_profile", "balanced")
    if not isinstance(physics_profile, str) or physics_profile not in _PHYSICS_PROFILES:
        raise _lowering_error("runtime.physics_profile is unsupported")
    render_overrides = plan.runtime.get("render", FrozenDict())
    if (
        not isinstance(render_overrides, FrozenDict)
        or set(render_overrides) - _RENDER_FIELDS
        or any(type(value) is not bool for value in render_overrides.values())
    ):
        raise _lowering_error("runtime.render must contain only boolean render quality settings")
    if alias.alias == "pybullet":
        alias = replace(
            alias,
            runtime_connection_mode=("gui" if launch_profile == "visible" else "direct"),
        )
    authored_seed = plan.runtime["seed"] if base_seed is None else base_seed
    if not isinstance(authored_seed, int) or isinstance(authored_seed, bool):
        raise _lowering_error("runtime seed must be an integer")
    initial_generation_seed = derive_generation_seed(authored_seed, 1)
    try:
        physics_dt = 1.0 / physics_hz
    except (OverflowError, ValueError, ZeroDivisionError) as error:
        raise _lowering_error("runtime.physics_hz cannot be represented as a finite time step") from error
    if not math.isfinite(physics_dt) or physics_dt <= 0.0:
        raise _lowering_error("runtime.physics_hz cannot be represented as a finite time step")
    authored_physics_substeps = plan.runtime.get("physics_substeps")
    if authored_physics_substeps is not None:
        if type(authored_physics_substeps) is not int or not 1 <= authored_physics_substeps <= _MAX_PHYSICS_SUBSTEPS:
            raise _lowering_error(
                f"runtime.physics_substeps must be an integer in [1, {_MAX_PHYSICS_SUBSTEPS}]"
            )
        if alias.alias != "isaaclab":
            raise _lowering_error("explicit runtime.physics_substeps is currently supported only by isaaclab")
    # Genesis' validated integration baseline is 480 native Hz. The authoring
    # clock remains unchanged; make the backend policy explicit in WorldSpec.
    # Accurate shares this baseline until a finer profile is validated.
    physics_substeps = 1
    if alias.alias == "genesis":
        native_ratio = 480.0 / physics_hz
        if not math.isfinite(native_ratio):
            raise _lowering_error("runtime.physics_hz cannot be represented as a Genesis integration policy")
        physics_substeps = max(1, math.ceil(native_ratio))
    elif authored_physics_substeps is not None:
        physics_substeps = authored_physics_substeps
    physics_activation = _project_physics_activation(plan.runtime.get("physics_activation"), physics_hz=physics_hz)

    physical_inputs = _preflight_physical_entities(plan)
    frame_observations_list: list[ProjectedFrameObservation] = []
    for entity_id, _, raw, _ in physical_inputs:
        declaration = raw["semantics"].get("planning_frames")
        entries = declaration.get("entries", {}) if isinstance(declaration, FrozenDict) else {}
        native = {
            name: entry for name, entry in entries.items()
            if isinstance(entry, FrozenDict) and entry.get("owner_link")
            and isinstance(entry.get("source"), FrozenDict)
            and entry["source"].get("kind") in {"native_named", "link"}
        }
        required_world: set[str] = set()
        relative: list[tuple[str, str]] = []
        for name in native:
            prefix = f"{entity_id}.frames.{name}"
            if any(f"{prefix}.{suffix}" in observation_demand.channels
                   for suffix in ("position", "quaternion_xyzw")):
                required_world.add(name)
            for reference in native:
                if native[name].get("kind") != "ee" or native[reference].get("kind") != "reference":
                    continue
                if any(f"{prefix}.relative_to.{reference}.{suffix}" in observation_demand.channels
                       for suffix in ("position", "quaternion_xyzw")):
                    required_world.update((name, reference))
                    relative.append((name, reference))
        for name in sorted(required_world):
            entry = native[name]
            frame_observations_list.append(ProjectedFrameObservation(
                entity_id, name, entry["owner_link"], entry["source"]["name"],
                source_kind=entry["source"]["kind"]))
        for name, reference in relative:
            entry = native[name]
            frame_observations_list.append(ProjectedFrameObservation(
                entity_id, name, entry["owner_link"], entry["source"]["name"], reference,
                source_kind=entry["source"]["kind"]))
    frame_observations = tuple(frame_observations_list)
    planning_services_demanded = planning_reads_demanded
    planning_reads_demanded = planning_reads_demanded or bool(frame_observations)
    embedded_containers = _preflight_composite_entities(physical_inputs)
    camera_mounts = _preflight_camera_mounts(physical_inputs)
    api = import_module("unirobosim.api")
    paths_by_entity_id: dict[str, EntityPath] = {}
    for entity_id, entity_kind, _, _ in physical_inputs:
        container_id = embedded_containers.get(entity_id)
        if container_id is None:
            paths_by_entity_id[entity_id] = _entity_path(api, entity_id, entity_kind)
            continue
        container_path = paths_by_entity_id.get(container_id)
        if container_path is None:
            container_kind = next(kind for candidate, kind, _, _ in physical_inputs if candidate == container_id)
            container_path = _entity_path(api, container_id, container_kind)
            paths_by_entity_id[container_id] = container_path
        paths_by_entity_id[entity_id] = _embedded_entity_path(
            api,
            container_path=container_path,
            entity_id=entity_id,
            entity_kind=entity_kind,
        )
    entity_specs: list[object] = []
    physical_entities: list[ProjectedPhysicalEntity] = []
    articulations: list[ProjectedArticulation] = []
    deformables: list[ProjectedDeformable] = []
    fluids: list[ProjectedParticleFluid] = []
    cameras: list[ProjectedCamera] = []
    for entity_id, entity_kind, raw_entity, component in physical_inputs:
        path = paths_by_entity_id[entity_id]
        if entity_kind == "deformable":
            deformable, entity_spec = _project_surface_deformable(
                api,
                entity_id,
                path,
                raw_entity,
                component,
            )
            deformables.append(deformable)
            entity_specs.append(entity_spec)
            continue
        if entity_kind == "fluid":
            fluid, entity_spec = _project_particle_fluid(
                api,
                entity_id,
                path,
                raw_entity,
                component,
            )
            fluids.append(fluid)
            entity_specs.append(entity_spec)
            continue
        if entity_kind == "sensor":
            mount_target = camera_mounts[entity_id]
            mount = (
                None
                if mount_target is None
                else api.CameraMountSpec(
                    parent_path=paths_by_entity_id[mount_target[0]],
                    parent_link_name=mount_target[1],
                )
            )
            camera, entity_spec = _project_camera(
                api,
                entity_id,
                path,
                raw_entity,
                component,
                mount=mount,
                mount_target=mount_target,
                paths_by_entity_id=paths_by_entity_id,
            )
            cameras.append(camera)
            entity_specs.append(entity_spec)
            continue
        physical, articulation, entity_spec = _project_physical_entity(
            api,
            alias,
            entity_id,
            entity_kind,
            path,
            raw_entity,
            component,
            paths_by_entity_id=paths_by_entity_id,
            planning_reads_demanded=planning_reads_demanded,
        )
        physical_entities.append(physical)
        if articulation is not None:
            articulations.append(articulation)
        entity_specs.append(entity_spec)

    if physics_activation is not None:
        entity_specs = [
            _apply_physics_activation_entity_policy(api, entity_spec) for entity_spec in entity_specs
        ]

    projected_paths = tuple(
        item.path.value for collection in (physical_entities, deformables, fluids, cameras) for item in collection
    )
    if len(projected_paths) != len(entity_specs) or len(set(projected_paths)) != len(projected_paths):
        raise _lowering_error("projected EntityPath values must be globally unique and complete")

    default_robot = plan.control["default_robot"]
    enabled_robot_ids = frozenset(entity.entity_id for entity in physical_entities if entity.entity_kind == "robot")
    if default_robot is None:
        default_entity_id = None
    elif isinstance(default_robot, str) and f"robots.{default_robot}" in enabled_robot_ids:
        default_entity_id = f"robots.{default_robot}"
    else:
        raise _lowering_error("control.default_robot must name an enabled robot or be null")
    precedence = plan.control["precedence"]
    if not isinstance(precedence, tuple) or any(not isinstance(item, str) for item in precedence):
        raise _lowering_error("control.precedence must be an immutable string tuple")
    if len(set(precedence)) != len(precedence):
        raise _lowering_error("control.precedence must not contain duplicates")
    if any(plugin_name not in plan.plugins for plugin_name in precedence):
        raise _lowering_error("control.precedence names missing plugin instances")

    # Plugins are FastSim application behavior.  CompositionRoot selects them,
    # grants scoped services, and runs them through PluginHost; the backend
    # WorldSpec contains only the physical simulation world.  Do not lower or
    # copy plugin configuration into UniRoboSim metadata or entities here.

    uses_physical_axis_units = any(
        unit != "rad" for articulation in articulations for unit in articulation.joint_position_units
    )
    uses_physical_scale = any(entity.scale_xyz != (1.0, 1.0, 1.0) for entity in physical_entities)
    uses_static_scene = any(entity.entity_kind == "environment" for entity in physical_entities)
    uses_composite_scene = any(
        entity.entity_kind == "environment"
        and _is_composite_semantics(
            next(raw for candidate, _, raw, _ in physical_inputs if candidate == entity.entity_id)["semantics"]
        )
        for entity in physical_entities
    )
    uses_composite_unbound_rigid_mode = any(
        entity_kind == "environment"
        and _is_composite_semantics(raw_entity["semantics"])
        and (_environment_unbound_rigid_mode(raw_entity) != "authored" or physics_activation is not None)
        for _, entity_kind, raw_entity, _ in physical_inputs
    )
    uses_embedded_binding = bool(embedded_containers)
    uses_camera_mount = any(target is not None for target in camera_mounts.values())
    uses_physical_schema = uses_physical_axis_units or uses_physical_scale or uses_static_scene or uses_camera_mount
    required_capabilities = ["profile.core-robotics@1"]
    render_quality = None
    if launch_profile != "headless-physics" and (
        render_overrides or (alias.alias == "isaaclab" and (launch_profile == "visible" or cameras))
    ):
        render_quality = (
            render_overrides.get("enable_global_illumination", True),
            render_overrides.get("enable_ambient_occlusion", True),
        )
        required_capabilities.append("render.quality@1")
    if any(entity.contact_compliance is not None for entity in entity_specs):
        required_capabilities.append("physics.contact.compliant@1")
    if uses_composite_scene:
        required_capabilities.append("scene.composite@1")
    if uses_composite_unbound_rigid_mode:
        required_capabilities.append(_COMPOSITE_UNBOUND_RIGID_CAPABILITY)
    if uses_embedded_binding:
        required_capabilities.append("entity.embedded-binding@1")
    if articulations:
        required_capabilities.append("state.articulation@1")
    if any(articulation.groups for articulation in articulations):
        required_capabilities.append("control.articulation.position@1")
    if any(
        articulation.joint_units[axis] == "m"
        for articulation in articulations
        for _, axes in articulation.groups
        for axis in axes
    ):
        required_capabilities.append("control.articulation.position.axis-units@1")
    if planning_reads_demanded:
        required_capabilities.append(_PLANNING_SCENE_CAPABILITY)
    if frame_observations:
        required_capabilities.append("state.kinematics.selected@1")
    for deformable in deformables:
        capability = "state.deformable.volume@1" if deformable.tetrahedra is not None else "state.deformable.surface@1"
        if capability not in required_capabilities:
            required_capabilities.append(capability)
    if fluids:
        required_capabilities.append("state.fluid.particles@1")
    if cameras:
        required_capabilities.append("sensor.camera@1")
    if any(camera.calibration is not None for camera in cameras):
        required_capabilities.append("sensor.camera.calibrated@1")
    if any(entity.camera is not None and entity.camera.render_exclusions for entity in entity_specs):
        required_capabilities.append("sensor.camera.render-exclusions@1")
    if physics_activation is not None:
        required_capabilities.append(_PHYSICS_ACTIVATION_CAPABILITY)
    for camera in cameras:
        required_capabilities.extend(f"sensor.camera.{modality}@1" for modality in camera.modalities)
    required_capabilities.extend(alias.required_capabilities)
    required_capabilities = list(dict.fromkeys(required_capabilities))
    try:
        build_input = _physical_build_input(api, tuple(physical_entities)) if uses_physical_schema else None
        requirements = tuple(api.CapabilityRequirement(api.CapabilityId(value)) for value in required_capabilities)
        world_metadata: dict[str, object] = {
            "fastsim_plan_digest": plan.digest,
            "fastsim_effective_sha256": plan.effective_sha256,
            "fastsim_authoring_sha256": plan.authoring_sha256,
            "fastsim_backend": plan.backend,
            "fastsim_launch_profile": launch_profile,
            "fastsim_physics_profile": physics_profile,
            "fastsim_initial_generation_seed": initial_generation_seed,
        }
        if alias.alias == "genesis":
            world_metadata["fastsim_physics_integration"] = {
                "policy": "genesis-native-minimum-480hz-v1",
                "requested_profile": physics_profile,
                "effective_profile": "balanced",
                "substeps": physics_substeps,
                "native_time_step_seconds": physics_dt / physics_substeps,
            }
        elif authored_physics_substeps is not None:
            world_metadata["fastsim_physics_integration"] = {
                "policy": "explicit-native-substeps-v1",
                "requested_substeps": authored_physics_substeps,
                "effective_substeps": physics_substeps,
                "world_step_dt_seconds": physics_dt,
                "native_time_step_seconds": physics_dt / physics_substeps,
                "native_integration_hz": physics_hz * physics_substeps,
            }
        if render_quality is not None or "render" in plan.runtime:
            world_metadata["fastsim_render"] = {
                "active": launch_profile != "headless-physics",
                "requested": dict(render_overrides),
                "effective": None if render_quality is None else {
                    "enable_global_illumination": render_quality[0],
                    "enable_ambient_occlusion": render_quality[1],
                },
            }
        if physics_activation is not None:
            world_metadata["fastsim_physics_activation"] = {
                **physics_activation,
                "anchor_paths": sorted(
                    entity.path.value for entity in physical_entities if entity.entity_kind == "robot"
                ),
                "managed_paths": sorted(
                    entity.path.value
                    for entity in physical_entities
                    if entity.entity_kind == "object"
                ),
            }
        connection_options = {}
        declarations = plan.scenario.scene.get("compliant_connections", {})
        if declarations:
            if not hasattr(api, "CompliantConnectionSpec"):
                raise ValueError("UniRoboSim does not support declared compliant connections")
            paths = {entity.entity_id: entity.path for entity in physical_entities}
            connection_options["compliant_connections"] = tuple(
                api.CompliantConnectionSpec(
                    name, paths[value["parent"]], paths[value["child"]],
                    api.Pose(tuple(value["rest_pose"]["xyz_m"]),
                             tuple(value["rest_pose"]["quat_xyzw"])),
                    api.ConnectionProperties(**dict(value["properties"])),
                ) for name, value in sorted(declarations.items())
            )
        world_spec = api.WorldSpec(
            world_id=f"fastsim-{plan.digest[:16]}",
            physics=api.PhysicsSpec(time_step_seconds=physics_dt, substeps=physics_substeps),
            environments=api.EnvironmentSpec(count=1),
            entities=tuple(entity_specs),
            requirements=requirements,
            metadata=api.FrozenMap(world_metadata),
            schema_version=(
                api.COMPOSITE_WORLD_SCHEMA_VERSION
                if uses_composite_scene
                else (api.PHYSICAL_WORLD_SCHEMA_VERSION if uses_physical_schema else api.WORLD_SCHEMA_VERSION)
            ),
            build_resource_manifest_sha256=(None if build_input is None else build_input.manifest.sha256),
            **connection_options,
        )
    except Exception as error:
        detail = str(error).replace("\x00", "")[:2048]
        raise _lowering_error(
            "UniRoboSim WorldSpec construction rejected the validated Plan: "
            f"{type(error).__name__}: {detail or 'no provider detail'}"
        ) from error
    observation_once_channels = tuple(
        sorted(
            f"{camera.entity_id}.{channel.key}"
            for camera in cameras
            for channel in camera.channels
            if channel.key == "camera.intrinsics"
        )
    )
    media_demand, effective_observation_demand = _compiled_media_demand(
        plan,
        alias=alias.alias,
        cameras=tuple(cameras),
        observation_demand=observation_demand.channels,
    )
    return UniRoboSimProjection(
        plan_digest=plan.digest,
        plan_content_digest=content,
        backend=alias,
        world_spec=world_spec,
        build_input=build_input,
        entities=tuple(physical_entities),
        articulations=tuple(articulations),
        deformables=tuple(deformables),
        fluids=tuple(fluids),
        cameras=tuple(cameras),
        default_entity_id=default_entity_id,
        launch_profile=launch_profile,
        physics_profile=physics_profile,
        physics_hz=physics_hz,
        physics_dt_seconds=physics_dt,
        control_hz=control_hz,
        rate_policy=rate_policy,
        sensor_hz=FrozenDict(canonical_sensor_hz),
        initial_generation_seed=initial_generation_seed,
        planning_reads_demanded=planning_reads_demanded,
        observation_demand=effective_observation_demand,
        media_demand=media_demand,
        frame_observations=frame_observations,
        planning_services_demanded=planning_services_demanded,
        observation_once_channels=observation_once_channels,
        render_quality=render_quality,
        render_quality_overrides=render_overrides,
    )


def _compiled_media_demand(
    plan: ExecutionPlan,
    *,
    alias: str,
    cameras: tuple[ProjectedCamera, ...],
    observation_demand: tuple[str, ...],
) -> tuple[tuple[EncodedMediaDescriptor, ...], tuple[str, ...]]:
    """Lower authorized JPEG demand and retain raw RGB for every other consumer."""

    if alias != "isaaclab":
        return (), observation_demand
    camera_by_channel = {f"{camera.entity_id}.camera.rgb": camera for camera in cameras}
    media_by_instance: dict[str, set[str]] = {}
    descriptors: dict[str, EncodedMediaDescriptor] = {}
    for instance, plugin in sorted(plan.plugins.items()):
        if not isinstance(plugin, FrozenDict):
            raise _lowering_error("compiled plugin record must be immutable")
        requirements = plugin.get("requirements")
        if not isinstance(requirements, FrozenDict):
            raise _lowering_error("compiled plugin requirements must be immutable")
        raw_items = requirements.get("media_demand")
        if raw_items is None:
            continue
        access = plugin.get("access")
        if not isinstance(access, FrozenDict):
            raise _lowering_error("compiled media demand requires immutable requirements and access")
        services = access.get("services")
        observe = access.get("observe")
        if not isinstance(services, tuple) or not isinstance(observe, tuple):
            raise _lowering_error("compiled media access is malformed")
        if "media" not in services:
            continue
        if not isinstance(raw_items, tuple):
            raise _lowering_error("compiled media demand must be an immutable tuple")
        for raw in raw_items:
            if not isinstance(raw, FrozenDict):
                raise _lowering_error("compiled media demand item must be immutable")
            item = thaw(raw)
            source = item.get("source_channel")
            camera = camera_by_channel.get(source) if isinstance(source, str) and source in observe else None
            if camera is None:
                raise _lowering_error("compiled media demand source is not an authorized projected RGB camera")
            calibration = _camera_calibration_provenance(camera)
            descriptor = EncodedMediaDescriptor(
                alias=str(item.get("alias")),
                source_channel=source,
                entity_id=camera.entity_id,
                width_px=camera.width_px,
                height_px=camera.height_px,
                media_type=str(item.get("media_type")),
                encoding=str(item.get("encoding")),
                quality=cast(int, item.get("quality")),
                color_space=str(item.get("color_space")),
                chroma_subsampling=cast(str, item.get("chroma_subsampling")),
                calibration_digest=str(calibration["calibration_digest"]),
                required=cast(bool, item.get("required")),
                attributes={
                    "backend_alias": alias,
                    "distortion_model": str(calibration["distortion_model"]),
                    "far_plane_m": float(calibration["far_plane_m"]),
                    "horizontal_fov_degrees": float(calibration["horizontal_fov_degrees"]),
                    "near_plane_m": float(calibration["near_plane_m"]),
                    "optical_frame_convention": str(calibration["optical_frame_convention"]),
                    "pixel_convention": str(calibration["pixel_convention"]),
                    "projection_model": str(calibration["projection_model"]),
                    # Encoded media attributes are flat scalar facts. Full K and
                    # rational coefficients live in calibration observation provenance.
                    **({"calibration_precision": calibration["calibration_precision"]}
                       if "calibration_precision" in calibration else {}),
                },
            )
            previous = descriptors.get(source)
            if previous is not None and previous != descriptor:
                raise _lowering_error("compiled media consumers request conflicting products for one camera")
            descriptors[source] = descriptor
            media_by_instance.setdefault(instance, set()).add(source)

    if not descriptors:
        return (), observation_demand
    raw_consumers: dict[str, set[str]] = {}
    for instance, plugin in sorted(plan.plugins.items()):
        requirements = plugin.get("requirements")
        access = plugin.get("access")
        if not isinstance(requirements, FrozenDict) or not isinstance(access, FrozenDict):
            continue
        declared = requirements.get("observation_demand")
        observe = access.get("observe")
        if not isinstance(declared, tuple) or not isinstance(observe, tuple):
            continue
        for channel in set(declared) & set(observe):
            if channel not in media_by_instance.get(instance, set()):
                raw_consumers.setdefault(channel, set()).add(instance)
    effective = tuple(
        channel
        for channel in observation_demand
        if channel not in descriptors or raw_consumers.get(channel)
    )
    return tuple(sorted(descriptors.values(), key=lambda item: item.alias)), effective


def _planning_reads_demanded(plugins: FrozenDict[str, Any]) -> bool:
    """Derive demand from every exact locked requirement/access intersection."""

    demanded = False
    for plugin in plugins.values():
        if type(plugin) is not FrozenDict:
            raise _lowering_error("compiled plugin record must be immutable")
        requirements = _compiled_service_tuple(plugin, "requirements")
        access = _compiled_service_tuple(plugin, "access")
        if _PLANNING_READ_SERVICE_KEYS.intersection(requirements, access):
            demanded = True
    return demanded


def _preflight_physical_entities(
    plan: ExecutionPlan,
) -> tuple[tuple[str, str, FrozenDict[str, Any], ResolvedComponent], ...]:
    """Validate every projected resource tuple before any resource I/O can occur."""

    result: list[tuple[str, str, FrozenDict[str, Any], ResolvedComponent]] = []
    for entity_id, raw_entity in sorted(plan.entities.items()):
        if not isinstance(raw_entity, FrozenDict):
            raise _lowering_error(f"entity {entity_id!r} must be an immutable mapping")
        allowed_fields = _ENTITY_FIELDS | (
            _ENVIRONMENT_OPTIONAL_ENTITY_FIELDS if raw_entity.get("kind") == "environment" else frozenset()
        )
        if not _ENTITY_FIELDS <= set(raw_entity) <= allowed_fields:
            raise _lowering_error(f"entity {entity_id!r} has an unsupported compiled shape")
        enabled = raw_entity["enabled"]
        if not isinstance(enabled, bool):
            raise _lowering_error(f"entity {entity_id!r} enabled flag must be boolean")
        if not enabled:
            continue
        if raw_entity["id"] != entity_id:
            raise _lowering_error(f"entity key {entity_id!r} differs from its compiled ID")
        entity_kind = raw_entity["kind"]
        if entity_kind == "environment" and not isinstance(raw_entity.get("static", True), bool):
            raise _lowering_error(f"entity {entity_id!r} static flag must be boolean")
        if not isinstance(entity_kind, str) or entity_kind not in _SUPPORTED_PHYSICAL_KINDS:
            raise _lowering_error(f"enabled entity {entity_id!r} kind is not supported by the physical projection")
        component = _join_component(plan, raw_entity, entity_id)
        for index, resource in enumerate(component.resources):
            _validate_resource_descriptor(resource, index=index)
            _validate_local_resource_provenance(resource, index=index)
        if entity_kind == "deformable":
            _preflight_surface_deformable(entity_id, raw_entity, component)
        elif entity_kind == "fluid":
            _preflight_particle_fluid(entity_id, raw_entity, component)
        elif entity_kind == "sensor":
            _preflight_camera(entity_id, raw_entity, component)
        result.append((entity_id, entity_kind, raw_entity, component))
    return tuple(result)


def _preflight_composite_entities(
    physical_inputs: tuple[tuple[str, str, FrozenDict[str, Any], ResolvedComponent], ...],
) -> dict[str, str]:
    """Validate locked composite/binding relationships without importing Core."""

    by_id = {
        entity_id: (entity_kind, entity, component) for entity_id, entity_kind, entity, component in physical_inputs
    }
    composite_ids = {
        entity_id
        for entity_id, entity_kind, entity, _ in physical_inputs
        if entity_kind == "environment" and _is_composite_semantics(entity["semantics"])
    }
    if len(composite_ids) > 1:
        raise _lowering_error("a World may contain at most one composite environment")
    result: dict[str, str] = {}
    for entity_id, entity_kind, entity, component in physical_inputs:
        semantics = entity["semantics"]
        binding = semantics.get("embedded_binding") if isinstance(semantics, FrozenDict) else None
        if binding is None:
            continue
        if entity_kind not in {"object", "articulation", "robot"}:
            raise _lowering_error(f"entity {entity_id!r} embedded_binding requires a physical entity kind")
        if component.resources:
            raise _lowering_error(f"entity {entity_id!r} embedded articulation must not declare asset resources")
        if not isinstance(binding, FrozenDict):
            raise _lowering_error(f"entity {entity_id!r} embedded_binding must be an immutable mapping")
        container_id = binding.get("container_entity_id")
        if not isinstance(container_id, str) or not container_id:
            raise _lowering_error(f"entity {entity_id!r} embedded_binding container_entity_id is invalid")
        container = by_id.get(container_id)
        if container is None or container[0] != "environment" or container_id not in composite_ids:
            raise _lowering_error(f"entity {entity_id!r} embedded_binding must name the enabled composite environment")
        result[entity_id] = container_id
    return result


def _is_composite_semantics(value: object) -> bool:
    if not isinstance(value, FrozenDict):
        return False
    marker = value.get("composite")
    if not isinstance(marker, FrozenDict) or marker.get("schema") != _COMPOSITE_SCENE_SCHEMA:
        return False
    if set(marker) - _COMPOSITE_SCENE_FIELDS:
        raise _lowering_error("composite scene semantics contain unsupported fields")
    mode = marker.get("unbound_rigid_mode", "authored")
    if type(mode) is not str or mode not in _COMPOSITE_UNBOUND_RIGID_MODES:
        raise _lowering_error("composite scene unbound_rigid_mode must be authored, kinematic, or static")
    return True


def _composite_unbound_rigid_mode(value: object) -> str:
    if not _is_composite_semantics(value):
        return "authored"
    assert isinstance(value, FrozenDict)
    marker = value["composite"]
    assert isinstance(marker, FrozenDict)
    mode = marker.get("unbound_rigid_mode", "authored")
    assert isinstance(mode, str)
    return mode


def _environment_unbound_rigid_mode(entity: FrozenDict[str, Any]) -> str:
    """Map the human-facing Environment switch to the composite backend mode."""

    if "static" not in entity:
        return _composite_unbound_rigid_mode(entity["semantics"])
    static = entity.get("static", True)
    if not isinstance(static, bool):
        raise _lowering_error("compiled environment static flag must be boolean")
    return "static" if static else "authored"


def _preflight_camera_mounts(
    physical_inputs: tuple[tuple[str, str, FrozenDict[str, Any], ResolvedComponent], ...],
) -> dict[str, tuple[str, str | None] | None]:
    """Resolve exact locked camera mounts before importing the UniRoboSim API."""

    by_id = {
        entity_id: (entity_kind, entity, component) for entity_id, entity_kind, entity, component in physical_inputs
    }
    result: dict[str, tuple[str, str | None] | None] = {}
    for entity_id, entity_kind, entity, _ in physical_inputs:
        if entity_kind != "sensor":
            continue
        mount = entity["mount"]
        if mount is None:
            result[entity_id] = None
            continue
        if type(mount) is not str or not mount:
            raise _lowering_error(f"entity {entity_id!r} camera mount must be a non-empty semantic path string")
        parts = mount.split(".")
        if len(parts) in {1, 3}:
            robot_name = parts[0]
            remainder = parts[1:]
        elif len(parts) in {2, 4} and parts[0] == "robots":
            robot_name = parts[1]
            remainder = parts[2:]
        else:
            raise _lowering_error(f"entity {entity_id!r} camera mount must target a robot root or robot link")
        if not robot_name:
            raise _lowering_error(f"entity {entity_id!r} camera mount must name a robot")
        parent_entity_id = f"robots.{robot_name}"
        parent = by_id.get(parent_entity_id)
        if parent is None or parent[0] != "robot":
            raise _lowering_error(f"entity {entity_id!r} camera mount must target an enabled robot")
        parent_link_name: str | None = None
        if remainder:
            if len(remainder) != 2 or remainder[0] != "links" or not remainder[1]:
                raise _lowering_error(f"entity {entity_id!r} camera mount must target a robot root or robot link")
            parent_link_name = remainder[1]
            links = parent[2].semantics.get("links")
            if type(links) is not tuple or parent_link_name not in links:
                raise _lowering_error(
                    f"entity {entity_id!r} camera mount link {parent_link_name!r} is not declared by the robot"
                )
        result[entity_id] = (parent_entity_id, parent_link_name)
    return result


def _compiled_service_tuple(plugin: FrozenDict[str, Any], section_name: str) -> tuple[str, ...]:
    section = plugin.get(section_name)
    if type(section) is not FrozenDict:
        raise _lowering_error(f"compiled plugin {section_name} must be immutable")
    if "services" not in section:
        return ()
    services = section.get("services")
    if type(services) is not tuple or any(type(item) is not str for item in services):
        raise _lowering_error(f"compiled plugin {section_name}.services must be an immutable string tuple")
    return cast(tuple[str, ...], services)


def observation_providers(projection: UniRoboSimProjection) -> tuple[BackendObservationProvider, ...]:
    """Create pinned descriptors without entry-point discovery or Provider calls."""

    if not isinstance(projection, UniRoboSimProjection):
        raise TypeError("projection must be UniRoboSimProjection")
    providers: list[BackendObservationProvider] = []
    demanded = frozenset(projection.observation_demand)
    if projection.default_entity_id is not None:
        providers.extend(
            provider
            for provider in _articulation_observation_providers(projection)
            if not demanded or provider.descriptor.key.value in demanded
        )
    for frame in projection.frame_observations:
        for suffix, size, unit in (("position", 3, "m"), ("quaternion_xyzw", 4, "dimensionless")):
            key = f"{frame.prefix}.{suffix}"
            if key not in demanded:
                continue
            providers.append(
                BackendObservationProvider(
                    ObservationDescriptor(
                        key=ObservationKey(key),
                        entity_id=EntityId(frame.entity_id),
                        schema=f"frame.{suffix}@1",
                        shape=(size,),
                        dtype="float64",
                        frame=("world" if frame.reference_name is None else
                               f"{frame.entity_id}.frames.{frame.reference_name}"),
                        unit=unit,
                        provider=projection.backend.provider_id,
                        provider_version=projection.backend.provider_version,
                        required=True,
                        failure_policy=ProviderFailurePolicy.FAIL_RUNTIME,
                        max_age_ticks=0,
                        provenance={
                            "plan_digest": projection.plan_digest,
                            "owner_link": frame.owner_link,
                            "frame_name": frame.name,
                            "reference_frame": frame.reference_name or "world",
                            "source_kind": frame.source_kind,
                            "source_name": frame.source_name,
                            "quaternion_order": "xyzw",
                        },
                    )
                )
            )
    for camera in projection.cameras:
        calibration_provenance = _camera_calibration_provenance(camera)
        for channel in camera.channels:
            key = f"{camera.entity_id}.{channel.key}"
            if key not in demanded:
                continue
            providers.append(
                BackendObservationProvider(
                    ObservationDescriptor(
                        key=ObservationKey(key),
                        entity_id=EntityId(camera.entity_id),
                        schema=channel.schema,
                        shape=channel.shape,
                        dtype=channel.dtype,
                        frame=channel.frame,
                        unit=channel.unit,
                        provider=projection.backend.provider_id,
                        provider_version=projection.backend.provider_version,
                        required=True,
                        failure_policy=ProviderFailurePolicy.FAIL_RUNTIME,
                        max_age_ticks=(2**63 - 1 if channel.key == "camera.intrinsics" else 0),
                        provenance={
                            "backend_alias": projection.backend.alias,
                            "channel_key": channel.key,
                            "contract_version": projection.backend.contract_version,
                            "plan_digest": projection.plan_digest,
                            **calibration_provenance,
                        },
                    )
                )
            )
    return tuple(providers)


def _articulation_observation_providers(
    projection: UniRoboSimProjection,
) -> tuple[BackendObservationProvider, ...]:
    assert projection.default_entity_id is not None
    articulation = projection.articulation(projection.default_entity_id)
    common: dict[str, Any] = {
        "entity_id": EntityId(articulation.entity_id),
        "dtype": "float64",
        "frame": "none",
        "provider": projection.backend.provider_id,
        "provider_version": projection.backend.provider_version,
        "required": True,
        "failure_policy": ProviderFailurePolicy.FAIL_RUNTIME,
        "max_age_ticks": 0,
        "provenance": {
            "backend_alias": projection.backend.alias,
            "contract_version": projection.backend.contract_version,
            "plan_digest": projection.plan_digest,
        },
    }
    units = articulation.joint_position_units
    if len(set(units)) == 1:
        position_unit = units[0]
        return (
            BackendObservationProvider(
                ObservationDescriptor(
                    key=ObservationKey("robot.joint_position"),
                    schema="robot.joint-position@1",
                    shape=(len(articulation.joint_names),),
                    unit=position_unit,
                    **common,
                )
            ),
            BackendObservationProvider(
                ObservationDescriptor(
                    key=ObservationKey("robot.joint_velocity"),
                    schema="robot.joint-velocity@1",
                    shape=(len(articulation.joint_names),),
                    unit=_velocity_unit(position_unit),
                    **common,
                )
            ),
        )

    providers: list[BackendObservationProvider] = []
    for index, (joint, position_unit) in enumerate(
        zip(articulation.joint_names, articulation.joint_position_units, strict=True)
    ):
        axis_provenance = {
            **cast(dict[str, object], common["provenance"]),
            "joint_index": index,
            "joint_name": joint,
            "joint_position_unit": position_unit,
        }
        providers.extend(
            (
                BackendObservationProvider(
                    ObservationDescriptor(
                        key=ObservationKey(f"robot.joint_position.{joint}"),
                        schema="robot.joint-position-axis@1",
                        shape=(1,),
                        unit=position_unit,
                        **{**common, "provenance": axis_provenance},
                    )
                ),
                BackendObservationProvider(
                    ObservationDescriptor(
                        key=ObservationKey(f"robot.joint_velocity.{joint}"),
                        schema="robot.joint-velocity-axis@1",
                        shape=(1,),
                        unit=_velocity_unit(position_unit),
                        **{**common, "provenance": axis_provenance},
                    )
                ),
            )
        )
    return tuple(providers)


def _camera_calibration_provenance(camera: ProjectedCamera) -> dict[str, object]:
    calibration = {
        "distortion_model": "none",
        "distortion_parameters": (),
        "far_plane_m": camera.far_plane_m,
        "height_px": camera.height_px,
        "horizontal_fov_degrees": camera.horizontal_fov_degrees,
        "near_plane_m": camera.near_plane_m,
        "optical_frame_convention": "opencv",
        "parent_entity_id": camera.parent_entity_id,
        "parent_link_name": camera.parent_link_name,
        "pixel_convention": "center",
        "projection_model": "pinhole",
        "pose_orientation_xyzw": camera.pose.orientation_xyzw,
        "pose_position_m": camera.pose.position,
        "width_px": camera.width_px,
    }
    if camera.calibration is not None:
        calibration.update(
            projection_model="opencv_pinhole",
            distortion_model="rational8",
            calibration_precision="usd-float32",
            distortion_parameters=camera.calibration.distortion_coefficients,
            intrinsics=camera.calibration.intrinsics,
        )
        optics = {
            name: getattr(camera.calibration, name)
            for name in (
                "focal_length", "focus_distance", "horizontal_aperture",
                "vertical_aperture", "fisheye_resolution_budget"
            )
            if getattr(camera.calibration, name) is not None
        }
        if optics:
            calibration["native_optics"] = optics
    if camera.parent_entity_id is not None:
        calibration["pose_reference"] = "parent_link"
        calibration["extrinsics_mode"] = "dynamic"
    calibration["calibration_digest"] = content_digest(calibration)
    return calibration


def _join_component(plan: ExecutionPlan, entity: FrozenDict[str, Any], entity_id: str) -> ResolvedComponent:
    identity = entity["component"]
    if not isinstance(identity, FrozenDict) or set(identity) != _COMPONENT_IDENTITY_FIELDS:
        raise _lowering_error(f"entity {entity_id!r} has an invalid component identity")
    key = (
        identity["identity"],
        identity["version"],
        identity["variant"],
        identity["manifest_sha256"],
    )
    matches = tuple(
        component
        for component in plan.components
        if (component.identity, component.version, component.variant, component.manifest_sha256) == key
    )
    if len(matches) != 1:
        raise _lowering_error(f"entity {entity_id!r} must join exactly one component record")
    component = matches[0]
    _validate_component_resource_shape(component.resources)
    resources = entity["resources"]
    if not isinstance(resources, tuple) or any(
        not isinstance(resource, FrozenDict)
        or not _RESOURCE_SEMANTIC_FIELDS.issubset(resource)
        or set(resource) - _RESOURCE_SEMANTIC_FIELDS - _RESOURCE_SEMANTIC_OPTIONAL_FIELDS
        for resource in resources
    ):
        raise _lowering_error(f"entity {entity_id!r} resource projection differs from its component")
    expected_resources = tuple(resource.to_scenario_dict() for resource in component.resources)
    actual_resources = tuple(thaw(resource) for resource in resources)
    if actual_resources != expected_resources:
        raise _lowering_error(f"entity {entity_id!r} resource projection differs from its component")
    if thaw(entity["semantics"]) != thaw(component.semantics):
        raise _lowering_error(f"entity {entity_id!r} semantics differ from its component")
    return component


def _entity_path(api: Any, entity_id: str, entity_kind: str) -> EntityPath:
    if entity_kind == "environment":
        if entity_id != "environment":
            raise _lowering_error(f"environment entity ID {entity_id!r} must be exactly 'environment'")
        value = "/environment"
    else:
        group = _ENTITY_GROUP_BY_KIND[entity_kind]
        prefix = f"{group}."
        if not entity_id.startswith(prefix):
            raise _lowering_error(f"entity {entity_id!r} kind {entity_kind!r} does not match its compiled group")
        name = entity_id.removeprefix(prefix)
        if not name or "." in name or "/" in name:
            raise _lowering_error(f"entity ID {entity_id!r} cannot map to an EntityPath")
        value = f"/{group}/{name}"
    try:
        return cast("EntityPath", api.EntityPath(value))
    except Exception as error:
        raise _lowering_error(f"entity ID {entity_id!r} cannot map to an EntityPath") from error


def _embedded_entity_path(
    api: Any,
    *,
    container_path: EntityPath,
    entity_id: str,
    entity_kind: str,
) -> EntityPath:
    group = _ENTITY_GROUP_BY_KIND.get(entity_kind)
    if group is None:
        raise _lowering_error(f"embedded entity {entity_id!r} kind is unsupported")
    prefix = f"{group}."
    if not entity_id.startswith(prefix):
        raise _lowering_error(f"embedded entity {entity_id!r} does not match kind {entity_kind!r}")
    name = entity_id.removeprefix(prefix)
    if not name or "." in name or "/" in name:
        raise _lowering_error(f"embedded entity ID {entity_id!r} cannot map to an EntityPath")
    try:
        return cast("EntityPath", api.EntityPath(f"{container_path.value}/{group}/{name}"))
    except Exception as error:
        raise _lowering_error(f"embedded entity ID {entity_id!r} cannot map to an EntityPath") from error


def _preflight_procedural_entity(
    entity_id: str,
    entity_kind: str,
    entity: FrozenDict[str, Any],
    component: ResolvedComponent,
    *,
    allow_mount: bool = False,
    allowed_capabilities: frozenset[str] = _NO_CAPABILITIES,
) -> tuple[tuple[float, float, float], tuple[float, float, float, float]]:
    """Validate shared zero-resource intent without importing UniRoboSim."""

    if component.kind != entity_kind:
        raise _lowering_error(
            f"entity {entity_id!r} component kind {component.kind!r} differs from entity kind {entity_kind!r}"
        )
    capabilities = entity["capabilities"]
    if (
        not isinstance(capabilities, tuple)
        or any(type(value) is not str for value in capabilities)
        or frozenset(capabilities) != frozenset(component.capabilities)
        or frozenset(capabilities) - allowed_capabilities
    ):
        raise _lowering_error(f"entity {entity_id!r} FastSim capabilities are not mapped by the procedural projection")
    if component.requires:
        raise _lowering_error(
            f"entity {entity_id!r} component requirements are not mapped by the procedural projection"
        )
    if entity["mount"] is not None and not allow_mount:
        raise _lowering_error(f"entity {entity_id!r} mount cannot be represented")
    if component.resources or entity["resources"]:
        raise _lowering_error(f"entity {entity_id!r} procedural component must have zero resources")
    _validate_component_resource_set(component.resources)
    initial_state = entity["initial_state"]
    if not isinstance(initial_state, FrozenDict) or initial_state:
        raise _lowering_error(f"entity {entity_id!r} procedural initial_state must be empty")
    scale_values = _finite_vector(entity["scale"], 3, f"entity {entity_id!r} scale")
    if scale_values != (1.0, 1.0, 1.0):
        raise _lowering_error(f"entity {entity_id!r} non-unit scale cannot be represented by UniRoboSim EntitySpec")
    pose = entity["pose"]
    if not isinstance(pose, FrozenDict) or set(pose) != {"quat_xyzw", "xyz_m"}:
        raise _lowering_error(f"entity {entity_id!r} pose has an unsupported shape")
    position_values = _finite_vector(pose["xyz_m"], 3, f"entity {entity_id!r} pose.xyz_m")
    orientation_values = _finite_vector(pose["quat_xyzw"], 4, f"entity {entity_id!r} pose.quat_xyzw")
    if not math.isclose(sum(value * value for value in orientation_values), 1.0, rel_tol=1e-12, abs_tol=1e-12):
        raise _lowering_error(f"entity {entity_id!r} pose.quat_xyzw must have unit norm")
    position = (position_values[0], position_values[1], position_values[2])
    orientation = (
        orientation_values[0],
        orientation_values[1],
        orientation_values[2],
        orientation_values[3],
    )
    return position, orientation


def _preflight_surface_deformable(
    entity_id: str,
    entity: FrozenDict[str, Any],
    component: ResolvedComponent,
) -> _SurfaceDeformableValues | _VolumeDeformableValues:
    semantics = entity.get("semantics")
    if isinstance(semantics, FrozenDict) and semantics.get("model") == "volume_deformable":
        return _preflight_volume_deformable(entity_id, entity, component)
    position, orientation = _preflight_procedural_entity(
        entity_id,
        "deformable",
        entity,
        component,
        allowed_capabilities=frozenset({"soft_body"}),
    )
    semantics = entity["semantics"]
    if not isinstance(semantics, FrozenDict) or set(semantics) != {"model"}:
        raise _lowering_error(f"entity {entity_id!r} deformable semantics must contain only model")
    if semantics["model"] != "surface_deformable":
        raise _lowering_error(f"entity {entity_id!r} semantics.model must be 'surface_deformable'")
    params = entity["params"]
    if not isinstance(params, FrozenDict) or set(params) != {"material", "source"}:
        raise _lowering_error(f"entity {entity_id!r} params must contain exactly source and material")
    source = params["source"]
    if not isinstance(source, FrozenDict) or set(source) != {"resolution_xy", "size_xy_m", "type"}:
        raise _lowering_error(
            f"entity {entity_id!r} params.source must contain exactly type, size_xy_m, and resolution_xy"
        )
    if source["type"] != "surface_grid":
        raise _lowering_error(f"entity {entity_id!r} params.source.type must be 'surface_grid'")
    size_values = _finite_vector(source["size_xy_m"], 2, f"entity {entity_id!r} params.source.size_xy_m")
    if any(value <= 0.0 for value in size_values):
        raise _lowering_error(f"entity {entity_id!r} params.source.size_xy_m values must be positive")
    resolution = source["resolution_xy"]
    if (
        not isinstance(resolution, tuple)
        or len(resolution) != 2
        or any(type(value) is not int or value < 2 for value in resolution)
    ):
        raise _lowering_error(
            f"entity {entity_id!r} params.source.resolution_xy must contain two integers of at least 2"
        )
    resolution_xy = (resolution[0], resolution[1])
    node_count = resolution_xy[0] * resolution_xy[1]
    if node_count > _MAX_DEFORMABLE_NODES:
        raise _lowering_error(
            f"entity {entity_id!r} generated deformable node count exceeds {_MAX_DEFORMABLE_NODES}"
        )

    material = params["material"]
    allowed_material = {
        "density_kg_m3",
        "linear_damping_per_s",
        "node_mass_kg",
        "self_collision",
        "thickness_m",
    }
    if not isinstance(material, FrozenDict) or "density_kg_m3" not in material or set(material) - allowed_material:
        raise _lowering_error(
            f"entity {entity_id!r} params.material requires density_kg_m3 and supports only thickness_m, "
            "node_mass_kg, linear_damping_per_s, and self_collision"
        )
    density = _positive_float(material["density_kg_m3"], f"entity {entity_id!r} params.material.density_kg_m3")
    thickness = _positive_float(material.get("thickness_m", 0.002), f"entity {entity_id!r} params.material.thickness_m")
    if "node_mass_kg" in material:
        node_mass = _positive_float(material["node_mass_kg"], f"entity {entity_id!r} params.material.node_mass_kg")
    else:
        try:
            node_mass = density * size_values[0] * size_values[1] * thickness / node_count
        except OverflowError as error:
            raise _lowering_error(f"entity {entity_id!r} derived node mass cannot be represented") from error
        if not math.isfinite(node_mass) or node_mass <= 0.0:
            raise _lowering_error(f"entity {entity_id!r} derived node mass cannot be represented")
    damping = _nonnegative_float(
        material.get("linear_damping_per_s", 0.0),
        f"entity {entity_id!r} params.material.linear_damping_per_s",
    )
    self_collision = material.get("self_collision", False)
    if type(self_collision) is not bool:
        raise _lowering_error(f"entity {entity_id!r} params.material.self_collision must be boolean")
    return _SurfaceDeformableValues(
        position=position,
        orientation=orientation,
        size_xy_m=(size_values[0], size_values[1]),
        resolution_xy=resolution_xy,
        node_mass_kg=node_mass,
        linear_damping_per_s=damping,
        self_collision=self_collision,
    )


def _preflight_particle_fluid(
    entity_id: str,
    entity: FrozenDict[str, Any],
    component: ResolvedComponent,
) -> tuple[
    tuple[float, float, float],
    tuple[float, float, float, float],
    tuple[float, float, float],
    tuple[int, int, int],
    float,
    float,
    float,
    float,
    tuple[float, float, float, float] | None,
]:
    position, orientation = _preflight_procedural_entity(entity_id, "fluid", entity, component)
    semantics = entity["semantics"]
    if not isinstance(semantics, FrozenDict) or set(semantics) != {"model"}:
        raise _lowering_error(f"entity {entity_id!r} fluid semantics must contain only model")
    if semantics["model"] != "particle_fluid":
        raise _lowering_error(f"entity {entity_id!r} semantics.model must be 'particle_fluid'")
    params = entity["params"]
    if not isinstance(params, FrozenDict) or set(params) != {"material", "source"}:
        raise _lowering_error(f"entity {entity_id!r} params must contain exactly source and material")
    source = params["source"]
    if not isinstance(source, FrozenDict) or set(source) != {"max_xyz_m", "min_xyz_m", "spacing_m", "type"}:
        raise _lowering_error(
            f"entity {entity_id!r} params.source must contain exactly type, min_xyz_m, max_xyz_m, and spacing_m"
        )
    if source["type"] != "box_grid":
        raise _lowering_error(f"entity {entity_id!r} params.source.type must be 'box_grid'")
    minimum_values = _finite_vector(source["min_xyz_m"], 3, f"entity {entity_id!r} params.source.min_xyz_m")
    maximum_values = _finite_vector(source["max_xyz_m"], 3, f"entity {entity_id!r} params.source.max_xyz_m")
    minimum = (minimum_values[0], minimum_values[1], minimum_values[2])
    maximum = (maximum_values[0], maximum_values[1], maximum_values[2])
    if any(upper <= lower for lower, upper in zip(minimum, maximum, strict=True)):
        raise _lowering_error(
            f"entity {entity_id!r} params.source.max_xyz_m must be greater than min_xyz_m on every axis"
        )
    spacing = _positive_float(source["spacing_m"], f"entity {entity_id!r} params.source.spacing_m")
    counts = _box_grid_counts(entity_id, minimum, maximum, spacing)

    material = params["material"]
    required_material_fields = {
        "density_kg_m3",
        "dynamic_viscosity_pa_s",
        "surface_tension_n_m",
    }
    if (
        not isinstance(material, FrozenDict)
        or not required_material_fields.issubset(material)
        or not set(material).issubset(
            required_material_fields | {"color_rgba", "particle_radius_m", "particle_colors_rgba"}
        )
    ):
        raise _lowering_error(
            f"entity {entity_id!r} params.material must contain density_kg_m3, "
            "dynamic_viscosity_pa_s, surface_tension_n_m, and optional color_rgba, "
            "particle_radius_m or particle_colors_rgba"
        )
    if "particle_radius_m" in material:
        _positive_float(material["particle_radius_m"], f"entity {entity_id!r} params.material.particle_radius_m")
    density = _positive_float(material["density_kg_m3"], f"entity {entity_id!r} params.material.density_kg_m3")
    viscosity = _nonnegative_float(
        material["dynamic_viscosity_pa_s"],
        f"entity {entity_id!r} params.material.dynamic_viscosity_pa_s",
    )
    tension = _nonnegative_float(
        material["surface_tension_n_m"],
        f"entity {entity_id!r} params.material.surface_tension_n_m",
    )
    color: tuple[float, float, float, float] | None = None
    if "color_rgba" in material:
        color_values = _finite_vector(material["color_rgba"], 4, f"entity {entity_id!r} params.material.color_rgba")
        if any(value < 0.0 or value > 1.0 for value in color_values):
            raise _lowering_error(f"entity {entity_id!r} params.material.color_rgba values must be in [0, 1]")
        color = (color_values[0], color_values[1], color_values[2], color_values[3])
    if "particle_colors_rgba" in material:
        _fluid_particle_colors(material["particle_colors_rgba"], math.prod(counts), entity_id)
    return position, orientation, minimum, counts, spacing, density, viscosity, tension, color



def _fluid_particle_colors(value: object, particle_count: int, entity_id: str) -> tuple[float, ...]:
    """Validate canonical linear RGBA rows in the source grid's particle order."""
    label = f"entity {entity_id!r} params.material.particle_colors_rgba"
    if not isinstance(value, tuple) or len(value) != particle_count:
        raise _lowering_error(f"{label} must contain exactly {particle_count} RGBA rows")
    result: list[float] = []
    for index, row in enumerate(value):
        values = _finite_vector(row, 4, f"{label}[{index}]")
        if any(channel < 0.0 or channel > 1.0 for channel in values):
            raise _lowering_error(f"{label}[{index}] values must be in [0, 1]")
        result.extend(values)
    return tuple(result)

def _box_grid_counts(
    entity_id: str,
    minimum: tuple[float, float, float],
    maximum: tuple[float, float, float],
    spacing: float,
) -> tuple[int, int, int]:
    counts: list[int] = []
    particle_count = 1
    for axis, (lower, upper) in enumerate(zip(minimum, maximum, strict=True)):
        try:
            ratio = (upper - lower) / spacing
        except (OverflowError, ZeroDivisionError) as error:
            raise _lowering_error(
                f"entity {entity_id!r} params.source grid extent cannot be represented on axis {axis}"
            ) from error
        if not math.isfinite(ratio):
            raise _lowering_error(
                f"entity {entity_id!r} params.source grid extent cannot be represented on axis {axis}"
            )
        count = math.floor(ratio) + 1
        if count <= 0 or count > _MAX_PARTICLE_FLUID_PARTICLES // particle_count:
            raise _lowering_error(
                f"entity {entity_id!r} generated particle count must be between 1 and {_MAX_PARTICLE_FLUID_PARTICLES}"
            )
        if count > 1 and lower + spacing <= lower:
            raise _lowering_error(
                f"entity {entity_id!r} params.source.spacing_m is too small for axis {axis} coordinate magnitude"
            )
        counts.append(count)
        particle_count *= count
    return counts[0], counts[1], counts[2]


def _preflight_camera_calibration(value: object, entity_id: str) -> dict[str, Any] | None:
    if value is None:
        return None
    required = {"projection_model", "intrinsics", "distortion_coefficients"}
    optional = {
        "focal_length", "focus_distance", "horizontal_aperture", "vertical_aperture", "fisheye_resolution_budget"
    }
    if not isinstance(value, FrozenDict) or not required.issubset(value) or set(value) - required - optional:
        raise _lowering_error(f"entity {entity_id!r} camera calibration has an invalid shape")
    if value["projection_model"] != "opencv_pinhole":
        raise _lowering_error("unsupported camera calibration projection_model")
    result: dict[str, Any] = {"projection_model": "opencv_pinhole"}
    for key in optional & value.keys():
        result[key] = _positive_float(value[key], f"camera calibration {key}")
    for key, length in (("intrinsics", 9), ("distortion_coefficients", 8)):
        values = value[key]
        if not isinstance(values, tuple) or len(values) != length:
            raise _lowering_error(f"camera calibration {key} must contain {length} numbers")
        result[key] = tuple(_finite_float(v, f"camera calibration {key} must be finite numeric") for v in values)
    k = result["intrinsics"]
    if k[0] <= 0 or k[4] <= 0 or (k[1], k[3], k[6], k[7], k[8]) != (0, 0, 0, 0, 1):
        raise _lowering_error("camera calibration requires positive focal lengths, zero skew and homogeneous K")
    # OmniLens OpenCvPinhole declares fx/fy/cx/cy and rational8 coefficients
    # as USD float. Use those effective values for rendering and FSR alike.
    try:
        result["intrinsics"] = tuple(
            struct.unpack("f", struct.pack("f", value))[0] if index in {0, 2, 4, 5} else value
            for index, value in enumerate(result["intrinsics"])
        )
        result["distortion_coefficients"] = tuple(
            struct.unpack("f", struct.pack("f", value))[0] for value in result["distortion_coefficients"]
        )
    except (OverflowError, struct.error) as error:
        raise _lowering_error("camera calibration cannot be represented by USD float attributes") from error
    if result["intrinsics"][0] <= 0 or result["intrinsics"][4] <= 0:
        raise _lowering_error("camera focal lengths must remain positive at USD float precision")
    return result


def _preflight_camera_exclusions(value: object, entity_id: str) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, tuple):
        raise _lowering_error(f"entity {entity_id!r} render_exclude_meshes must be a list")
    result = []
    for item in value:
        if not isinstance(item, FrozenDict) or set(item) != {"entity", "relative_prim_path"}:
            raise _lowering_error("camera render exclusion requires entity and relative_prim_path")
        name, path = item["entity"], item["relative_prim_path"]
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(path, str)
            or not path
            or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", part) for part in path.split("/"))
        ):
            raise _lowering_error("camera render exclusion requires an exact entity and relative prim path")
        result.append((name, path))
    if len(set(result)) != len(result):
        raise _lowering_error("camera render exclusions must be unique")
    return tuple(result)


def _preflight_camera(
    entity_id: str,
    entity: FrozenDict[str, Any],
    component: ResolvedComponent,
) -> tuple[
    tuple[float, float, float],
    tuple[float, float, float, float],
    int,
    int,
    tuple[str, ...],
    float,
    float,
    float,
    tuple[ProjectedCameraChannel, ...],
]:
    position, orientation = _preflight_procedural_entity(
        entity_id,
        "sensor",
        entity,
        component,
        allow_mount=True,
    )
    params = entity["params"]
    expected_params = {
        "far_plane_m",
        "height_px",
        "horizontal_fov_degrees",
        "modalities",
        "near_plane_m",
        "width_px",
    }
    optional_params = {"calibration", "render_exclude_meshes"}
    required_params = expected_params - (
        {"horizontal_fov_degrees"} if isinstance(params, FrozenDict) and "calibration" in params else set()
    )
    if (
        not isinstance(params, FrozenDict)
        or not required_params.issubset(params)
        or set(params) - expected_params - optional_params
    ):
        raise _lowering_error(
            f"entity {entity_id!r} camera params must contain exactly width_px, height_px, modalities, "
            "horizontal_fov_degrees, near_plane_m, and far_plane_m"
        )
    width = _positive_integer(params["width_px"], f"entity {entity_id!r} params.width_px")
    height = _positive_integer(params["height_px"], f"entity {entity_id!r} params.height_px")
    modalities = params["modalities"]
    if (
        not isinstance(modalities, tuple)
        or not modalities
        or any(type(modality) is not str or modality not in _CAMERA_MODALITY_BYTES_PER_PIXEL for modality in modalities)
        or len(modalities) != len(set(modalities))
    ):
        raise _lowering_error(
            f"entity {entity_id!r} params.modalities must be a non-empty unique tuple using rgb, depth, or normals"
        )
    bytes_per_pixel = sum(_CAMERA_MODALITY_BYTES_PER_PIXEL[modality] for modality in modalities)
    if width > _MAX_CAMERA_PAYLOAD_BYTES // bytes_per_pixel or height > _MAX_CAMERA_PAYLOAD_BYTES // (
        width * bytes_per_pixel
    ):
        raise _lowering_error(f"entity {entity_id!r} camera payload exceeds {_MAX_CAMERA_PAYLOAD_BYTES} bytes")
    if "calibration" in params and params["calibration"] is None:
        raise _lowering_error("camera calibration cannot be null")
    calibration = _preflight_camera_calibration(params.get("calibration"), entity_id)
    if "render_exclude_meshes" in params:
        _preflight_camera_exclusions(params["render_exclude_meshes"], entity_id)
    fov = _finite_float(
        params.get(
            "horizontal_fov_degrees",
            math.degrees(2 * math.atan(width / (2 * calibration["intrinsics"][0]))) if calibration else 90.0,
        ),
        f"entity {entity_id!r} params.horizontal_fov_degrees must be finite",
    )
    if not 0.0 < fov < 180.0:
        raise _lowering_error(f"entity {entity_id!r} params.horizontal_fov_degrees must be between 0 and 180")
    near = _positive_float(params["near_plane_m"], f"entity {entity_id!r} params.near_plane_m")
    far = _positive_float(params["far_plane_m"], f"entity {entity_id!r} params.far_plane_m")
    if far <= near:
        raise _lowering_error(f"entity {entity_id!r} params.far_plane_m must be greater than near_plane_m")

    semantics = entity["semantics"]
    if not isinstance(semantics, FrozenDict) or set(semantics) != {"channels", "sensor_type"}:
        raise _lowering_error(f"entity {entity_id!r} camera semantics must contain exactly sensor_type and channels")
    if semantics["sensor_type"] != "camera":
        raise _lowering_error(f"entity {entity_id!r} semantics.sensor_type must be 'camera'")
    channels = semantics["channels"]
    if not isinstance(channels, FrozenDict):
        raise _lowering_error(f"entity {entity_id!r} semantics.channels must be an immutable mapping")
    channel_contracts = {
        "rgb": ("uint8", (height, width, 3), "pixel", "sensor.camera.rgb@1"),
        "depth": ("float32", (height, width), "m", "sensor.camera.depth@1"),
        "normals": ("float32", (height, width, 3), "1", "sensor.camera.normals@1"),
        "camera.intrinsics": (
            "float64",
            (3, 3),
            "pixel",
            "sensor.camera.intrinsics@1",
        ),
        "camera.extrinsics.translation": (
            "float64",
            (3,),
            "m",
            "sensor.camera.extrinsics-translation@1",
        ),
        "camera.extrinsics.quaternion_xyzw": (
            "float64",
            (4,),
            "1",
            "sensor.camera.extrinsics-quaternion-xyzw@1",
        ),
    }
    modality_channels: dict[str, str] = {}
    projected_channels: list[ProjectedCameraChannel] = []
    for local_key, channel in channels.items():
        if type(local_key) is not str:
            raise _lowering_error(f"entity {entity_id!r} semantics.channels keys must be strings")
        modality = local_key.removeprefix("camera.")
        contract_key = modality if modality in modalities else local_key
        contract = channel_contracts.get(contract_key)
        if contract is None or (contract_key in {"rgb", "depth", "normals"} and contract_key not in modalities):
            raise _lowering_error(f"entity {entity_id!r} semantics.channels.{local_key} is unsupported")
        if contract_key in {"rgb", "depth", "normals"}:
            if contract_key in modality_channels:
                raise _lowering_error(f"entity {entity_id!r} declares duplicate {contract_key!r} camera channels")
            modality_channels[contract_key] = local_key
        if not isinstance(channel, FrozenDict) or set(channel) not in (
            {"dtype", "frame", "shape", "unit"},
            {"dtype", "frame", "schema", "shape", "unit"},
        ):
            raise _lowering_error(f"entity {entity_id!r} semantics.channels.{local_key} has an unsupported shape")
        expected_dtype, expected_shape, expected_unit, default_schema = contract
        expected_frame = "world" if local_key.startswith("camera.extrinsics.") else "sensor"
        if (
            channel["dtype"] != expected_dtype
            or channel["shape"] != expected_shape
            or channel["unit"] != expected_unit
            or channel["frame"] != expected_frame
        ):
            raise _lowering_error(
                f"entity {entity_id!r} semantics.channels.{local_key} must use dtype {expected_dtype}, "
                f"shape {expected_shape}, unit {expected_unit}, and frame {expected_frame}"
            )
        schema = channel.get("schema", default_schema)
        if type(schema) is not str or not schema:
            raise _lowering_error(f"entity {entity_id!r} semantics.channels.{local_key}.schema is invalid")
        projected_channels.append(
            ProjectedCameraChannel(
                key=local_key,
                schema=schema,
                shape=expected_shape,
                dtype=expected_dtype,
                frame=expected_frame,
                unit=("dimensionless" if expected_unit == "1" else expected_unit),
            )
        )
    if set(modality_channels) != set(modalities):
        raise _lowering_error(
            f"entity {entity_id!r} semantics.channels must declare each params.modalities channel exactly once"
        )
    return (
        position,
        orientation,
        width,
        height,
        cast(tuple[str, ...], modalities),
        fov,
        near,
        far,
        tuple(projected_channels),
    )


def _project_surface_deformable(
    api: Any,
    entity_id: str,
    path: EntityPath,
    entity: FrozenDict[str, Any],
    component: ResolvedComponent,
) -> tuple[ProjectedDeformable, object]:
    semantics = entity.get("semantics")
    if isinstance(semantics, FrozenDict) and semantics.get("model") == "volume_deformable":
        return _project_volume_deformable(api, entity_id, path, entity, component)
    values = _preflight_surface_deformable(entity_id, entity, component)
    count_x, count_y = values.resolution_xy
    size_x, size_y = values.size_xy_m
    rest_values = tuple(
        coordinate
        for iy in range(count_y)
        for ix in range(count_x)
        for coordinate in (
            _canonical_zero(-0.5 * size_x + size_x * ix / (count_x - 1)),
            _canonical_zero(-0.5 * size_y + size_y * iy / (count_y - 1)),
            0.0,
        )
    )
    triangle_values: list[int] = []
    for iy in range(count_y - 1):
        for ix in range(count_x - 1):
            lower_left = iy * count_x + ix
            lower_right = lower_left + 1
            upper_left = lower_left + count_x
            upper_right = upper_left + 1
            triangle_values.extend((lower_left, lower_right, upper_left))
            triangle_values.extend((lower_right, upper_right, upper_left))
    node_count = count_x * count_y
    triangle_count = len(triangle_values) // 3
    try:
        pose = api.Pose(position=values.position, orientation_xyzw=values.orientation)
        rest_positions = api.ArrayValue(shape=(node_count, 3), values=rest_values, dtype="float64")
        surface_triangles = api.ArrayValue(
            shape=(triangle_count, 3),
            values=tuple(triangle_values),
            dtype="int64",
        )
        deformable_spec = api.DeformableBodySpec(
            topology=api.DeformableTopology.SURFACE,
            rest_positions_m=rest_positions,
            surface_triangles=surface_triangles,
            node_mass_kg=values.node_mass_kg,
            linear_damping_per_s=values.linear_damping_per_s,
            self_collision=values.self_collision,
        )
        spec = api.EntitySpec(
            path=path,
            kind=api.EntityKind.SURFACE_DEFORMABLE,
            pose=pose,
            deformable=deformable_spec,
            metadata=api.FrozenMap(_procedural_metadata(entity_id, "deformable", component)),
        )
    except Exception as error:
        raise _lowering_error(f"entity {entity_id!r} UniRoboSim surface-deformable construction failed") from error
    projected = ProjectedDeformable(
        entity_id=entity_id,
        path=path,
        component_requested=component.requested,
        component_identity=component.identity,
        component_version=component.version,
        component_variant=component.variant,
        component_digest=component.manifest_sha256,
        component_manifest_source=component.manifest_source,
        pose=cast("Pose", pose),
        node_count=node_count,
        rest_positions_m=cast("ArrayValue", rest_positions),
        surface_triangles=cast("ArrayValue", surface_triangles),
        node_mass_kg=values.node_mass_kg,
        linear_damping_per_s=values.linear_damping_per_s,
        self_collision=values.self_collision,
    )
    return projected, spec


def _project_particle_fluid(
    api: Any,
    entity_id: str,
    path: EntityPath,
    entity: FrozenDict[str, Any],
    component: ResolvedComponent,
) -> tuple[ProjectedParticleFluid, object]:
    position, orientation, minimum, counts, spacing, density, viscosity, tension, color = _preflight_particle_fluid(
        entity_id,
        entity,
        component,
    )
    count_x, count_y, count_z = counts
    particle_count = count_x * count_y * count_z
    coordinate_values = tuple(
        coordinate
        for iz in range(count_z)
        for iy in range(count_y)
        for ix in range(count_x)
        for coordinate in (
            _canonical_zero(minimum[0] + spacing * ix),
            _canonical_zero(minimum[1] + spacing * iy),
            _canonical_zero(minimum[2] + spacing * iz),
        )
    )
    try:
        particle_radius = float(entity["params"]["material"].get("particle_radius_m", spacing * (6.0 / 7.0)))
        particle_mass = density * spacing**3
    except OverflowError as error:
        raise _lowering_error(f"entity {entity_id!r} derived particle properties cannot be represented") from error
    if (
        not math.isfinite(particle_radius)
        or particle_radius <= 0.0
        or not math.isfinite(particle_mass)
        or particle_mass <= 0.0
    ):
        raise _lowering_error(f"entity {entity_id!r} derived particle properties cannot be represented")
    try:
        pose = api.Pose(position=position, orientation_xyzw=orientation)
        positions = api.ArrayValue(shape=(particle_count, 3), values=coordinate_values, dtype="float64")
        velocities = api.ArrayValue(
            shape=(particle_count, 3),
            values=(0.0,) * (particle_count * 3),
            dtype="float64",
        )
        color_options = {}
        material = entity["params"]["material"]
        if "particle_colors_rgba" in material:
            color_values = _fluid_particle_colors(material["particle_colors_rgba"], particle_count, entity_id)
            color_options["initial_particle_colors_rgba"] = api.ArrayValue(
                shape=(particle_count, 4), values=color_values, dtype="float32"
            )
        fluid_spec = api.ParticleFluidSpec(
            initial_particle_positions_m=positions,
            initial_particle_velocities_m_s=velocities,
            particle_radius_m=particle_radius,
            rest_density_kg_m3=density,
            particle_mass_kg=particle_mass,
            dynamic_viscosity_pa_s=viscosity,
            surface_tension_n_m=tension,
            color_rgba=color,
            **color_options,
        )
        spec = api.EntitySpec(
            path=path,
            kind=api.EntityKind.PARTICLE_FLUID,
            pose=pose,
            particle_fluid=fluid_spec,
            metadata=api.FrozenMap(_procedural_metadata(entity_id, "fluid", component)),
        )
    except Exception as error:
        raise _lowering_error(f"entity {entity_id!r} UniRoboSim particle-fluid construction failed") from error
    projected = ProjectedParticleFluid(
        entity_id=entity_id,
        path=path,
        component_requested=component.requested,
        component_identity=component.identity,
        component_version=component.version,
        component_variant=component.variant,
        component_digest=component.manifest_sha256,
        component_manifest_source=component.manifest_source,
        pose=cast("Pose", pose),
        particle_count=particle_count,
        initial_positions_m=cast("ArrayValue", positions),
        initial_velocities_m_s=cast("ArrayValue", velocities),
        particle_radius_m=particle_radius,
        rest_density_kg_m3=density,
        particle_mass_kg=particle_mass,
        dynamic_viscosity_pa_s=viscosity,
        surface_tension_n_m=tension,
        color_rgba=color,
    )
    return projected, spec


def _project_camera(
    api: Any,
    entity_id: str,
    path: EntityPath,
    entity: FrozenDict[str, Any],
    component: ResolvedComponent,
    *,
    mount: object | None,
    mount_target: tuple[str, str | None] | None,
    paths_by_entity_id: dict[str, EntityPath],
) -> tuple[ProjectedCamera, object]:
    position, orientation, width, height, modalities, fov, near, far, channels = _preflight_camera(
        entity_id,
        entity,
        component,
    )
    params = entity["params"]
    calibration_values = _preflight_camera_calibration(params.get("calibration"), entity_id)
    exclusions = _preflight_camera_exclusions(params.get("render_exclude_meshes", ()), entity_id)
    for target, _ in exclusions:
        if target not in paths_by_entity_id or target == entity_id:
            raise _lowering_error(f"camera render exclusion target {target!r} is not an enabled physical entity")
    try:
        calibration = None if calibration_values is None else api.CameraCalibrationSpec(**calibration_values)
        camera_options = {}
        if calibration is not None:
            camera_options["calibration"] = calibration
        if exclusions:
            camera_options["render_exclusions"] = tuple(
                api.CameraRenderExclusion(paths_by_entity_id[target], path) for target, path in exclusions
            )
        pose = api.Pose(position=position, orientation_xyzw=orientation)
        camera_spec = api.CameraSpec(
            width_px=width,
            height_px=height,
            modalities=tuple(api.CameraModality(value) for value in modalities),
            horizontal_fov_degrees=fov,
            near_plane_m=near,
            far_plane_m=far,
            **camera_options,
        )
        spec = api.EntitySpec(
            path=path,
            kind=api.EntityKind.CAMERA_SENSOR,
            pose=pose,
            camera=camera_spec,
            mount=mount,
            metadata=api.FrozenMap(_procedural_metadata(entity_id, "sensor", component)),
        )
    except Exception as error:
        raise _lowering_error(f"entity {entity_id!r} UniRoboSim camera construction failed") from error
    projected = ProjectedCamera(
        entity_id=entity_id,
        path=path,
        component_requested=component.requested,
        component_identity=component.identity,
        component_version=component.version,
        component_variant=component.variant,
        component_digest=component.manifest_sha256,
        component_manifest_source=component.manifest_source,
        pose=cast("Pose", pose),
        width_px=width,
        height_px=height,
        modalities=modalities,
        horizontal_fov_degrees=fov,
        near_plane_m=near,
        far_plane_m=far,
        channels=channels,
        parent_entity_id=None if mount_target is None else mount_target[0],
        parent_link_name=None if mount_target is None else mount_target[1],
        calibration=calibration,
    )
    return projected, spec


def _procedural_metadata(entity_id: str, entity_kind: str, component: ResolvedComponent) -> dict[str, object]:
    return {
        "fastsim_entity_id": entity_id,
        "fastsim_entity_kind": entity_kind,
        "fastsim_component_identity": component.identity,
        "fastsim_component_version": component.version,
        "fastsim_component_variant": component.variant,
        "fastsim_component_manifest_sha256": component.manifest_sha256,
        "fastsim_resources": (),
    }


def _articulation_drive_profile(
    *,
    alias: BackendAlias,
    component: ResolvedComponent,
    entity_id: str,
    entity_kind: str,
    params: object,
) -> dict[str, object] | None:
    """Lower the one validated physical parameter without passing arbitrary params."""

    if not isinstance(params, FrozenDict):
        raise _lowering_error(f"entity {entity_id!r} params must be an immutable mapping")
    if not params:
        return None
    policy_problems = validate_locked_planning_capture_tolerances(
        thaw(params), entity_kind=entity_kind, component_semantics=thaw(component.semantics),
        component_config_schema=thaw(component.config_schema), path=f"entity {entity_id!r} params",
    )
    if policy_problems:
        raise _lowering_error("; ".join(policy_problems))
    if set(params) - {"articulation_drive", "contact_compliance", "planning_capture_tolerances"}:
        raise _lowering_error(f"entity {entity_id!r} params contain unsupported physical fields")
    if "articulation_drive" not in params:
        return None
    if entity_kind not in {"articulation", "robot"}:
        raise _lowering_error(f"entity {entity_id!r} articulation_drive requires an articulation kind")

    profile = params["articulation_drive"]
    if not isinstance(profile, FrozenDict) or set(profile) != {"backend", "joints", "schema"}:
        raise _lowering_error(f"entity {entity_id!r} articulation_drive has an unsupported locked shape")
    if profile["schema"] != _FASTSIM_ARTICULATION_DRIVE_PROFILE_SCHEMA:
        raise _lowering_error(f"entity {entity_id!r} articulation_drive schema is unsupported")
    backend = profile["backend"]
    if type(backend) is not str or backend not in {"mujoco", "pybullet"}:
        raise _lowering_error(f"entity {entity_id!r} articulation_drive backend is unsupported")
    if backend != alias.alias:
        raise _lowering_error(f"entity {entity_id!r} articulation_drive backend differs from the Run backend")
    if component.variant != backend:
        raise _lowering_error(f"entity {entity_id!r} articulation_drive backend differs from its component variant")

    declared_joints = component.semantics.get("joints")
    joints = profile["joints"]
    if not isinstance(declared_joints, tuple) or not isinstance(joints, FrozenDict) or not joints:
        raise _lowering_error(f"entity {entity_id!r} articulation_drive joints must be a non-empty immutable mapping")

    projected_joints: dict[str, object] = {}
    for joint_name, settings in joints.items():
        if type(joint_name) is not str or joint_name not in declared_joints:
            raise _lowering_error(
                f"entity {entity_id!r} articulation_drive joint {joint_name!r} is not declared by the component"
            )
        if not isinstance(settings, FrozenDict):
            raise _lowering_error(
                f"entity {entity_id!r} articulation_drive joint {joint_name!r} settings must be immutable"
            )
        setting_names = set(settings)
        if backend == "mujoco":
            if setting_names != {"position_damping", "position_stiffness"}:
                raise _lowering_error(
                    f"entity {entity_id!r} articulation_drive joint {joint_name!r} has unsupported MuJoCo settings"
                )
        elif setting_names not in (
            {"position_gain"},
            {"position_gain", "velocity_gain"},
        ):
            raise _lowering_error(
                f"entity {entity_id!r} articulation_drive joint {joint_name!r} has unsupported PyBullet settings"
            )

        projected_settings: dict[str, float] = {}
        for setting_name, value in settings.items():
            if type(value) is not float or not math.isfinite(value):
                raise _lowering_error(
                    f"entity {entity_id!r} articulation_drive joint {joint_name!r} values must be "
                    "canonical finite floats"
                )
            if backend == "mujoco" and value < 0.0:
                raise _lowering_error(
                    f"entity {entity_id!r} articulation_drive joint {joint_name!r} values must be nonnegative"
                )
            if backend == "pybullet" and not 0.0 <= value <= 1.0:
                raise _lowering_error(
                    f"entity {entity_id!r} articulation_drive joint {joint_name!r} gains must be in [0, 1]"
                )
            projected_settings[setting_name] = value
        projected_joints[joint_name] = projected_settings

    return {
        "schema": _UNIROBOSIM_ARTICULATION_DRIVE_PROFILE_SCHEMA,
        "backend": backend,
        "joints": projected_joints,
    }


def _project_contact_compliance(
    api: Any, alias: BackendAlias, entity_id: str, entity_kind: str, params: object,
) -> object:
    if not isinstance(params, FrozenDict):
        raise _lowering_error(f"entity {entity_id!r} params must be an immutable mapping")
    if "contact_compliance" not in params:
        return None
    if entity_kind != "object":
        raise _lowering_error(f"entity {entity_id!r} contact_compliance requires a rigid object")
    if alias.alias != "isaaclab":
        raise _lowering_error(f"entity {entity_id!r} contact_compliance requires the isaaclab backend")
    profile = params["contact_compliance"]
    fields = {"stiffness_n_m", "damping_n_s_m", "stiffness_combine_mode", "damping_combine_mode"}
    if not isinstance(profile, FrozenDict) or set(profile) != fields:
        raise _lowering_error(f"entity {entity_id!r} contact_compliance has an unsupported canonical shape")
    if any(type(profile[name]) is not float for name in ("stiffness_n_m", "damping_n_s_m")):
        raise _lowering_error(f"entity {entity_id!r} contact_compliance numbers must be canonical floats")
    try:
        return api.ContactComplianceSpec(**profile)
    except Exception as error:
        raise _lowering_error(f"entity {entity_id!r} invalid contact_compliance: {error}") from error


def _project_physical_entity(
    api: Any,
    alias: BackendAlias,
    entity_id: str,
    entity_kind: str,
    path: EntityPath,
    entity: FrozenDict[str, Any],
    component: ResolvedComponent,
    *,
    paths_by_entity_id: Mapping[str, EntityPath],
    planning_reads_demanded: bool,
) -> tuple[ProjectedPhysicalEntity, ProjectedArticulation | None, object]:
    if component.kind != entity_kind:
        raise _lowering_error(
            f"entity {entity_id!r} component kind {component.kind!r} differs from entity kind {entity_kind!r}"
        )
    capabilities = entity["capabilities"]
    if not isinstance(capabilities, tuple) or capabilities or component.capabilities:
        raise _lowering_error(f"entity {entity_id!r} FastSim capabilities are not mapped by the physical projection")
    if component.requires:
        raise _lowering_error(f"entity {entity_id!r} component requirements are not mapped by the physical projection")
    if entity["mount"] is not None:
        raise _lowering_error(f"entity {entity_id!r} mount cannot be represented")
    contact_compliance = _project_contact_compliance(api, alias, entity_id, entity_kind, entity["params"])
    articulation_drive_profile = _articulation_drive_profile(
        alias=alias,
        component=component,
        entity_id=entity_id,
        entity_kind=entity_kind,
        params=entity["params"],
    )
    scale_values = _finite_vector(entity["scale"], 3, f"entity {entity_id!r} scale")
    scale = (scale_values[0], scale_values[1], scale_values[2])
    if any(value <= 0.0 for value in scale):
        raise _lowering_error(f"entity {entity_id!r} scale must contain only positive finite numbers")
    if entity_kind in {"articulation", "robot"} and not (scale[0] == scale[1] == scale[2]):
        raise _lowering_error(f"entity {entity_id!r} articulation scale must be uniform")

    pose = entity["pose"]
    if not isinstance(pose, FrozenDict) or set(pose) != {"quat_xyzw", "xyz_m"}:
        raise _lowering_error(f"entity {entity_id!r} pose has an unsupported shape")
    position = _finite_vector(pose["xyz_m"], 3, f"entity {entity_id!r} pose.xyz_m")
    orientation = _finite_vector(pose["quat_xyzw"], 4, f"entity {entity_id!r} pose.quat_xyzw")
    if not math.isclose(sum(value * value for value in orientation), 1.0, rel_tol=1e-12, abs_tol=1e-12):
        raise _lowering_error(f"entity {entity_id!r} pose.quat_xyzw must have unit norm")

    semantics = entity["semantics"]
    embedded_binding = (
        semantics.get("embedded_binding")
        if entity_kind in {"object", "articulation", "robot"} and isinstance(semantics, FrozenDict)
        else None
    )
    resource_set_validated = False
    if embedded_binding is None:
        if entity_kind == "environment" and _is_composite_semantics(semantics):
            # Composite entry selection is defined over the canonical, acyclic
            # component-local resource graph.  Validate that graph first so a
            # hostile locked Plan cannot turn a missing edge or a cycle into a
            # misleading entry-root diagnostic.
            _validate_component_resource_set(component.resources)
            resource_set_validated = True
            resource_path, resource = _simulation_composite_asset(component, entity_id, alias)
        else:
            resource_path, resource = _simulation_physical_asset(component, entity_id, alias)
        simulation_resource_name: str | None = resource.name
        if entity_kind == "environment" and _is_composite_semantics(semantics):
            _validate_composite_resource_closure(component.resources, resource.name, entity_id)
    else:
        resource_path = None
        resource = None
        simulation_resource_name = None
    if not resource_set_validated:
        _validate_component_resource_set(component.resources)
    resources = tuple(_project_resource(item, index=index) for index, item in enumerate(component.resources))
    metadata: dict[str, object] = {
        "fastsim_entity_id": entity_id,
        "fastsim_entity_kind": entity_kind,
        "fastsim_component_identity": component.identity,
        "fastsim_component_version": component.version,
        "fastsim_component_variant": component.variant,
        "fastsim_component_manifest_sha256": component.manifest_sha256,
        "fastsim_scale_xyz": scale,
        "fastsim_resources": tuple(
            {
                "format": item.media_type,
                "name": item.name,
                "role": item.role,
                "sha256": item.sha256,
            }
            for item in resources
        ),
        "fastsim_simulation_resource": simulation_resource_name,
    }
    if articulation_drive_profile is not None:
        metadata[_UNIROBOSIM_ARTICULATION_DRIVE_PROFILE_METADATA_KEY] = articulation_drive_profile
    if entity_kind == "environment" and _is_composite_semantics(semantics):
        mode = _environment_unbound_rigid_mode(entity)
        if mode != "authored":
            metadata["composite_unbound_rigid_mode"] = mode
    if planning_reads_demanded:
        metadata["planning_entity_kind"] = {
            "articulation": "articulation",
            "environment": "other",
            "object": "rigid_object",
            "robot": "robot",
        }[entity_kind]
        planning_frames = _planning_frame_declarations(
            component.semantics,
            entity_id,
            component.manifest_sha256 if resource is None else resource.sha256,
        )
        if planning_frames is not None:
            metadata["planning_frame_declarations"] = planning_frames
    try:
        native_pose = api.Pose(position=position, orientation_xyzw=orientation)
    except Exception as error:
        raise _lowering_error(f"entity {entity_id!r} UniRoboSim pose construction failed") from error

    physical = ProjectedPhysicalEntity(
        entity_id=entity_id,
        entity_kind=entity_kind,
        path=path,
        component_requested=component.requested,
        component_identity=component.identity,
        component_version=component.version,
        component_variant=component.variant,
        component_digest=component.manifest_sha256,
        component_manifest_source=component.manifest_source,
        scale_xyz=scale,
        resources=resources,
        simulation_resource_name=simulation_resource_name,
    )

    if entity_kind in {"articulation", "robot"}:
        articulation, spec = _project_articulation(
            api,
            entity_id,
            entity_kind,
            path,
            native_pose,
            entity,
            component,
            scale=scale,
            resources=resources,
            resource_path=resource_path,
            resource=resource,
            metadata=metadata,
            embedded_binding=(
                None
                if embedded_binding is None
                else _project_embedded_binding(
                    api,
                    entity_id=entity_id,
                    semantics=semantics,
                    paths_by_entity_id=paths_by_entity_id,
                )
            ),
        )
        return physical, articulation, spec

    allowed_semantics = _PHYSICAL_DECLARATION_SEMANTIC_FIELDS | (
        {"composite"} if entity_kind == "environment" else set()
    )
    if entity_kind == "object" and embedded_binding is not None:
        allowed_semantics |= {"links", "joints", "embedded_binding"}
    if not isinstance(semantics, FrozenDict) or set(semantics) - allowed_semantics:
        raise _lowering_error(f"entity {entity_id!r} rigid/environment semantics are not mapped")
    initial_state = entity["initial_state"]
    if not isinstance(initial_state, FrozenDict) or initial_state:
        raise _lowering_error(f"entity {entity_id!r} rigid/environment initial_state is not mapped")
    try:
        spec = api.EntitySpec(
            path=path,
            kind=(
                api.EntityKind.COMPOSITE_SCENE
                if entity_kind == "environment" and _is_composite_semantics(semantics)
                else (api.EntityKind.STATIC_SCENE if entity_kind == "environment" else api.EntityKind.RIGID_BODY)
            ),
            pose=native_pose,
            asset_uri=None if resource_path is None else resource_path.as_uri(),
            embedded_binding=(
                None if embedded_binding is None else _project_embedded_binding(
                    api, entity_id=entity_id, semantics=semantics,
                    paths_by_entity_id=paths_by_entity_id, rigid_body=True,
                )
            ),
            scale_xyz=scale,
            contact_compliance=contact_compliance,
            metadata=api.FrozenMap(metadata),
        )
    except Exception as error:
        raise _lowering_error(f"entity {entity_id!r} UniRoboSim EntitySpec construction failed") from error
    return physical, None, spec


def _project_articulation(
    api: Any,
    entity_id: str,
    entity_kind: str,
    path: EntityPath,
    native_pose: object,
    entity: FrozenDict[str, Any],
    component: ResolvedComponent,
    *,
    scale: tuple[float, float, float],
    resources: tuple[ProjectedResource, ...],
    resource_path: Path | None,
    resource: ResourceRecord | None,
    metadata: dict[str, object],
    embedded_binding: object | None,
) -> tuple[ProjectedArticulation, object]:
    semantics = entity["semantics"]
    if (
        not isinstance(semantics, FrozenDict)
        or not _ARTICULATION_REQUIRED_SEMANTIC_FIELDS.issubset(semantics)
        or set(semantics)
        - _ARTICULATION_REQUIRED_SEMANTIC_FIELDS
        - _ARTICULATION_OPTIONAL_SEMANTIC_FIELDS
        - _PHYSICAL_DECLARATION_SEMANTIC_FIELDS
    ):
        raise _lowering_error(
            f"entity {entity_id!r} semantics must contain joints/groups/joint_units and only physical declarations"
        )
    joints = semantics["joints"]
    if (
        not isinstance(joints, tuple)
        or not joints
        or any(not isinstance(joint, str) or _PLANNING_FRAME_NAME_RE.fullmatch(joint) is None for joint in joints)
        or len(set(joints)) != len(joints)
    ):
        raise _lowering_error(f"entity {entity_id!r} joints must be a non-empty unique tuple of stable identifiers")
    groups_value = semantics["groups"]
    if not isinstance(groups_value, FrozenDict):
        raise _lowering_error(f"entity {entity_id!r} groups must be a mapping")
    groups: list[tuple[str, tuple[str, ...]]] = []
    for group, members in groups_value.items():
        if (
            not isinstance(members, tuple)
            or not members
            or any(not isinstance(joint, str) or joint not in joints for joint in members)
            or len(set(members)) != len(members)
        ):
            raise _lowering_error(f"entity {entity_id!r} group {group!r} has invalid joints")
        groups.append((group, members))
    units = semantics["joint_units"]
    if not isinstance(units, FrozenDict) or set(units) != set(joints):
        raise _lowering_error(f"entity {entity_id!r} joint_units must cover every joint exactly")
    position_units = tuple(units[joint] for joint in joints)
    if any(type(unit) is not str or unit not in _JOINT_POSITION_UNITS for unit in position_units):
        raise _lowering_error(f"entity {entity_id!r} joint_units must use m or rad")
    embedded_base_joints = _embedded_base_joint_declaration(
        semantics,
        groups=tuple(groups),
        joint_units=units,
        entity_id=entity_id,
    )

    initial_state = entity["initial_state"]
    if not isinstance(initial_state, FrozenDict) or set(initial_state) - {"joints"}:
        raise _lowering_error(f"entity {entity_id!r} initial_state is unsupported")
    initial_joints = initial_state.get("joints", FrozenDict())
    if not isinstance(initial_joints, FrozenDict) or set(initial_joints) - set(joints):
        raise _lowering_error(f"entity {entity_id!r} initial joints differ from semantics")
    positions = tuple(_initial_position(initial_joints.get(joint), entity_id, joint) for joint in joints)

    projected = ProjectedArticulation(
        entity_id=entity_id,
        entity_kind=entity_kind,
        path=path,
        joint_names=joints,
        joint_position_units=position_units,
        groups=tuple(groups),
        embedded_base_joints=embedded_base_joints,
        component_identity=component.identity,
        component_version=component.version,
        component_variant=component.variant,
        component_digest=component.manifest_sha256,
        scale_xyz=scale,
        resources=resources,
        asset_path=None if resource_path is None else str(resource_path),
        asset_sha256=None if resource is None else resource.sha256,
        asset_media_type=None if resource is None else resource.format,
        asset_requested_uri=None if resource is None else resource.requested_uri,
        asset_resolved_uri=None if resource is None else resource.resolved_uri,
        asset_cache_hit=None if resource is None else resource.cache_hit,
        embedded=embedded_binding is not None,
    )
    try:
        spec = api.EntitySpec(
            path=path,
            kind=api.EntityKind.ARTICULATION,
            pose=native_pose,
            joint_names=joints,
            initial_joint_positions=positions,
            joint_position_units=position_units,
            asset_uri=None if resource_path is None else resource_path.as_uri(),
            scale_xyz=scale,
            metadata=api.FrozenMap(metadata),
            embedded_binding=embedded_binding,
        )
    except Exception as error:
        raise _lowering_error(f"entity {entity_id!r} UniRoboSim EntitySpec construction failed") from error
    return projected, spec


def _project_embedded_binding(
    api: Any,
    *,
    entity_id: str,
    semantics: FrozenDict[str, Any],
    paths_by_entity_id: Mapping[str, EntityPath],
    rigid_body: bool = False,
) -> object:
    binding = semantics.get("embedded_binding")
    expected_fields = {
        "schema",
        "container_entity_id",
        "root_body_prim_path",
        "link_prims",
        "joint_prims",
    }
    if not isinstance(binding, FrozenDict) or set(binding) != expected_fields:
        raise _lowering_error(f"entity {entity_id!r} embedded_binding has an unsupported locked shape")
    if binding.get("schema") != _EMBEDDED_ENTITY_BINDING_SCHEMA:
        raise _lowering_error(f"entity {entity_id!r} embedded_binding schema is unsupported")
    container_id = binding.get("container_entity_id")
    if not isinstance(container_id, str) or container_id not in paths_by_entity_id:
        raise _lowering_error(f"entity {entity_id!r} embedded_binding container is unavailable")
    root_path = binding.get("root_body_prim_path")
    if not _relative_prim_path(root_path):
        raise _lowering_error(f"entity {entity_id!r} embedded_binding root body Prim path is invalid")
    link_prims = _project_prim_bindings(
        api,
        binding.get("link_prims"),
        entity_id=entity_id,
        field="link_prims",
        expected_names=semantics.get("links"),
    )
    joint_prims = _project_prim_bindings(
        api,
        binding.get("joint_prims"),
        entity_id=entity_id,
        field="joint_prims",
        expected_names=semantics.get("joints", () if rigid_body else None),
    )
    if rigid_body and (len(link_prims) != 1 or joint_prims):
        raise _lowering_error(f"entity {entity_id!r} embedded rigid body requires one link and no joints")
    if root_path not in tuple(item.relative_prim_path for item in link_prims):
        raise _lowering_error(f"entity {entity_id!r} root body Prim path must name one declared link Prim")
    if {item.relative_prim_path for item in link_prims} & {item.relative_prim_path for item in joint_prims}:
        raise _lowering_error(f"entity {entity_id!r} embedded link and joint Prim paths must be disjoint")
    try:
        return api.EmbeddedEntityBinding(
            container_path=paths_by_entity_id[container_id],
            root_body_prim_path=root_path,
            link_prims=link_prims,
            joint_prims=joint_prims,
        )
    except Exception as error:
        raise _lowering_error(f"entity {entity_id!r} embedded binding construction failed") from error


def _project_prim_bindings(
    api: Any,
    value: object,
    *,
    entity_id: str,
    field: str,
    expected_names: object,
) -> tuple[object, ...]:
    if not isinstance(value, tuple) or not isinstance(expected_names, tuple) or len(value) != len(expected_names):
        raise _lowering_error(f"entity {entity_id!r} embedded_binding {field} has an invalid locked shape")
    projected: list[object] = []
    names: list[str] = []
    paths: list[str] = []
    for item in value:
        if not isinstance(item, FrozenDict) or set(item) != {"name", "prim_path"}:
            raise _lowering_error(f"entity {entity_id!r} embedded_binding {field} entry is invalid")
        name = item.get("name")
        prim_path = item.get("prim_path")
        if (
            not isinstance(name, str)
            or _EMBEDDED_LOGICAL_NAME_RE.fullmatch(name) is None
            or not _relative_prim_path(prim_path)
        ):
            raise _lowering_error(f"entity {entity_id!r} embedded_binding {field} entry is invalid")
        names.append(name)
        paths.append(prim_path)
        try:
            projected.append(api.EmbeddedPrimBinding(logical_name=name, relative_prim_path=prim_path))
        except Exception as error:
            raise _lowering_error(f"entity {entity_id!r} embedded_binding {field} construction failed") from error
    if tuple(names) != expected_names:
        raise _lowering_error(f"entity {entity_id!r} embedded_binding {field} order must match component semantics")
    if len(set(names)) != len(names) or len(set(paths)) != len(paths):
        raise _lowering_error(f"entity {entity_id!r} embedded_binding {field} entries must be unique")
    return tuple(projected)


def _relative_prim_path(value: object) -> bool:
    if not isinstance(value, str) or not value or value.startswith("/") or value.endswith("/") or "\\" in value:
        return False
    return all(_EMBEDDED_PRIM_SEGMENT_RE.fullmatch(part) is not None for part in value.split("/"))


def _embedded_base_joint_declaration(
    semantics: FrozenDict[str, Any],
    *,
    groups: tuple[tuple[str, tuple[str, ...]], ...],
    joint_units: FrozenDict[str, Any],
    entity_id: str,
) -> ProjectedEmbeddedBaseJoints | None:
    raw = semantics.get("embedded_base_joints")
    if raw is None:
        return None
    if type(raw) is not FrozenDict or set(raw) != {"declaration_id", "group", "supported_models"}:
        raise _lowering_error(f"entity {entity_id!r} embedded_base_joints has an invalid locked shape")
    declaration_id = raw["declaration_id"]
    group = raw["group"]
    models = raw["supported_models"]
    if type(declaration_id) is not str or _PLANNING_FRAME_NAME_RE.fullmatch(declaration_id) is None:
        raise _lowering_error(f"entity {entity_id!r} embedded base declaration_id is invalid")
    if type(group) is not str or _PLANNING_FRAME_NAME_RE.fullmatch(group) is None:
        raise _lowering_error(f"entity {entity_id!r} embedded base group is invalid")
    group_map = dict(groups)
    names = group_map.get(group)
    if names is None:
        raise _lowering_error(f"entity {entity_id!r} embedded base group is not declared")
    if len(names) != 3:
        raise _lowering_error(f"entity {entity_id!r} embedded base group must contain exactly three joints")
    units = tuple(joint_units[name] for name in names)
    if units != ("m", "m", "rad"):
        raise _lowering_error(f"entity {entity_id!r} embedded base group must use units (m, m, rad)")
    if (
        type(models) is not tuple
        or not models
        or any(type(model) is not str or model not in _BASE_KINEMATIC_MODELS for model in models)
        or len(set(models)) != len(models)
        or models != tuple(sorted(models))
    ):
        raise _lowering_error(f"entity {entity_id!r} embedded base supported_models are invalid")
    return ProjectedEmbeddedBaseJoints(
        declaration_id=declaration_id,
        group=group,
        physical_joint_names=cast(tuple[str, str, str], names),
        units=cast(tuple[str, str, str], units),
        supported_models=cast(tuple[str, ...], models),
    )


def _planning_frame_declarations(
    semantics: FrozenDict[str, Any],
    entity_id: str,
    simulation_asset_sha256: str,
) -> dict[str, object] | None:
    if "planning_frames" not in semantics:
        return None
    planning_frames = semantics["planning_frames"]
    if type(planning_frames) is not FrozenDict or set(planning_frames) != {"entries", "schema"}:
        raise _lowering_error(f"entity {entity_id!r} planning_frames has an invalid locked shape")
    if planning_frames["schema"] != _PLANNING_FRAMES_SCHEMA:
        raise _lowering_error(f"entity {entity_id!r} planning_frames schema is unsupported")
    raw_entries = planning_frames["entries"]
    if type(raw_entries) is not FrozenDict or len(raw_entries) > _MAX_PLANNING_FRAME_ENTRIES:
        raise _lowering_error(f"entity {entity_id!r} planning_frames entries are not a bounded locked mapping")
    links = _planning_name_tuple(semantics.get("links"), entity_id, "links")
    joints = _planning_name_tuple(semantics.get("joints"), entity_id, "joints")
    entries: list[dict[str, object]] = []
    for name, raw_entry in sorted(raw_entries.items()):
        if not _planning_text(name, identifier=True):
            raise _lowering_error(f"entity {entity_id!r} planning frame name is invalid")
        if type(raw_entry) is not FrozenDict or set(raw_entry) != {"kind", "owner_link", "source"}:
            raise _lowering_error(f"entity {entity_id!r} planning frame {name!r} has an invalid locked shape")
        kind = raw_entry["kind"]
        if type(kind) is not str or kind not in _PLANNING_FRAME_KINDS:
            raise _lowering_error(f"entity {entity_id!r} planning frame {name!r} has an unsupported kind")
        owner = raw_entry["owner_link"]
        if owner is not None and (not _planning_text(owner) or owner not in links):
            raise _lowering_error(f"entity {entity_id!r} planning frame {name!r} has an unknown owner link")
        source = raw_entry["source"]
        if type(source) is not FrozenDict or set(source) != {"kind", "name"}:
            raise _lowering_error(f"entity {entity_id!r} planning frame {name!r} source has an invalid locked shape")
        source_kind = source["kind"]
        source_name = source["name"]
        if type(source_kind) is not str or source_kind not in _PLANNING_FRAME_SOURCE_KINDS:
            raise _lowering_error(f"entity {entity_id!r} planning frame {name!r} source kind is unsupported")
        if not _planning_text(source_name):
            raise _lowering_error(f"entity {entity_id!r} planning frame {name!r} source name is invalid")
        if source_kind == "link" and source_name not in links:
            raise _lowering_error(f"entity {entity_id!r} planning frame {name!r} source link is unknown")
        if source_kind == "joint" and source_name not in joints:
            raise _lowering_error(f"entity {entity_id!r} planning frame {name!r} source joint is unknown")
        entries.append(
            {
                "name": name,
                "owner_link": owner,
                "source": {"kind": source_kind, "name": source_name},
            }
        )
    return {
        "schema": _PLANNING_FRAME_DECLARATIONS_SCHEMA,
        "component_sha256": simulation_asset_sha256,
        "entries": tuple(entries),
    }


def _planning_name_tuple(value: object, entity_id: str, field: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if (
        type(value) is not tuple
        or len(value) > _MAX_PLANNING_FRAME_ENTRIES
        or any(not _planning_text(item) for item in value)
        or len(set(value)) != len(value)
    ):
        raise _lowering_error(f"entity {entity_id!r} planning {field} declaration is invalid")
    return cast(tuple[str, ...], value)


def _planning_text(value: object, *, identifier: bool = False) -> bool:
    if type(value) is not str or not value or "\x00" in value or len(value) > _MAX_PLANNING_FRAME_TEXT_CODEPOINTS:
        return False
    if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
        return False
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    byte_limit = _MAX_PLANNING_FRAME_NAME_BYTES if identifier else _MAX_PLANNING_FRAME_TEXT_BYTES
    return len(encoded) <= byte_limit and (not identifier or _PLANNING_FRAME_NAME_RE.fullmatch(value) is not None)


def _project_resource(resource: ResourceRecord, *, index: int) -> ProjectedResource:
    _validate_resource_descriptor(resource, index=index)
    _validate_local_resource_provenance(resource, index=index)
    canonical = _canonical_resource_path(resource, index=index)
    actual_sha256 = _resource_sha256(canonical)
    if actual_sha256 is None:
        raise _resource_error(index, "could not be hashed")
    if actual_sha256 != resource.sha256:
        raise _resource_error(index, "digest mismatch")
    if resource.resolved_uri != canonical.as_uri():
        raise _resource_error(index, "local provenance is inconsistent")
    if resource.cache_hit is not True:
        raise _resource_error(index, "acquisition flag must be exact and successful")
    return ProjectedResource(
        name=resource.name,
        role=resource.role,
        media_type=resource.format,
        local_path=resource.local_path,
        sha256=resource.sha256,
        requested_uri=resource.requested_uri,
        resolved_uri=resource.resolved_uri,
        cache_hit=resource.cache_hit,
        dependencies=resource.dependencies,
    )


def _physical_build_input(api: Any, entities: tuple[ProjectedPhysicalEntity, ...]) -> object:
    """Build Core's immutable physical/composite carrier from validated resources."""

    entries: list[object] = []
    sources: list[object] = []
    for entity in sorted(entities, key=lambda item: item.entity_id):
        physical_resources = tuple(
            resource
            for resource in sorted(entity.resources, key=lambda item: item.name)
            if resource.name == entity.simulation_resource_name or resource.role != "kinematics"
        )
        physical_resource_names = {resource.name for resource in physical_resources}
        for resource in physical_resources:
            unavailable_dependencies = tuple(
                dependency for dependency in resource.dependencies if dependency not in physical_resource_names
            )
            if unavailable_dependencies:
                raise _lowering_error(
                    f"entity {entity.entity_id!r} physical resource {resource.name!r} depends on "
                    f"non-physical resource(s): {', '.join(unavailable_dependencies)}"
                )
            path = Path(resource.local_path)
            identity = path.stat()
            resource_id = f"{entity.entity_id}/{resource.name}"
            selected = resource.name == entity.simulation_resource_name
            entries.append(
                api.BuildResourceEntry(
                    entity_id=entity.entity_id,
                    component_id=f"component/{entity.component_digest}",
                    resource_id=resource_id,
                    role=resource.role,
                    media_type=resource.media_type,
                    requested_uri=resource.requested_uri,
                    resolved_uri=resource.resolved_uri,
                    canonical_source_identity=f"sha256:{resource.sha256}",
                    byte_size=identity.st_size,
                    sha256=resource.sha256,
                    selected_simulation_input=selected,
                    purposes=_resource_purposes(resource.role, selected=selected),
                    relative_bundle_path=f"entities/{entity.entity_id}/{resource.name}{path.suffix.lower()}",
                    dependencies=tuple(f"{entity.entity_id}/{name}" for name in resource.dependencies),
                )
            )
            source_kind = "local-file" if urlsplit(resource.requested_uri).scheme in {"", "file"} else "cached-remote"
            sources.append(
                api.BuildSourceEntry(
                    resource_id=resource_id,
                    source_kind=source_kind,
                    source_root=str(path.parent),
                    relative_source_path=path.name,
                    expected_identity=api.LocalSourceIdentity(
                        device=identity.st_dev,
                        inode=identity.st_ino,
                        mode=identity.st_mode,
                        byte_size=identity.st_size,
                        mtime_ns=identity.st_mtime_ns,
                        ctime_ns=identity.st_ctime_ns,
                    ),
                    expected_sha256=resource.sha256,
                )
            )
    manifest = api.BuildResourceManifest(tuple(entries))
    return api.BuildInput(manifest=manifest, sources=tuple(sources))


def _resource_purposes(role: str, *, selected: bool) -> tuple[str, ...]:
    if selected:
        return ("collision", "planning", "simulation", "visual")
    if role == "collision":
        return ("collision", "planning")
    if role == "planning":
        return ("planning",)
    if role in {"material", "texture", "visual"}:
        return ("visual",)
    if role == "simulation":
        return ("simulation",)
    raise _lowering_error(f"resource role {role!r} cannot map to a physical build purpose")


def _velocity_unit(position_unit: str) -> str:
    return "rad/s" if position_unit == "rad" else "m/s"


def _validate_component_resource_set(resources: object) -> None:
    _validate_component_resource_shape(resources)
    assert type(resources) is tuple
    names = [resource.name for resource in resources]
    if len(set(names)) != len(names):
        raise _lowering_error("component resource names must be unique")
    if names != sorted(names):
        raise _lowering_error("component resources must use canonical name order")
    names_set = set(names)
    graph: dict[str, tuple[str, ...]] = {}
    for index, resource in enumerate(resources):
        dependencies = resource.dependencies
        if (
            type(dependencies) is not tuple
            or any(type(item) is not str or _RESOURCE_ID_RE.fullmatch(item) is None for item in dependencies)
            or len(set(dependencies)) != len(dependencies)
            or tuple(sorted(dependencies)) != dependencies
        ):
            raise _resource_error(index, "dependencies are not a canonical sorted tuple")
        if set(dependencies) - names_set:
            raise _resource_error(index, "dependencies name missing component resources")
        graph[resource.name] = dependencies
    _validate_projected_resource_dag(graph)


def _validate_component_resource_shape(resources: object) -> None:
    if type(resources) is not tuple:
        raise _lowering_error("component resources must be an exact immutable tuple")
    for index, resource in enumerate(resources):
        if type(resource) is not ResourceRecord:
            raise _resource_error(index, "must be an exact ResourceRecord")
        _validate_resource_identity(resource, index=index)


def _validate_resource_descriptor(resource: ResourceRecord, *, index: int) -> None:
    _validate_resource_identity(resource, index=index)
    if _bounded_exact_text(resource.local_path, max_characters=_MAX_RESOURCE_PATH_CHARACTERS) is None:
        raise _resource_error(index, "path is invalid")
    if _bounded_exact_text(resource.requested_uri, max_characters=_MAX_RESOURCE_URI_CHARACTERS) is None:
        raise _resource_error(index, "local provenance is inconsistent")
    if _bounded_exact_text(resource.resolved_uri, max_characters=_MAX_RESOURCE_URI_CHARACTERS) is None:
        raise _resource_error(index, "local provenance is inconsistent")
    if resource.cache_hit is not True:
        raise _resource_error(index, "local provenance is inconsistent")


def _validate_resource_identity(resource: ResourceRecord, *, index: int) -> None:
    if type(resource.name) is not str or _RESOURCE_ID_RE.fullmatch(resource.name) is None:
        raise _resource_error(index, "name is not canonical")
    if type(resource.role) is not str or _RESOURCE_ID_RE.fullmatch(resource.role) is None:
        raise _resource_error(index, "role is not canonical")
    if type(resource.format) is not str or _RESOURCE_MEDIA_TYPE_RE.fullmatch(resource.format) is None:
        raise _resource_error(index, "media type is not canonical")
    if type(resource.sha256) is not str or _RESOURCE_SHA256_RE.fullmatch(resource.sha256) is None:
        raise _resource_error(index, "SHA-256 is not canonical")
    if type(resource.dependencies) is not tuple:
        raise _resource_error(index, "dependencies must be an exact immutable tuple")


def _validate_projected_resource_dag(graph: Mapping[str, tuple[str, ...]]) -> None:
    state: dict[str, int] = {}

    def visit(name: str) -> None:
        marker = state.get(name, 0)
        if marker == 2:
            return
        if marker == 1:
            raise _lowering_error("component resource dependencies must be acyclic")
        state[name] = 1
        for dependency in graph.get(name, ()):
            visit(dependency)
        state[name] = 2

    for resource_name in sorted(graph):
        visit(resource_name)


def _validate_composite_resource_closure(
    resources: tuple[ResourceRecord, ...],
    selected_name: str,
    entity_id: str,
) -> None:
    graph = {resource.name: resource.dependencies for resource in resources}
    reachable: set[str] = set()
    pending = [selected_name]
    while pending:
        name = pending.pop()
        if name in reachable:
            continue
        reachable.add(name)
        pending.extend(graph.get(name, ()))
    missing = sorted(set(graph) - reachable)
    if missing:
        raise _lowering_error(
            f"entity {entity_id!r} composite simulation resource dependency closure omits: {', '.join(missing)}"
        )


def _validate_local_resource_provenance(resource: ResourceRecord, *, index: int) -> None:
    if not local_provenance_is_lexically_consistent(
        local_path=resource.local_path,
        requested_uri=resource.requested_uri,
        resolved_uri=resource.resolved_uri,
        cache_hit=resource.cache_hit,
    ):
        raise _resource_error(index, "local provenance is inconsistent")


def _canonical_resource_path(resource: ResourceRecord, *, index: int) -> Path:
    authored = Path(resource.local_path)
    canonical: Path | None = None
    try:
        if authored.is_absolute():
            canonical = authored.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        canonical = None
    if canonical is None:
        raise _resource_error(index, "path is invalid")
    is_regular = False
    try:
        is_regular = canonical.is_file()
    except OSError:
        is_regular = False
    suffix = canonical.suffix.lower()
    expected_suffixes = _RESOURCE_MEDIA_SUFFIXES.get(resource.format)
    suffix_is_valid = _RESOURCE_SUFFIX_RE.fullmatch(suffix) is not None and (
        expected_suffixes is None or suffix in expected_suffixes
    )
    if canonical != authored or not is_regular or not suffix_is_valid:
        raise _resource_error(index, "must be a canonical regular file with a media-consistent suffix")
    return canonical


def _resource_sha256(path: Path) -> str | None:
    result: str | None = None
    try:
        result = streaming_file_sha256(path)
    except OSError:
        result = None
    return result


def _requested_resource_uri_is_canonical(value: str) -> bool:
    return requested_uri_is_canonical(value)


def _bounded_exact_text(value: object, *, max_characters: int) -> str | None:
    if type(value) is not str or not value or "\x00" in value or str.__len__(value) > max_characters:
        return None
    return value


def _resource_error(index: int, message: str) -> RuntimeInvariantError:
    return _lowering_error(f"component resource {index + 1} {message}")


def _initial_position(value: object, entity_id: str, joint: str) -> float:
    position_error = f"entity {entity_id!r} joint {joint!r} position must be finite"
    if value is None:
        return 0.0
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        result = _finite_float(value, position_error)
    elif isinstance(value, FrozenDict):
        if set(value) - {"position", "velocity"}:
            raise _lowering_error(f"entity {entity_id!r} joint {joint!r} has unknown initial fields")
        velocity = value.get("velocity", 0.0)
        if not isinstance(velocity, (int, float)) or isinstance(velocity, bool):
            raise _lowering_error(f"entity {entity_id!r} joint {joint!r} has unrepresentable initial velocity")
        velocity_value = _finite_float(
            velocity,
            f"entity {entity_id!r} joint {joint!r} has unrepresentable initial velocity",
        )
        if velocity_value != 0.0:
            raise _lowering_error(f"entity {entity_id!r} joint {joint!r} has unrepresentable initial velocity")
        position = value.get("position", 0.0)
        if not isinstance(position, (int, float)) or isinstance(position, bool):
            raise _lowering_error(f"entity {entity_id!r} joint {joint!r} position must be numeric")
        result = _finite_float(position, position_error)
    else:
        raise _lowering_error(f"entity {entity_id!r} joint {joint!r} initial state is invalid")
    return result


def _simulation_physical_asset(
    component: ResolvedComponent,
    entity_id: str,
    alias: BackendAlias,
) -> tuple[Path, ResourceRecord]:
    formats = alias.fastsim_articulation_asset_formats
    matches = tuple(
        resource
        for resource in component.resources
        if resource.role == "simulation" and alias.fastsim_articulation_asset_format(resource.format) is not None
    )
    if len(matches) != 1:
        accepted = ", ".join(item.media_type for item in formats)
        asset_kind = "articulation" if component.kind in {"articulation", "robot"} else "rigid-body"
        raise _lowering_error(
            f"entity {entity_id!r} requires exactly one simulation {asset_kind} resource accepted by "
            f"the FastSim {alias.alias!r} profile ({accepted})"
        )
    resource = matches[0]
    resolved: Path | None = None
    validation_failure: tuple[str, str] | None = None
    try:
        resolved = validate_local_articulation_asset(
            alias,
            media_type=resource.format,
            local_path=resource.local_path,
            sha256=resource.sha256,
            requested_uri=resource.requested_uri,
            resolved_uri=resource.resolved_uri,
            cache_hit=resource.cache_hit,
        )
    except LocalArticulationAssetError as error:
        validation_failure = (error.code, error.detail)
    if validation_failure is not None:
        code, detail = validation_failure
        messages = {
            "media_type": "resource format is not accepted by the FastSim profile",
            "path": "resource path is invalid",
            "canonical": f"resource must be a canonical regular {detail}",
            "hash": "resource could not be hashed",
            "digest": "resource digest mismatch",
            "provenance": "local resource provenance is inconsistent",
        }
        raise _lowering_error(f"entity {entity_id!r} {messages.get(code, 'resource validation failed')}")
    if resolved is None:
        raise _lowering_error(f"entity {entity_id!r} resource validation failed")
    return resolved, resource


def _simulation_composite_asset(
    component: ResolvedComponent,
    entity_id: str,
    alias: BackendAlias,
) -> tuple[Path, ResourceRecord]:
    """Select the one entry layer from a complete component-local resource DAG."""

    referenced = {dependency for resource in component.resources for dependency in resource.dependencies}
    roots = tuple(resource for resource in component.resources if resource.name not in referenced)
    accepted_roots = tuple(
        resource
        for resource in roots
        if resource.role == "simulation" and alias.fastsim_articulation_asset_format(resource.format) is not None
    )
    if len(roots) != 1 or len(accepted_roots) != 1:
        raise _lowering_error(
            f"entity {entity_id!r} composite resource DAG requires exactly one accepted simulation entry root"
        )
    resource = accepted_roots[0]
    try:
        resolved = validate_local_articulation_asset(
            alias,
            media_type=resource.format,
            local_path=resource.local_path,
            sha256=resource.sha256,
            requested_uri=resource.requested_uri,
            resolved_uri=resource.resolved_uri,
            cache_hit=resource.cache_hit,
        )
    except LocalArticulationAssetError as error:
        messages = {
            "media_type": "entry resource format is not accepted by the FastSim profile",
            "path": "entry resource path is invalid",
            "canonical": f"entry resource must be a canonical regular {error.detail}",
            "hash": "entry resource could not be hashed",
            "digest": "entry resource digest mismatch",
            "provenance": "entry resource local provenance is inconsistent",
        }
        raise _lowering_error(
            f"entity {entity_id!r} {messages.get(error.code, 'entry resource validation failed')}"
        ) from error
    return resolved, resource


def _project_physics_activation(value: object, *, physics_hz: float) -> dict[str, object] | None:
    if value is None:
        return None
    if not isinstance(value, FrozenDict) or set(value) != _PHYSICS_ACTIVATION_FIELDS:
        raise _lowering_error("runtime.physics_activation has an unsupported shape")
    mode = value["mode"]
    if type(mode) is not str or mode not in {"full", "proximity"}:
        raise _lowering_error("runtime.physics_activation.mode is unsupported")
    radius_m = _positive_float(value["radius_m"], "runtime.physics_activation.radius_m")
    update_hz = _positive_float(value["update_hz"], "runtime.physics_activation.update_hz")
    hysteresis_m = _nonnegative_float(
        value["hysteresis_m"],
        "runtime.physics_activation.hysteresis_m",
    )
    if update_hz > physics_hz:
        raise _lowering_error("runtime.physics_activation.update_hz cannot exceed runtime.physics_hz")
    if not _integer_ratio(physics_hz, update_hz):
        raise _lowering_error("runtime.physics_hz/runtime.physics_activation.update_hz must be an integer")
    if mode == "full":
        return None
    return {
        "hysteresis_m": hysteresis_m,
        "mode": mode,
        "radius_m": radius_m,
        "update_interval_steps": round(physics_hz / update_hz),
    }


def _apply_physics_activation_entity_policy(api: Any, entity_spec: object) -> object:
    if entity_spec.kind is not api.EntityKind.COMPOSITE_SCENE:
        return entity_spec
    metadata = entity_spec.metadata.to_dict()
    metadata["composite_unbound_rigid_mode"] = "static"
    return replace(entity_spec, metadata=api.FrozenMap(metadata))


def _positive_float(value: object, path: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise _lowering_error(f"{path} must be numeric")
    message = f"{path} must be finite and positive"
    result = _finite_float(value, message)
    if result <= 0.0:
        raise _lowering_error(f"{path} must be finite and positive")
    return result


def _nonnegative_float(value: object, path: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise _lowering_error(f"{path} must be numeric")
    message = f"{path} must be finite and non-negative"
    result = _finite_float(value, message)
    if result < 0.0:
        raise _lowering_error(message)
    return result


def _positive_integer(value: object, path: str) -> int:
    if type(value) is not int or value <= 0:
        raise _lowering_error(f"{path} must be a positive integer")
    return value


def _integer_ratio(numerator: float, denominator: float) -> bool:
    """Mirror the compiler's exact-rate invariant at the projection boundary."""

    ratio = numerator / denominator
    return math.isfinite(ratio) and abs(ratio - round(ratio)) < 1e-12


def _finite_vector(value: object, width: int, path: str) -> tuple[float, ...]:
    if (
        not isinstance(value, tuple)
        or len(value) != width
        or any(not isinstance(item, (int, float)) or isinstance(item, bool) for item in value)
    ):
        raise _lowering_error(f"{path} must be a {width}-element numeric tuple")
    message = f"{path} must contain only finite numbers"
    return tuple(_finite_float(item, message) for item in value)


def _finite_float(value: object, message: str) -> float:
    try:
        result = float(cast(Any, value))
    except (OverflowError, TypeError, ValueError) as error:
        raise _lowering_error(message) from error
    if not math.isfinite(result):
        raise _lowering_error(message)
    return 0.0 if result == 0.0 else result


def _canonical_zero(value: float) -> float:
    return 0.0 if value == 0.0 else value


def _lowering_error(message: str) -> RuntimeInvariantError:
    return RuntimeInvariantError(f"unirobosim.plan_lowering: {message}")


__all__ = (
    "ProjectedArticulation",
    "ProjectedCamera",
    "ProjectedDeformable",
    "ProjectedEmbeddedBaseJoints",
    "ProjectedParticleFluid",
    "ProjectedPhysicalEntity",
    "ProjectedResource",
    "UniRoboSimProjection",
    "observation_providers",
    "project_execution_plan",
)


@dataclass(frozen=True, slots=True)
class _VolumeDeformableValues:
    position: tuple[float, float, float]
    orientation: tuple[float, float, float, float]
    size: tuple[float, ...]
    resolution: tuple[int, ...]
    node_mass_kg: float
    damping: float
    self_collision: bool
    elastic_material: FrozenDict[str, Any] | None = None
    rigid_mount: FrozenDict[str, Any] | None = None
    contact_offset: float | None = None
    rest_offset: float = 0.0


def _preflight_volume_deformable(
    entity_id: str,
    entity: FrozenDict[str, Any],
    component: ResolvedComponent,
) -> _VolumeDeformableValues:
    position, orientation = _preflight_procedural_entity(
        entity_id,
        "deformable",
        entity,
        component,
        allowed_capabilities=frozenset({"soft_body"}),
    )
    if set(entity["semantics"]) != {"model"}:
        raise _lowering_error(f"entity {entity_id!r} deformable semantics must contain only model")
    params = entity["params"]
    if (not isinstance(params, FrozenDict) or not {"material", "source"}.issubset(params)
            or set(params) - {"material", "source", "rigid_mount"}):
        raise _lowering_error(f"entity {entity_id!r} params require source, material and optional rigid_mount")
    source = params["source"]
    if (
        not isinstance(source, FrozenDict)
        or set(source) != {"type", "size_xyz_m", "resolution_xyz"}
        or source["type"] != "volume_grid"
    ):
        raise _lowering_error(f"entity {entity_id!r} volume source requires volume_grid, size_xyz_m and resolution_xyz")
    size = _finite_vector(source["size_xyz_m"], 3, "volume size_xyz_m")
    if any(v <= 0 for v in size):
        raise _lowering_error("volume size_xyz_m values must be positive")
    resolution = source["resolution_xyz"]
    if (
        not isinstance(resolution, tuple)
        or len(resolution) != 3
        or any(type(v) is not int or v < 2 for v in resolution)
    ):
        raise _lowering_error("volume resolution_xyz requires three integers of at least 2")
    count = math.prod(resolution)
    if count > _MAX_DEFORMABLE_NODES:
        raise _lowering_error("generated deformable node count exceeds limit")
    material = params["material"]
    allowed = {"density_kg_m3", "node_mass_kg", "linear_damping_per_s", "self_collision", "elastic",
               "contact_offset_m", "rest_offset_m"}
    if not isinstance(material, FrozenDict) or "density_kg_m3" not in material or set(material) - allowed:
        raise _lowering_error(
            "volume material requires density_kg_m3 and known mass, damping, collision, elastic and contact fields"
        )
    density = _positive_float(material["density_kg_m3"], "density_kg_m3")
    mass = _positive_float(material.get("node_mass_kg", density * math.prod(size) / count), "node_mass_kg")
    damping = _nonnegative_float(material.get("linear_damping_per_s", 0), "linear_damping_per_s")
    collision = material.get("self_collision", False)
    if type(collision) is not bool:
        raise _lowering_error("self_collision must be boolean")
    elastic = material.get("elastic")
    if elastic is not None:
        keys = {"youngs_modulus_pa", "poissons_ratio", "static_friction", "dynamic_friction", "elasticity_damping"}
        if not isinstance(elastic, FrozenDict) or "youngs_modulus_pa" not in elastic or set(elastic) - keys:
            raise _lowering_error("elastic material requires youngs_modulus_pa and known elastic fields")
        _positive_float(elastic["youngs_modulus_pa"], "youngs_modulus_pa")
        poisson = _finite_float(elastic.get("poissons_ratio", 0.45), "poissons_ratio")
        if not -1 < poisson < 0.5:
            raise _lowering_error("poissons_ratio must be between -1 and 0.5")
        for field in ("static_friction", "dynamic_friction", "elasticity_damping"):
            if field in elastic:
                _nonnegative_float(elastic[field], field)
    mount = params.get("rigid_mount")
    if mount is not None:
        if (not isinstance(mount, FrozenDict) or not {"parent_entity_id", "node_indices"}.issubset(mount)
                or set(mount) - {"parent_entity_id", "parent_link_name", "node_indices", "coupling"}):
            raise _lowering_error("rigid_mount requires parent_entity_id, node_indices and known mounting fields")
        parent = mount["parent_entity_id"]
        if not isinstance(parent, str) or not parent.startswith(("robots.", "objects.", "articulations.")):
            raise _lowering_error("rigid_mount parent must be a physical entity ID")
        link = mount.get("parent_link_name")
        if link is not None and (not isinstance(link, str) or not link.strip()):
            raise _lowering_error("rigid_mount parent link must be non-empty")
        indices = mount["node_indices"]
        coupling = mount.get("coupling", "solver")
        if not isinstance(coupling, str) or coupling not in {"solver", "kinematic_boundary"}:
            raise _lowering_error("unknown rigid_mount coupling")
        if (not isinstance(indices, tuple) or not indices
                or any(type(i) is not int or not 0 <= i < count for i in indices)
                or len(set(indices)) != len(indices)):
            raise _lowering_error("rigid_mount node_indices must be nonempty, unique and in range")
    contact = material.get("contact_offset_m")
    rest = _nonnegative_float(material.get("rest_offset_m", 0), "rest_offset_m")
    if contact is not None:
        contact = _positive_float(contact, "contact_offset_m")
        if rest >= contact:
            raise _lowering_error("rest_offset_m must be less than contact_offset_m")
    elif rest:
        raise _lowering_error("rest_offset_m requires contact_offset_m")
    return _VolumeDeformableValues(position, orientation, size, resolution, mass, damping, collision,
                                   elastic, mount, contact, rest)


def _project_volume_deformable(
    api: Any,
    entity_id: str,
    path: EntityPath,
    entity: FrozenDict[str, Any],
    component: ResolvedComponent,
) -> tuple[ProjectedDeformable, object]:
    from itertools import permutations

    values = _preflight_volume_deformable(entity_id, entity, component)
    nx, ny, nz = values.resolution

    def index(p):
        return p[0] + nx * (p[1] + ny * p[2])

    points = tuple(
        tuple(_canonical_zero(values.size[a] * (p[a] / (values.resolution[a] - 1) - 0.5)) for a in range(3))
        for z in range(nz)
        for y in range(ny)
        for x in range(nx)
        for p in [(x, y, z)]
    )
    tets = []
    for z in range(nz - 1):
        for y in range(ny - 1):
            for x in range(nx - 1):
                for order in permutations(range(3)):
                    p = [x, y, z]
                    tet = [index(p)]
                    for axis in order:
                        p[axis] += 1
                        tet.append(index(p))
                    inversions = sum(order[i] > order[j] for i in range(3) for j in range(i + 1, 3))
                    if inversions % 2:
                        tet[1], tet[2] = tet[2], tet[1]
                    tets.append(tuple(tet))
    faces = {}
    for a, b, c, d in tets:
        for face in ((b, c, d), (a, d, c), (a, b, d), (a, c, b)):
            key = tuple(sorted(face))
            if key in faces:
                del faces[key]
            else:
                faces[key] = face
    rest = api.ArrayValue(shape=(len(points), 3), values=tuple(v for p in points for v in p), dtype="float64")
    triangles = api.ArrayValue(shape=(len(faces), 3), values=tuple(v for f in faces.values() for v in f), dtype="int64")
    tetrahedra = api.ArrayValue(shape=(len(tets), 4), values=tuple(v for t in tets for v in t), dtype="int64")
    pose = api.Pose(position=values.position, orientation_xyzw=values.orientation)
    deformable = api.DeformableBodySpec(
        topology=api.DeformableTopology.VOLUME,
        rest_positions_m=rest,
        surface_triangles=triangles,
        tetrahedra=tetrahedra,
        node_mass_kg=values.node_mass_kg,
        linear_damping_per_s=values.damping,
        self_collision=values.self_collision,
        elastic_material=(None if values.elastic_material is None
                          else api.DeformableMaterialSpec(**thaw(values.elastic_material))),
        contact_offset_m=values.contact_offset,
        rest_offset_m=values.rest_offset,
        rigid_mount=(None if values.rigid_mount is None else api.DeformableRigidMount(
            parent_path=_entity_path(api, values.rigid_mount["parent_entity_id"],
                                    {"robots": "robot", "objects": "object", "articulations": "articulation"}[
                                        values.rigid_mount["parent_entity_id"].split(".")[0]]),
            parent_link_name=values.rigid_mount.get("parent_link_name"),
            node_indices=values.rigid_mount["node_indices"],
            coupling=values.rigid_mount.get("coupling", "solver"),
        )),
    )
    spec = api.EntitySpec(
        path=path,
        kind=api.EntityKind.VOLUME_DEFORMABLE,
        pose=pose,
        deformable=deformable,
        metadata=api.FrozenMap(_procedural_metadata(entity_id, "deformable", component)),
    )
    projected = ProjectedDeformable(
        entity_id=entity_id,
        path=path,
        component_requested=component.requested,
        component_identity=component.identity,
        component_version=component.version,
        component_variant=component.variant,
        component_digest=component.manifest_sha256,
        component_manifest_source=component.manifest_source,
        pose=pose,
        node_count=len(points),
        rest_positions_m=rest,
        surface_triangles=triangles,
        node_mass_kg=values.node_mass_kg,
        linear_damping_per_s=values.damping,
        self_collision=values.self_collision,
        tetrahedra=tetrahedra,
    )
    return projected, spec
