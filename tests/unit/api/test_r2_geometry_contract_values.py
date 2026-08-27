from __future__ import annotations

import gc
import math
import weakref
from collections.abc import Mapping
from dataclasses import FrozenInstanceError, fields, replace

import pytest

from fastsim.api._safe_constructor import guard_value_constructor
from fastsim.api.frames import (
    FrameCatalogSnapshot,
    FrameDescriptor,
    FrameKind,
    FrameQueryError,
    FrameQueryErrorCode,
    TransformStamped,
)
from fastsim.api.geometry import (
    GEOMETRY_RESOURCE_BATCH_READ_LIMIT_BYTES,
    GEOMETRY_RESOURCE_DECODED_LIMIT_BYTES,
    GEOMETRY_RESOURCE_READ_LIMIT_BYTES,
    SCENE_GEOMETRY_SERVICE_ID,
    SCENE_GEOMETRY_SERVICE_KEY,
    AxisAlignedBoundingBox,
    CollisionFilterMetadata,
    GeometryAttachmentRecord,
    GeometryAxis,
    GeometryAxisConvention,
    GeometryCapabilities,
    GeometryCatalogEntry,
    GeometryCatalogSnapshot,
    GeometryContentProfile,
    GeometryDelta,
    GeometryDeltaKind,
    GeometryDeltaSubscription,
    GeometryDType,
    GeometryLocalPose,
    GeometryLocatorScheme,
    GeometryMotionClass,
    GeometryPurpose,
    GeometryQuery,
    GeometryRepresentation,
    GeometryResourceLeaseDescriptor,
    GeometryResourceReadRequest,
    GeometryResourceReadResult,
    GeometrySdfSignConvention,
    GeometryStorageKind,
    GeometryTransform,
    GeometryTransformSnapshot,
    GeometryVoxelValueSemantics,
    HeightfieldResourceSchema,
    InlineBox,
    InlineCapsule,
    InlineCompound,
    InlineCompoundPart,
    InlineCylinder,
    InlineHalfspace,
    InlineSphere,
    MeshResourceSchema,
    ResolvedGeometryResource,
    ResolvedGeometryResourceBatch,
    SceneGeometryBatchService,
    SceneGeometryError,
    SceneGeometryErrorCode,
    SceneGeometryService,
    ScopedResourceLocator,
    SdfResourceSchema,
    SignedGeometryAxis,
    VoxelResourceSchema,
    aabb_intersects_halfspace,
    validate_geometry_delta_against,
    validate_geometry_projection,
    validate_geometry_resource_binding,
)
from fastsim.api.scene import (
    SIMULATOR_EFFECTIVE_COMPONENT_IDENTITY,
    SIMULATOR_EFFECTIVE_COMPONENT_VERSION,
    SIMULATOR_EFFECTIVE_ENTITY_ID,
    SIMULATOR_EFFECTIVE_ENTITY_KIND,
    ArticulationDescriptor,
    ArticulationState,
    AttachmentState,
    EntityDescriptor,
    EntityState,
    JointDescriptor,
    LinkDescriptor,
    LinkState,
    Pose,
    SceneCatalogSnapshot,
    SceneQueryError,
    SceneQueryErrorCode,
    SceneStateSnapshot,
    Twist,
)


class HostileInt(int):
    native_handle = object()


class HostileFloat(float):
    native_handle = object()


class HostileStr(str):
    native_handle = object()


class _RetainedSidecar:
    pass


class _InvalidPortableText(str):
    def __new__(cls, sidecar: _RetainedSidecar):
        instance = str.__new__(cls, "\ud800")
        instance.sidecar = sidecar
        return instance


class _InvalidPortableTuple(tuple):
    def __new__(cls, sidecar: _RetainedSidecar):
        instance = tuple.__new__(cls, (0.0, 0.0, 0.0))
        instance.sidecar = sidecar
        return instance


class HostileEnumStr(str):
    def __new__(cls, value: str):
        instance = super().__new__(cls, value)
        instance.native_handle = object()
        instance.mutable = []
        return instance

    def __hash__(self) -> int:
        raise RuntimeError("secret native enum hash")

    @property
    def __class__(self):
        raise RuntimeError("secret native enum class")

    def __eq__(self, other: object) -> bool:
        del other
        raise RuntimeError("secret native enum equality")

    def __str__(self) -> str:
        raise RuntimeError("secret native enum text")


class HostileClassSpoof:
    def __init__(self) -> None:
        self.native_handle = object()
        self.mutable = []

    @property
    def __class__(self):
        raise RuntimeError("secret caller class")

    def __hash__(self) -> int:
        raise RuntimeError("secret caller hash")

    def __eq__(self, other: object) -> bool:
        del other
        raise RuntimeError("secret caller equality")

    def __str__(self) -> str:
        raise RuntimeError("secret caller text")


def test_traceback_safe_constructor_guard_is_idempotent() -> None:
    assert guard_value_constructor(Pose) is Pose


def _forged_success_value(*forged_bases: type):
    class ForgingMeta(type):
        @property
        def __mro__(cls):
            return (cls, *forged_bases, object)

        @property
        def __name__(cls):
            return "credential=FORGED_NAME_MUST_NOT_ESCAPE"

    class ForgedValue(metaclass=ForgingMeta):
        def __init__(self) -> None:
            self.native_handle = object()
            self.mutable = []

        @property
        def __class__(self):
            return forged_bases[0]

        def __bool__(self) -> bool:
            return True

        def __eq__(self, other: object) -> bool:
            del other
            return True

        def __float__(self) -> float:
            return 1.0

        def __hash__(self) -> int:
            return hash("collision")

        def __int__(self) -> int:
            return 1

        def __iter__(self):
            return iter(())

        def __len__(self) -> int:
            return 0

        def __str__(self) -> str:
            return "collision"

        def items(self):
            return ().__iter__()

    return ForgedValue()


class _ForgedStringMeta(type):
    @property
    def __mro__(cls):
        return (cls, bool, int, object)

    @property
    def __name__(cls):
        return "credential=FORGED_STRING_NAME_MUST_NOT_ESCAPE"


class ForgedMetadataStr(str, metaclass=_ForgedStringMeta):
    def __new__(cls, value: str):
        instance = super().__new__(cls, value)
        instance.native_handle = object()
        instance.mutable = []
        return instance

    @property
    def __class__(self):
        return bool

    def __eq__(self, other: object) -> bool:
        del other
        raise RuntimeError("secret forged string equality")

    def __hash__(self) -> int:
        raise RuntimeError("secret forged string hash")

    def __str__(self) -> str:
        raise RuntimeError("secret forged string text")


def _pose(frame_id: str = "world", xyz_m=(0.0, 0.0, 0.0)) -> Pose:
    return Pose(frame_id=frame_id, xyz_m=xyz_m, quat_xyzw=(0.0, 0.0, 0.0, 1.0))


def _local_pose(xyz_m=(0.0, 0.0, 0.0)) -> GeometryLocalPose:
    return GeometryLocalPose(xyz_m=xyz_m, quat_xyzw=(0.0, 0.0, 0.0, 1.0))


def _twist(frame_id: str = "frames.map") -> Twist:
    return Twist(frame_id, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0))


@pytest.mark.parametrize("kind", ("scene", "frame", "geometry"))
def test_public_value_rejection_traceback_releases_hostile_scalar_sidecar(kind: str) -> None:
    sidecar = _RetainedSidecar()
    retained = weakref.ref(sidecar)
    hostile = _InvalidPortableText(sidecar)
    try:
        if kind == "scene":
            Pose(hostile, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))
        elif kind == "frame":
            FrameDescriptor(hostile, FrameKind.WORLD, None)
        else:
            AxisAlignedBoundingBox(hostile, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0))
    except (TypeError, ValueError) as rejected:
        public_error = rejected
    else:  # pragma: no cover - explicit contract failure
        raise AssertionError("invalid portable Unicode was accepted")

    candidate_traceback = public_error.__traceback__
    while candidate_traceback is not None and not candidate_traceback.tb_frame.f_globals.get("__name__", "").startswith(
        "fastsim.api."
    ):
        candidate_traceback = candidate_traceback.tb_next
    assert candidate_traceback is not None
    public_error.__traceback__ = candidate_traceback
    del hostile
    del sidecar
    gc.collect()

    assert public_error.__cause__ is None
    assert public_error.__context__ is None
    assert retained() is None


def test_public_value_rejection_traceback_releases_hostile_container_sidecar() -> None:
    sidecar = _RetainedSidecar()
    retained = weakref.ref(sidecar)
    hostile = _InvalidPortableTuple(sidecar)
    try:
        Pose("world", hostile, (0.0, 0.0, 0.0, 1.0))
    except TypeError as rejected:
        public_error = rejected
    else:  # pragma: no cover - explicit contract failure
        raise AssertionError("non-exact tuple was accepted")

    candidate_traceback = public_error.__traceback__
    while candidate_traceback is not None and not candidate_traceback.tb_frame.f_globals.get("__name__", "").startswith(
        "fastsim.api."
    ):
        candidate_traceback = candidate_traceback.tb_next
    assert candidate_traceback is not None
    public_error.__traceback__ = candidate_traceback
    del hostile
    del sidecar
    gc.collect()

    assert public_error.__cause__ is None
    assert public_error.__context__ is None
    assert retained() is None


@pytest.mark.parametrize("kind", ("scene", "frame", "geometry"))
def test_public_error_rejection_traceback_releases_hostile_scalar_sidecar(kind: str) -> None:
    sidecar = _RetainedSidecar()
    retained = weakref.ref(sidecar)
    hostile = _InvalidPortableText(sidecar)
    try:
        if kind == "scene":
            SceneQueryError(SceneQueryErrorCode.ENTITY_NOT_FOUND, hostile)
        elif kind == "frame":
            FrameQueryError(FrameQueryErrorCode.FRAME_NOT_FOUND, hostile)
        else:
            SceneGeometryError(SceneGeometryErrorCode.GEOMETRY_NOT_FOUND, hostile)
    except (TypeError, ValueError) as rejected:
        public_error = rejected
    else:  # pragma: no cover - explicit contract failure
        raise AssertionError("invalid portable Unicode was accepted")

    candidate_traceback = public_error.__traceback__
    while candidate_traceback is not None and not candidate_traceback.tb_frame.f_globals.get("__name__", "").startswith(
        "fastsim.api."
    ):
        candidate_traceback = candidate_traceback.tb_next
    assert candidate_traceback is not None
    public_error.__traceback__ = candidate_traceback
    del hostile
    del sidecar
    gc.collect()

    assert public_error.__cause__ is None
    assert public_error.__context__ is None
    assert retained() is None


def _geometry_catalog_snapshot(*args, **kwargs) -> GeometryCatalogSnapshot:
    positional = (
        "run_id",
        "plan_digest",
        "generation",
        "world_revision",
        "geometry_revision",
        "entries",
    )
    values = dict(zip(positional, args, strict=False))
    values.update(kwargs)
    values.setdefault("catalog_revision", 1)
    values.setdefault("content_sha256", "e" * 64)
    return GeometryCatalogSnapshot(**values)


def _geometry_transform_snapshot(*args, **kwargs) -> GeometryTransformSnapshot:
    if args:
        raise TypeError("geometry transform test helper accepts keyword arguments only")
    kwargs.setdefault("catalog_revision", 1)
    kwargs.setdefault("catalog_content_sha256", "e" * 64)
    return GeometryTransformSnapshot(**kwargs)


def _filter(layer: str = "world") -> CollisionFilterMetadata:
    return CollisionFilterMetadata(layer=layer, collides_with=("robot", "world"))


def _triangle_bowl(geometry_id: str = "objects.bowl.collision") -> GeometryCatalogEntry:
    return GeometryCatalogEntry(
        geometry_id=geometry_id,
        entity_id="objects.bowl",
        link_id=None,
        purpose=GeometryPurpose.COLLISION,
        representation=GeometryRepresentation.TRIANGLE_MESH,
        local_pose=_pose("bowl.base"),
        scale_xyz=(1.0, 1.0, 1.0),
        motion_class=GeometryMotionClass.DYNAMIC,
        collision_filter=_filter(),
        provenance_sha256="a" * 64,
        resource_id="resources.bowl.concave_collision",
        sha256="b" * 64,
        content_profile=GeometryContentProfile.MESH_RAW_LE_V1,
    )


def _compound_bowl(geometry_id: str = "objects.bowl.proxy") -> GeometryCatalogEntry:
    compound = InlineCompound(
        parts=(
            InlineCompoundPart(
                part_id="bottom",
                local_pose=_local_pose((0.0, 0.0, 0.005)),
                scale_xyz=(1.0, 1.0, 1.0),
                primitive=InlineBox(size_xyz_m=(0.16, 0.16, 0.01)),
            ),
            InlineCompoundPart(
                part_id="wall_back",
                local_pose=_local_pose((0.0, 0.075, 0.06)),
                scale_xyz=(1.0, 1.0, 1.0),
                primitive=InlineBox(size_xyz_m=(0.16, 0.01, 0.12)),
            ),
            InlineCompoundPart(
                part_id="wall_front",
                local_pose=_local_pose((0.0, -0.075, 0.06)),
                scale_xyz=(1.0, 1.0, 1.0),
                primitive=InlineBox(size_xyz_m=(0.16, 0.01, 0.12)),
            ),
            InlineCompoundPart(
                part_id="wall_left",
                local_pose=_local_pose((-0.075, 0.0, 0.06)),
                scale_xyz=(1.0, 1.0, 1.0),
                primitive=InlineBox(size_xyz_m=(0.01, 0.14, 0.12)),
            ),
            InlineCompoundPart(
                part_id="wall_right",
                local_pose=_local_pose((0.075, 0.0, 0.06)),
                scale_xyz=(1.0, 1.0, 1.0),
                primitive=InlineBox(size_xyz_m=(0.01, 0.14, 0.12)),
            ),
        ),
    )
    return GeometryCatalogEntry(
        geometry_id=geometry_id,
        entity_id="objects.bowl",
        link_id=None,
        purpose=GeometryPurpose.PLANNING_PROXY,
        representation=GeometryRepresentation.COMPOUND,
        local_pose=_pose("bowl.base"),
        scale_xyz=(1.0, 1.0, 1.0),
        motion_class=GeometryMotionClass.DYNAMIC,
        collision_filter=_filter(),
        provenance_sha256="c" * 64,
        inline=compound,
    )


def _attachment() -> GeometryAttachmentRecord:
    return GeometryAttachmentRecord(
        attachment_id="attachments.bowl",
        parent_entity_id="robots.droid",
        child_entity_id="objects.bowl",
        parent_frame_id="droid.gripper_center",
        child_frame_id="bowl.base",
        parent_T_child=_pose("droid.gripper_center"),
        geometry_ids=("objects.bowl.collision",),
        parent_link_id="robots.droid.gripper",
    )


def _resource() -> GeometryResourceLeaseDescriptor:
    schema = MeshResourceSchema(
        vertex_dtype=GeometryDType.FLOAT32,
        vertex_shape=(100, 3),
        index_dtype=GeometryDType.UINT32,
        index_shape=(200, 3),
    )
    return GeometryResourceLeaseDescriptor(
        run_id="run-1",
        plan_digest="d" * 64,
        generation=2,
        catalog_revision=1,
        geometry_revision=2,
        catalog_content_sha256="e" * 64,
        lease_token="lease-1",
        resource_id="resources.bowl.concave_collision",
        geometry_id="objects.bowl.collision",
        representation=GeometryRepresentation.TRIANGLE_MESH,
        storage_kind=GeometryStorageKind.MMAP,
        locator=ScopedResourceLocator(GeometryLocatorScheme.MMAP, "locator-1"),
        format=GeometryContentProfile.MESH_RAW_LE_V1,
        units="m",
        axis_convention=GeometryAxisConvention(
            up_axis=SignedGeometryAxis.POSITIVE_Z,
            forward_axis=SignedGeometryAxis.POSITIVE_X,
        ),
        schema=schema,
        byte_size=schema.decoded_byte_size,
        sha256="b" * 64,
    )


def _geometry_catalog(
    *,
    generation: int = 2,
    entries: tuple[GeometryCatalogEntry, ...] | None = None,
) -> GeometryCatalogSnapshot:
    return _geometry_catalog_snapshot(
        run_id="run-1",
        plan_digest="d" * 64,
        generation=generation,
        world_revision=4,
        geometry_revision=2,
        entries=(_triangle_bowl(),) if entries is None else entries,
    )


def _geometry_capabilities() -> GeometryCapabilities:
    return GeometryCapabilities(
        representations=(GeometryRepresentation.BOX, GeometryRepresentation.TRIANGLE_MESH),
        storage_kinds=(GeometryStorageKind.INLINE, GeometryStorageKind.MMAP),
        content_profiles=(GeometryContentProfile.MESH_RAW_LE_V1,),
        max_catalog_entries=100,
        max_subscription_capacity=16,
        max_resource_bytes=1_000_000,
        max_decoded_resource_bytes=1_000_000,
        supports_structural_deltas=True,
        supports_transform_deltas=True,
    )


def _scoped_scene_state_and_frames() -> tuple[SceneCatalogSnapshot, SceneStateSnapshot, FrameCatalogSnapshot]:
    scene = SceneCatalogSnapshot(
        run_id="run-1",
        plan_digest="d" * 64,
        generation=1,
        catalog_revision=1,
        content_sha256="c" * 64,
        entities=(
            EntityDescriptor(
                entity_id="objects.bowl",
                authored_name="Bowl",
                kind="rigid",
                enabled=True,
                component_identity="object://bowl",
                component_version="1.0.0",
                frame_ids=("bowl.base",),
                geometry_ids=("objects.bowl.collision",),
            ),
            EntityDescriptor(
                entity_id="robots.droid",
                authored_name="DROID",
                kind="robot",
                enabled=True,
                component_identity="robot://droid",
                component_version="1.0.0",
                link_ids=("robots.droid.gripper",),
                frame_ids=("droid.base", "droid.gripper_center"),
            ),
        ),
        links=(
            LinkDescriptor(
                link_id="robots.droid.gripper",
                entity_id="robots.droid",
                authored_name="gripper",
                frame_id="droid.gripper_center",
            ),
        ),
        articulations=(),
    )
    frames = FrameCatalogSnapshot(
        run_id="run-1",
        plan_digest="d" * 64,
        generation=1,
        catalog_revision=1,
        content_sha256="f" * 64,
        frames=(
            FrameDescriptor(
                frame_id="bowl.base",
                kind=FrameKind.BASE,
                parent_frame_id="frames.map",
                owner_entity_id="objects.bowl",
            ),
            FrameDescriptor(
                frame_id="droid.base",
                kind=FrameKind.BASE,
                parent_frame_id="frames.map",
                owner_entity_id="robots.droid",
            ),
            FrameDescriptor(
                frame_id="droid.gripper_center",
                kind=FrameKind.LINK,
                parent_frame_id="droid.base",
                owner_entity_id="robots.droid",
                owner_link_id="robots.droid.gripper",
            ),
            FrameDescriptor(
                frame_id="frames.map",
                kind=FrameKind.WORLD,
                parent_frame_id=None,
            ),
        ),
    )
    state = SceneStateSnapshot(
        run_id="run-1",
        generation=1,
        sim_tick=10,
        sim_time_s=0.2,
        sequence=3,
        captured_monotonic_ns=90,
        world_revision=4,
        catalog_revision=1,
        catalog_content_sha256="c" * 64,
        attachment_revision=1,
        entity_states=(
            EntityState("objects.bowl", _pose("frames.map"), _twist()),
            EntityState("robots.droid", _pose("frames.map"), _twist()),
        ),
        link_states=(LinkState("robots.droid.gripper", _pose("frames.map"), _twist()),),
        articulation_states=(),
        attachments=(
            AttachmentState(
                attachment_id="attachments.bowl",
                parent_entity_id="robots.droid",
                child_entity_id="objects.bowl",
                parent_frame_id="droid.gripper_center",
                child_frame_id="bowl.base",
                parent_T_child=_pose("droid.gripper_center"),
                geometry_ids=("objects.bowl.collision",),
                parent_link_id="robots.droid.gripper",
            ),
        ),
    )
    return scene, state, frames


def _delta(kind: GeometryDeltaKind, **changes) -> GeometryDelta:
    values = {
        "run_id": "run-1",
        "generation": 1,
        "sim_tick": 20,
        "sim_time_s": 0.4,
        "sequence": 4,
        "captured_monotonic_ns": 100,
        "base_sequence": 3,
        "previous_world_revision": 4,
        "world_revision": 5,
        "previous_catalog_revision": 1,
        "catalog_revision": 1,
        "previous_catalog_content_sha256": "e" * 64,
        "catalog_content_sha256": "e" * 64,
        "previous_geometry_revision": 2,
        "geometry_revision": 2,
        "previous_transform_revision": 8,
        "transform_revision": 8,
        "previous_attachment_revision": 1,
        "attachment_revision": 1,
        "world_frame_id": "frames.map",
        "kind": kind,
    }
    values.update(changes)
    if kind is GeometryDeltaKind.RESYNC:
        values["previous_catalog_content_sha256"] = None
        values["catalog_content_sha256"] = None
    elif kind is GeometryDeltaKind.STRUCTURAL and (
        values.get("upserted_entries") or values.get("removed_geometry_ids")
    ):
        values.setdefault("catalog_revision", 2)
        if "catalog_revision" not in changes:
            values["catalog_revision"] = 2
        values["catalog_content_sha256"] = "d" * 64
    return GeometryDelta(**values)


def _scoped_projection() -> tuple[
    SceneCatalogSnapshot,
    SceneStateSnapshot,
    FrameCatalogSnapshot,
    GeometryCatalogSnapshot,
    GeometryTransformSnapshot,
]:
    scene, state, frames = _scoped_scene_state_and_frames()
    catalog = _geometry_catalog(generation=1)
    snapshot = _geometry_transform_snapshot(
        run_id="run-1",
        generation=1,
        sim_tick=10,
        sim_time_s=0.2,
        sequence=3,
        captured_monotonic_ns=90,
        world_revision=4,
        geometry_revision=2,
        transform_revision=7,
        attachment_revision=1,
        world_frame_id="frames.map",
        transforms=(GeometryTransform("objects.bowl.collision", _pose("frames.map")),),
        attachments=(_attachment(),),
    )
    return scene, state, frames, catalog, snapshot


def _committed_frame_transforms(
    state: SceneStateSnapshot,
    frames: FrameCatalogSnapshot,
    *,
    poses: Mapping[str, Pose] | None = None,
) -> tuple[TransformStamped, ...]:
    overrides = {} if poses is None else poses
    return tuple(
        TransformStamped(
            run_id=state.run_id,
            generation=state.generation,
            sim_tick=state.sim_tick,
            sim_time_s=state.sim_time_s,
            sequence=state.sequence,
            captured_monotonic_ns=state.captured_monotonic_ns,
            world_revision=state.world_revision,
            catalog_revision=frames.catalog_revision,
            catalog_content_sha256=frames.content_sha256,
            transform_revision=7,
            target_frame="frames.map",
            source_frame=frame.frame_id,
            target_T_source=overrides.get(frame.frame_id, _pose("frames.map")),
        )
        for frame in frames.frames
    )


def _articulated_projection() -> tuple[
    SceneCatalogSnapshot,
    SceneStateSnapshot,
    FrameCatalogSnapshot,
    GeometryCatalogSnapshot,
    GeometryTransformSnapshot,
]:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    robot = replace(
        scene.entities[1],
        link_ids=("robots.droid.finger", "robots.droid.gripper"),
        frame_ids=("droid.base", "droid.finger", "droid.finger_joint", "droid.gripper_center"),
    )
    finger_link = LinkDescriptor(
        link_id="robots.droid.finger",
        entity_id="robots.droid",
        authored_name="finger",
        frame_id="droid.finger",
        parent_link_id="robots.droid.gripper",
    )
    joint = JointDescriptor(
        joint_id="robots.droid.finger_joint",
        authored_name="finger joint",
        parent_link_id="robots.droid.gripper",
        child_link_id="robots.droid.finger",
        joint_type="prismatic",
        axis_frame_id="droid.finger_joint",
        axis_xyz=(0.0, 0.0, 1.0),
        position_unit="m",
        lower=0.0,
        upper=0.04,
    )
    articulation = ArticulationDescriptor("robots.droid", (joint,))
    articulated_scene = replace(
        scene,
        entities=(scene.entities[0], robot),
        links=(finger_link, scene.links[0]),
        articulations=(articulation,),
    )
    finger_frame = FrameDescriptor(
        frame_id="droid.finger",
        kind=FrameKind.LINK,
        parent_frame_id="droid.finger_joint",
        owner_entity_id="robots.droid",
        owner_link_id="robots.droid.finger",
    )
    joint_frame = FrameDescriptor(
        frame_id="droid.finger_joint",
        kind=FrameKind.JOINT,
        parent_frame_id="droid.gripper_center",
        owner_entity_id="robots.droid",
        owner_link_id="robots.droid.finger",
    )
    articulated_frames = replace(
        frames,
        frames=tuple(sorted((*frames.frames, finger_frame, joint_frame), key=lambda item: item.frame_id)),
    )
    finger_state = LinkState("robots.droid.finger", _pose("frames.map"), _twist())
    articulation_state = ArticulationState(
        entity_id="robots.droid",
        joint_ids=("robots.droid.finger_joint",),
        positions=(0.01,),
        velocities=(0.0,),
        position_units=("m",),
        velocity_units=("m/s",),
    )
    articulated_state = replace(
        state,
        link_states=tuple(sorted((*state.link_states, finger_state), key=lambda item: item.link_id)),
        articulation_states=(articulation_state,),
    )
    return articulated_scene, articulated_state, articulated_frames, catalog, snapshot


def test_service_identity_and_enum_values_are_frozen_exact_contract() -> None:
    assert SCENE_GEOMETRY_SERVICE_KEY == "scene.geometry"
    assert SCENE_GEOMETRY_SERVICE_ID == "fastsim.scene.geometry@2"
    assert {item.value for item in GeometryRepresentation} == {
        "box",
        "sphere",
        "capsule",
        "cylinder",
        "convex_mesh",
        "triangle_mesh",
        "sdf",
        "voxel",
        "heightfield",
        "compound",
        "halfspace",
    }
    assert {item.value for item in GeometryPurpose} == {"collision", "visual", "planning_proxy"}


def test_concave_bowl_can_be_authored_as_triangle_mesh_without_convex_fallback() -> None:
    bowl = _triangle_bowl()
    assert bowl.representation is GeometryRepresentation.TRIANGLE_MESH
    assert bowl.resource_id == "resources.bowl.concave_collision"
    assert bowl.content_profile is GeometryContentProfile.MESH_RAW_LE_V1
    assert bowl.resolution_key == (
        "objects.bowl.collision",
        GeometryRepresentation.TRIANGLE_MESH,
        "b" * 64,
    )
    assert bowl.inline is None
    with pytest.raises(ValueError, match="resource identity or inline shape"):
        replace(bowl, resource_id=None, sha256=None, content_profile=None)
    with pytest.raises(ValueError, match="requires a supported v1 content profile"):
        replace(bowl, content_profile=None)
    with pytest.raises(ValueError, match=r"does not match.*content profile"):
        replace(
            bowl,
            content_profile=GeometryContentProfile.SDF_DENSE_RAW_LE_V1,
        )
    with pytest.raises(ValueError, match="inline geometry must exactly match"):
        replace(
            bowl,
            representation=GeometryRepresentation.SPHERE,
            resource_id=None,
            sha256=None,
            content_profile=None,
            inline=InlineBox(size_xyz_m=(0.1, 0.1, 0.1)),
        )
    with pytest.raises(ValueError, match="inline geometry must exactly match"):
        replace(
            bowl,
            representation=GeometryRepresentation.BOX,
            resource_id=None,
            sha256=None,
            content_profile=None,
            inline=InlineHalfspace(),
        )


def test_open_container_can_use_a_deterministic_compound_proxy_without_mesh_bytes() -> None:
    bowl = _compound_bowl()
    assert bowl.representation is GeometryRepresentation.COMPOUND
    assert tuple(part.part_id for part in bowl.inline.parts) == (
        "bottom",
        "wall_back",
        "wall_front",
        "wall_left",
        "wall_right",
    )
    # This is a representability fixture: the centre above the bottom is not
    # occupied by any wall primitive, and no primitive closes the open top.
    interior_point = (0.0, 0.0, 0.06)
    assert all(
        any(
            abs(point - centre) > size / 2.0
            for point, centre, size in zip(
                interior_point,
                part.local_pose.xyz_m,
                part.primitive.size_xyz_m,
                strict=True,
            )
        )
        for part in bowl.inline.parts
    )
    assert bowl.resource_id is None
    assert bowl.resolution_key is None
    with pytest.raises(ValueError, match="deterministic"):
        replace(bowl.inline, parts=tuple(reversed(bowl.inline.parts)))
    with pytest.raises(TypeError, match="exact inline primitive"):
        replace(bowl.inline.parts[0], primitive=bowl.inline)  # type: ignore[arg-type]


def test_inline_shapes_and_scale_are_strictly_positive_finite_frozen_values() -> None:
    box = InlineBox(size_xyz_m=(0.1, 0.2, 0.3))
    with pytest.raises(FrozenInstanceError):
        box.size_xyz_m = (1.0, 1.0, 1.0)  # type: ignore[misc]
    with pytest.raises(ValueError, match="positive"):
        replace(box, size_xyz_m=(0.1, 0.0, 0.3))
    with pytest.raises(ValueError, match="finite"):
        replace(_compound_bowl(), scale_xyz=(1.0, float("nan"), 1.0))


def test_halfspace_is_a_dimensionless_inline_plane_with_exact_unit_scale() -> None:
    ground = replace(
        _triangle_bowl("environment.ground"),
        entity_id="environment.ground-owner",
        representation=GeometryRepresentation.HALFSPACE,
        local_pose=_pose("environment.ground-frame"),
        motion_class=GeometryMotionClass.STATIC,
        resource_id=None,
        sha256=None,
        content_profile=None,
        inline=InlineHalfspace(),
    )
    assert ground.inline == InlineHalfspace()
    assert fields(InlineHalfspace) == ()
    assert ground.scale_xyz == (1.0, 1.0, 1.0)
    assert ground.resource_id is None
    with pytest.raises(ValueError, match="exact unit scale"):
        replace(ground, scale_xyz=(2.0, 1.0, 1.0))
    with pytest.raises(ValueError, match=r"does not match.*content profile"):
        replace(
            ground,
            resource_id="resources.ground",
            sha256="a" * 64,
            content_profile=GeometryContentProfile.MESH_RAW_LE_V1,
        )


def test_halfspace_aabb_intersection_is_exact_for_translation_rotation_and_touching() -> None:
    identity = _pose("world")
    assert aabb_intersects_halfspace(AxisAlignedBoundingBox("world", (-1.0, -1.0, -1.0), (1.0, 1.0, -0.1)), identity)
    assert aabb_intersects_halfspace(AxisAlignedBoundingBox("world", (-1.0, -1.0, -0.1), (1.0, 1.0, 0.1)), identity)
    assert aabb_intersects_halfspace(AxisAlignedBoundingBox("world", (-1.0, -1.0, 0.0), (1.0, 1.0, 1.0)), identity)
    assert not aabb_intersects_halfspace(
        AxisAlignedBoundingBox("world", (-1.0, -1.0, 0.1), (1.0, 1.0, 1.0)),
        identity,
    )

    translated = _pose("world", (0.0, 0.0, 1.0))
    assert aabb_intersects_halfspace(
        AxisAlignedBoundingBox("world", (-1.0, -1.0, 0.5), (1.0, 1.0, 0.9)),
        translated,
    )
    assert not aabb_intersects_halfspace(
        AxisAlignedBoundingBox("world", (-1.0, -1.0, 1.1), (1.0, 1.0, 2.0)),
        translated,
    )

    flipped = Pose("world", (0.0, 0.0, 0.0), (0.0, 1.0, 0.0, 0.0))
    assert aabb_intersects_halfspace(
        AxisAlignedBoundingBox("world", (-1.0, -1.0, 0.1), (1.0, 1.0, 1.0)),
        flipped,
    )
    assert not aabb_intersects_halfspace(
        AxisAlignedBoundingBox("world", (-1.0, -1.0, -1.0), (1.0, 1.0, -0.1)),
        flipped,
    )

    half_sqrt = math.sqrt(0.5)
    normal_x = Pose("world", (0.0, 0.0, 0.0), (0.0, half_sqrt, 0.0, half_sqrt))
    assert aabb_intersects_halfspace(
        AxisAlignedBoundingBox("world", (-1.0, -0.1, -0.1), (-0.1, 0.1, 0.1)),
        normal_x,
    )
    assert not aabb_intersects_halfspace(
        AxisAlignedBoundingBox("world", (0.1, -0.1, -0.1), (1.0, 0.1, 0.1)),
        normal_x,
    )
    with pytest.raises(ValueError, match="same explicit frame"):
        aabb_intersects_halfspace(
            AxisAlignedBoundingBox("map", (-1.0, -1.0, -1.0), (1.0, 1.0, 1.0)),
            identity,
        )


def test_catalog_is_bounded_deterministic_and_contains_no_resource_locator_or_mesh_payload() -> None:
    catalog = _geometry_catalog_snapshot(
        run_id="run-1",
        plan_digest="d" * 64,
        generation=1,
        world_revision=3,
        geometry_revision=2,
        entries=(_triangle_bowl(), _compound_bowl()),
    )
    assert tuple(entry.geometry_id for entry in catalog.entries) == (
        "objects.bowl.collision",
        "objects.bowl.proxy",
    )
    forbidden = {"path", "locator", "vertices", "indices", "mesh_bytes", "native_handle"}
    assert forbidden.isdisjoint(field.name for field in fields(GeometryCatalogEntry))
    assert forbidden.isdisjoint(field.name for field in fields(GeometryCatalogSnapshot))
    with pytest.raises(ValueError, match="deterministic"):
        replace(catalog, entries=tuple(reversed(catalog.entries)))
    with pytest.raises(ValueError, match="unique"):
        replace(catalog, entries=(catalog.entries[0], catalog.entries[0]))
    with pytest.raises(TypeError, match="lowercase SHA-256"):
        replace(catalog, plan_digest="D" * 64)


def test_query_supports_all_frozen_filters_and_never_reorders_silently() -> None:
    query = GeometryQuery(
        entity_ids=("objects.bowl",),
        aabb=AxisAlignedBoundingBox("world", (-1.0, -1.0, 0.0), (1.0, 1.0, 2.0)),
        motion_classes=(GeometryMotionClass.DYNAMIC, GeometryMotionClass.STATIC),
        collision_layers=("robot", "world"),
        purposes=(GeometryPurpose.COLLISION,),
        representations=(GeometryRepresentation.COMPOUND, GeometryRepresentation.TRIANGLE_MESH),
    )
    assert query.aabb.frame_id == "world"
    with pytest.raises(ValueError, match="deterministic"):
        replace(query, collision_layers=("world", "robot"))
    with pytest.raises(ValueError, match="minimum"):
        AxisAlignedBoundingBox("world", (1.0, 0.0, 0.0), (0.0, 1.0, 1.0))
    with pytest.raises(ValueError, match="unsupported"):
        GeometryQuery(representations=("single_convex_bowl",))  # type: ignore[arg-type]


def test_capabilities_are_explicit_and_unsupported_representation_is_fail_closed() -> None:
    capabilities = _geometry_capabilities()
    assert capabilities.supports(GeometryRepresentation.TRIANGLE_MESH)
    assert not capabilities.supports(GeometryRepresentation.CONVEX_MESH)
    assert not capabilities.supports("single_convex_bowl")
    assert capabilities.supports_content(
        GeometryRepresentation.TRIANGLE_MESH,
        GeometryContentProfile.MESH_RAW_LE_V1,
    )
    assert not capabilities.supports_content(
        GeometryRepresentation.SDF,
        GeometryContentProfile.MESH_RAW_LE_V1,
    )
    with pytest.raises(ValueError, match="deterministic"):
        replace(capabilities, representations=tuple(reversed(capabilities.representations)))
    with pytest.raises(ValueError, match="max_catalog_entries cannot exceed"):
        replace(capabilities, max_catalog_entries=100_001)
    with pytest.raises(ValueError, match="max_subscription_capacity cannot exceed"):
        replace(capabilities, max_subscription_capacity=4097)
    with pytest.raises(ValueError, match="compatible content profile"):
        replace(
            capabilities,
            representations=(GeometryRepresentation.SDF,),
        )


def test_resource_descriptor_is_digest_pinned_and_exposes_no_arbitrary_path_or_native_handle() -> None:
    descriptor = _resource()
    assert descriptor.plan_digest == "d" * 64
    assert descriptor.resolution_key == (
        "objects.bowl.collision",
        GeometryRepresentation.TRIANGLE_MESH,
        "b" * 64,
    )
    assert descriptor.locator == ScopedResourceLocator(GeometryLocatorScheme.MMAP, "locator-1")
    assert descriptor.format is GeometryContentProfile.MESH_RAW_LE_V1
    assert descriptor.byte_size == descriptor.decoded_byte_size == 3600
    assert not hasattr(descriptor, "local_path")
    assert not hasattr(descriptor, "native_handle")
    with pytest.raises(TypeError, match="lowercase SHA-256"):
        replace(descriptor, sha256="B" * 64)
    with pytest.raises(ValueError, match="match storage_kind"):
        replace(
            descriptor,
            locator=ScopedResourceLocator(GeometryLocatorScheme.READONLY_FILE, "locator-1"),
        )
    with pytest.raises(TypeError, match="path-free identifier"):
        ScopedResourceLocator(GeometryLocatorScheme.MMAP, "/tmp/raw-mesh.bin")
    with pytest.raises(TypeError, match="path-free identifier"):
        ScopedResourceLocator(GeometryLocatorScheme.MMAP, "C:/raw-mesh.bin")
    with pytest.raises(TypeError, match="path-free identifier"):
        ScopedResourceLocator(GeometryLocatorScheme.MMAP, "tmp/raw-mesh.bin")


def test_provider_stream_resource_descriptor_is_opaque_digest_pinned_and_capability_declared() -> None:
    descriptor = replace(
        _resource(),
        storage_kind=GeometryStorageKind.PROVIDER_STREAM,
        locator=ScopedResourceLocator(
            GeometryLocatorScheme.PROVIDER_STREAM,
            "provider-lease-7f2d",
        ),
    )
    capabilities = replace(
        _geometry_capabilities(),
        storage_kinds=(GeometryStorageKind.INLINE, GeometryStorageKind.PROVIDER_STREAM),
    )

    assert descriptor.storage_kind is GeometryStorageKind.PROVIDER_STREAM
    assert descriptor.locator.scheme is GeometryLocatorScheme.PROVIDER_STREAM
    assert descriptor.locator.opaque_id == "provider-lease-7f2d"
    assert descriptor.resolution_key == (
        "objects.bowl.collision",
        GeometryRepresentation.TRIANGLE_MESH,
        "b" * 64,
    )
    assert capabilities.storage_kinds == (
        GeometryStorageKind.INLINE,
        GeometryStorageKind.PROVIDER_STREAM,
    )


def test_inline_storage_remains_catalog_only_and_cannot_create_a_resource_lease() -> None:
    with pytest.raises(ValueError, match="inline catalog storage"):
        replace(
            _resource(),
            storage_kind=GeometryStorageKind.INLINE,
            locator=ScopedResourceLocator(GeometryLocatorScheme.INLINE, "inline-catalog-only"),
        )


@pytest.mark.parametrize(
    "storage_kind",
    (
        GeometryStorageKind.MMAP,
        GeometryStorageKind.READONLY_FILE,
        GeometryStorageKind.SHARED_MEMORY,
    ),
)
def test_provider_stream_locator_rejects_every_other_storage_kind(storage_kind) -> None:
    with pytest.raises(ValueError, match="match storage_kind"):
        replace(
            _resource(),
            storage_kind=storage_kind,
            locator=ScopedResourceLocator(
                GeometryLocatorScheme.PROVIDER_STREAM,
                "provider-lease-7f2d",
            ),
        )


@pytest.mark.parametrize(
    "locator_scheme",
    (
        GeometryLocatorScheme.INLINE,
        GeometryLocatorScheme.MMAP,
        GeometryLocatorScheme.READONLY_FILE,
        GeometryLocatorScheme.SHARED_MEMORY,
    ),
)
def test_provider_stream_storage_rejects_every_other_locator_scheme(locator_scheme) -> None:
    with pytest.raises(ValueError, match="match storage_kind"):
        replace(
            _resource(),
            storage_kind=GeometryStorageKind.PROVIDER_STREAM,
            locator=ScopedResourceLocator(locator_scheme, "provider-lease-7f2d"),
        )


def test_provider_stream_enums_canonicalize_hostile_string_subclasses() -> None:
    capabilities = replace(
        _geometry_capabilities(),
        storage_kinds=(HostileEnumStr("provider_stream"),),
    )
    locator = ScopedResourceLocator(
        HostileEnumStr("fastsim-provider-stream"),
        "provider-lease-hostile",
    )
    descriptor = replace(
        _resource(),
        storage_kind=HostileEnumStr("provider_stream"),
        locator=locator,
    )

    assert capabilities.storage_kinds == (GeometryStorageKind.PROVIDER_STREAM,)
    assert type(capabilities.storage_kinds[0]) is GeometryStorageKind
    assert locator.scheme is GeometryLocatorScheme.PROVIDER_STREAM
    assert type(locator.scheme) is GeometryLocatorScheme
    assert descriptor.storage_kind is GeometryStorageKind.PROVIDER_STREAM
    assert type(descriptor.storage_kind) is GeometryStorageKind


def test_mesh_resource_profile_requires_exact_safe_dtype_shape_and_raw_byte_size() -> None:
    descriptor = _resource()
    assert descriptor.vertex_dtype is GeometryDType.FLOAT32
    assert descriptor.vertex_shape == (100, 3)
    assert descriptor.index_dtype is GeometryDType.UINT32
    assert descriptor.index_shape == (200, 3)
    with pytest.raises(ValueError, match="vertex dtype must be float"):
        MeshResourceSchema(
            GeometryDType.UINT8,
            (100, 3),
            GeometryDType.UINT32,
            (200, 3),
        )
    with pytest.raises(ValueError, match="unsigned integer dtype"):
        MeshResourceSchema(
            GeometryDType.FLOAT32,
            (100, 3),
            GeometryDType.FLOAT32,
            (200, 3),
        )
    with pytest.raises(ValueError, match="exact N x 3"):
        MeshResourceSchema(
            GeometryDType.FLOAT32,
            (100, 4),
            GeometryDType.UINT32,
            (200, 3),
        )
    with pytest.raises(TypeError, match="rank-2"):
        MeshResourceSchema(
            GeometryDType.FLOAT32,
            (HostileInt(100), 3),
            GeometryDType.UINT32,
            (200, 3),
        )
    with pytest.raises(ValueError, match=r"shape product.*decoded"):
        MeshResourceSchema(
            GeometryDType.FLOAT64,
            (2**31 - 1, 3),
            GeometryDType.UINT64,
            (1, 3),
        )
    with pytest.raises(ValueError, match="byte_size must equal"):
        replace(descriptor, byte_size=1)
    with pytest.raises(ValueError, match="representation does not match"):
        replace(descriptor, representation=GeometryRepresentation.SDF)


@pytest.mark.parametrize(
    ("representation", "profile", "schema"),
    (
        (
            GeometryRepresentation.SDF,
            GeometryContentProfile.SDF_DENSE_RAW_LE_V1,
            SdfResourceSchema(
                GeometryDType.FLOAT32,
                (8, 9, 10),
                (-0.1, -0.1, -0.1),
                (0.01, 0.01, 0.01),
            ),
        ),
        (
            GeometryRepresentation.VOXEL,
            GeometryContentProfile.VOXEL_DENSE_RAW_LE_V1,
            VoxelResourceSchema(
                GeometryDType.UINT8,
                (8, 9, 10),
                (-0.1, -0.1, -0.1),
                (0.01, 0.01, 0.01),
            ),
        ),
        (
            GeometryRepresentation.HEIGHTFIELD,
            GeometryContentProfile.HEIGHTFIELD_DENSE_RAW_LE_V1,
            HeightfieldResourceSchema(
                GeometryDType.FLOAT32,
                (9, 10),
                (-0.1, -0.1),
                (0.01, 0.01),
                1.0,
            ),
        ),
    ),
)
def test_grid_resource_profiles_have_representation_specific_metadata_and_bounds(
    representation: GeometryRepresentation,
    profile: GeometryContentProfile,
    schema: SdfResourceSchema | VoxelResourceSchema | HeightfieldResourceSchema,
) -> None:
    descriptor = replace(
        _resource(),
        representation=representation,
        format=profile,
        schema=schema,
        byte_size=schema.decoded_byte_size,
    )
    assert descriptor.decoded_byte_size == descriptor.byte_size
    assert descriptor.vertex_dtype is None
    with pytest.raises(TypeError, match="requires exact"):
        replace(descriptor, schema=_resource().schema)


@pytest.mark.parametrize(
    "representation",
    (
        GeometryRepresentation.BOX,
        GeometryRepresentation.SPHERE,
        GeometryRepresentation.CAPSULE,
        GeometryRepresentation.CYLINDER,
        GeometryRepresentation.COMPOUND,
    ),
)
def test_resource_descriptor_rejects_inline_only_catalog_representations(
    representation: GeometryRepresentation,
) -> None:
    with pytest.raises(ValueError, match="inline catalog representations"):
        replace(_resource(), representation=representation)


def test_resource_descriptor_is_frozen_and_exposes_no_post_init_slot_mutator() -> None:
    descriptor = _resource()
    before = (descriptor.vertex_dtype, descriptor.vertex_shape)
    assert not hasattr(descriptor, "_validate_array")
    assert (descriptor.vertex_dtype, descriptor.vertex_shape) == before
    with pytest.raises(FrozenInstanceError):
        descriptor.byte_size = 1  # type: ignore[misc]


def test_resolved_resource_requires_an_exact_locked_catalog_binding() -> None:
    catalog = _geometry_catalog()
    descriptor = _resource()
    capabilities = _geometry_capabilities()
    assert validate_geometry_resource_binding(catalog, descriptor, capabilities) == catalog.entries[0]

    for changed, code in (
        (replace(descriptor, run_id="run-2"), "PLANNING_INPUT_STALE"),
        (replace(descriptor, plan_digest="e" * 64), "PLANNING_INPUT_STALE"),
        (replace(descriptor, generation=3), "PLANNING_INPUT_STALE"),
        (replace(descriptor, catalog_revision=2), "PLANNING_INPUT_STALE"),
        (replace(descriptor, geometry_revision=3), "PLANNING_INPUT_STALE"),
        (replace(descriptor, catalog_content_sha256="f" * 64), "PLANNING_INPUT_STALE"),
        (replace(descriptor, geometry_id="objects.missing"), "GEOMETRY_NOT_FOUND"),
        (
            replace(descriptor, representation=GeometryRepresentation.CONVEX_MESH),
            "REPRESENTATION_UNAVAILABLE",
        ),
        (replace(descriptor, resource_id="resources.wrong"), "GEOMETRY_HASH_MISMATCH"),
        (replace(descriptor, sha256="c" * 64), "GEOMETRY_HASH_MISMATCH"),
    ):
        with pytest.raises(SceneGeometryError) as captured:
            validate_geometry_resource_binding(catalog, changed, capabilities)
        assert captured.value.code == code

    with pytest.raises(SceneGeometryError) as captured_capability:
        validate_geometry_resource_binding(
            catalog,
            descriptor,
            replace(capabilities, max_resource_bytes=3000, max_decoded_resource_bytes=3000),
        )
    assert captured_capability.value.code == "REPRESENTATION_UNAVAILABLE"


def test_compound_children_use_exact_frame_free_geometry_local_coordinates() -> None:
    entry = _compound_bowl()
    assert all(type(part.local_pose) is GeometryLocalPose for part in entry.inline.parts)
    assert all(not hasattr(part.local_pose, "frame_id") for part in entry.inline.parts)
    with pytest.raises(TypeError, match="exact GeometryLocalPose"):
        replace(entry.inline.parts[0], local_pose=_pose("bowl.base"))
    with pytest.raises(ValueError, match="unit quaternion"):
        GeometryLocalPose((0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 2.0))
    canonical = GeometryLocalPose((0.0, 0.0, 0.0), (0.0, 0.0, 0.0, -1.0))
    assert canonical.quat_xyzw == (0.0, 0.0, 0.0, 1.0)
    half_turn = GeometryLocalPose((0.0, 0.0, 0.0), (-1.0, 0.0, 0.0, 0.0))
    assert half_turn.quat_xyzw == (1.0, 0.0, 0.0, 0.0)
    with pytest.raises(FrozenInstanceError):
        canonical.xyz_m = (1.0, 0.0, 0.0)  # type: ignore[misc]


@pytest.mark.parametrize(
    ("xyz_m", "quat_xyzw"),
    (
        ((float("nan"), 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)),
        ((float("inf"), 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)),
        ((0.0, 0.0, 0.0), (float("nan"), 0.0, 0.0, 1.0)),
        ((0.0, 0.0, 0.0), (0.0, 0.0, float("-inf"), 1.0)),
    ),
)
def test_geometry_local_pose_rejects_non_finite_translation_and_rotation(
    xyz_m: tuple[float, float, float],
    quat_xyzw: tuple[float, float, float, float],
) -> None:
    with pytest.raises(ValueError, match="finite"):
        GeometryLocalPose(xyz_m=xyz_m, quat_xyzw=quat_xyzw)


def test_compound_part_pose_composes_after_the_enclosing_geometry_pose() -> None:
    half_sqrt = math.sqrt(0.5)
    parent_frame_T_geometry = Pose(
        frame_id="kitchen.counter",
        xyz_m=(1.0, 2.0, 3.0),
        quat_xyzw=(0.0, 0.0, half_sqrt, half_sqrt),
    )
    geometry_T_part = GeometryLocalPose(
        xyz_m=(0.25, 0.0, 0.5),
        quat_xyzw=(half_sqrt, 0.0, 0.0, half_sqrt),
    )

    px, py, pz = geometry_T_part.xyz_m
    qx, qy, qz, qw = parent_frame_T_geometry.quat_xyzw
    tx = 2.0 * (qy * pz - qz * py)
    ty = 2.0 * (qz * px - qx * pz)
    tz = 2.0 * (qx * py - qy * px)
    rotated_part_xyz = (
        px + qw * tx + qy * tz - qz * ty,
        py + qw * ty + qz * tx - qx * tz,
        pz + qw * tz + qx * ty - qy * tx,
    )
    parent_frame_T_part_xyz = tuple(
        origin + offset
        for origin, offset in zip(
            parent_frame_T_geometry.xyz_m,
            rotated_part_xyz,
            strict=True,
        )
    )

    lx, ly, lz, lw = geometry_T_part.quat_xyzw
    parent_frame_T_part_quat = (
        qw * lx + qx * lw + qy * lz - qz * ly,
        qw * ly - qx * lz + qy * lw + qz * lx,
        qw * lz + qx * ly - qy * lx + qz * lw,
        qw * lw - qx * lx - qy * ly - qz * lz,
    )

    assert parent_frame_T_part_xyz == pytest.approx((1.0, 2.25, 3.5))
    assert parent_frame_T_part_quat == pytest.approx((0.5, 0.5, 0.5, 0.5))


def test_resource_lease_protocol_is_live_revocable_and_closeable() -> None:
    class Lease:
        def __init__(self) -> None:
            self._closed = False
            self._revoked = False
            self._descriptor = _resource()
            self._payload = bytes(index % 251 for index in range(self._descriptor.byte_size))

        def _assert_live(self):
            if self._closed or self._revoked:
                raise SceneGeometryError(
                    SceneGeometryErrorCode.RESOURCE_LEASE_REVOKED,
                    "resource lease is no longer live",
                    run_id="run-1",
                    generation=2,
                )

        @property
        def descriptor(self):
            self._assert_live()
            return self._descriptor

        @property
        def closed(self):
            return self._closed

        def read(self, offset=0, length=None):
            self._assert_live()
            start, size = self._descriptor.read_span(offset, length)
            return bytes(self._payload[start : start + size])

        def close(self):
            self._closed = True

    lease = Lease()
    assert isinstance(lease, ResolvedGeometryResource)
    assert lease.descriptor.generation == 2
    assert lease.read(10, 4) == bytes((10, 11, 12, 13))
    assert lease.read(3598) == bytes((3598 % 251, 3599 % 251))
    with pytest.raises(ValueError, match="exceeds byte_size"):
        lease.read(3599, 2)
    with pytest.raises(ValueError, match="exact integer"):
        lease.read(HostileInt(0), 1)
    with pytest.raises(ValueError, match="exact integer"):
        lease.read(True, 1)
    with pytest.raises(ValueError, match="bounded non-negative exact integer"):
        lease.read(0, HostileInt(1))
    assert not hasattr(lease, "open")
    assert not hasattr(lease, "native_handle")
    assert not hasattr(lease, "local_path")
    lease._revoked = True
    with pytest.raises(SceneGeometryError) as captured:
        _ = lease.descriptor
    assert captured.value.code == "RESOURCE_LEASE_REVOKED"
    with pytest.raises(SceneGeometryError) as captured_read:
        lease.read(0, 1)
    assert captured_read.value.code == "RESOURCE_LEASE_REVOKED"
    lease._revoked = False
    lease.close()
    assert lease.closed
    with pytest.raises(SceneGeometryError) as captured_closed:
        lease.read(0, 1)
    assert captured_closed.value.code == "RESOURCE_LEASE_REVOKED"


def test_resource_reads_are_bounded_chunkable_and_never_implicitly_allocate_unbounded_rest() -> None:
    schema = VoxelResourceSchema(
        GeometryDType.UINT8,
        (1, 1, GEOMETRY_RESOURCE_READ_LIMIT_BYTES + 7),
        (0.0, 0.0, 0.0),
        (0.01, 0.01, 0.01),
    )
    descriptor = replace(
        _resource(),
        representation=GeometryRepresentation.VOXEL,
        format=GeometryContentProfile.VOXEL_DENSE_RAW_LE_V1,
        schema=schema,
        byte_size=schema.decoded_byte_size,
    )
    assert descriptor.decoded_byte_size <= GEOMETRY_RESOURCE_DECODED_LIMIT_BYTES
    assert descriptor.read_span() == (0, GEOMETRY_RESOURCE_READ_LIMIT_BYTES)
    assert descriptor.read_span(GEOMETRY_RESOURCE_READ_LIMIT_BYTES) == (
        GEOMETRY_RESOURCE_READ_LIMIT_BYTES,
        7,
    )
    assert descriptor.read_span(descriptor.byte_size) == (descriptor.byte_size, 0)
    with pytest.raises(ValueError, match="bounded non-negative exact integer"):
        descriptor.read_span(0, GEOMETRY_RESOURCE_READ_LIMIT_BYTES + 1)
    with pytest.raises(ValueError, match="within byte_size"):
        descriptor.read_span(descriptor.byte_size + 1, 0)


def test_batch_read_request_and_result_are_small_exact_portable_values() -> None:
    request = GeometryResourceReadRequest("geometry.mesh", offset=7, length=3)
    result = GeometryResourceReadResult(request, b"abc")

    assert GEOMETRY_RESOURCE_BATCH_READ_LIMIT_BYTES == 64 * 1024 * 1024
    assert (result.geometry_id, result.offset, result.data) == ("geometry.mesh", 7, b"abc")
    with pytest.raises(TypeError, match="offset"):
        GeometryResourceReadRequest("geometry.mesh", offset=True)
    with pytest.raises(TypeError, match="length"):
        GeometryResourceReadRequest("geometry.mesh", length=True)
    with pytest.raises(TypeError, match="immutable bytes"):
        GeometryResourceReadResult(request, bytearray(b"abc"))
    with pytest.raises(ValueError, match="differs"):
        GeometryResourceReadResult(request, b"ab")


def test_transform_snapshot_keeps_geometry_and_attachment_revisions_without_mesh_payload() -> None:
    snapshot = _geometry_transform_snapshot(
        run_id="run-1",
        generation=1,
        sim_tick=10,
        sim_time_s=0.2,
        sequence=3,
        captured_monotonic_ns=90,
        world_revision=4,
        geometry_revision=2,
        transform_revision=7,
        attachment_revision=1,
        world_frame_id="frames.map",
        transforms=(GeometryTransform("objects.bowl.collision", _pose("frames.map")),),
        attachments=(_attachment(),),
    )
    assert snapshot.transforms[0].world_pose.frame_id == "frames.map"
    assert snapshot.attachments[0].geometry_ids == ("objects.bowl.collision",)
    forbidden = {"vertices", "indices", "mesh_bytes", "resource", "locator", "native_handle"}
    assert forbidden.isdisjoint(field.name for field in fields(GeometryTransformSnapshot))
    with pytest.raises(ValueError, match="opaque world_frame_id"):
        replace(
            snapshot,
            transforms=(GeometryTransform("objects.bowl.collision", _pose("bowl.base")),),
        )


def test_attachment_constraints_preserve_multi_parent_and_closed_chain_facts() -> None:
    first = _attachment()
    second = replace(
        first,
        attachment_id="attachments.bowl.second",
        parent_entity_id="robots.second",
        parent_frame_id="robots.second.ee",
        parent_T_child=_pose("robots.second.ee"),
        parent_link_id=None,
    )
    snapshot = _geometry_transform_snapshot(
        run_id="run-1",
        generation=1,
        sim_tick=10,
        sim_time_s=0.2,
        sequence=3,
        captured_monotonic_ns=90,
        world_revision=4,
        geometry_revision=2,
        transform_revision=7,
        attachment_revision=2,
        world_frame_id="frames.map",
        transforms=(GeometryTransform("objects.bowl.collision", _pose("frames.map")),),
        attachments=(first, second),
    )
    assert tuple(item.attachment_id for item in snapshot.attachments) == (
        "attachments.bowl",
        "attachments.bowl.second",
    )
    assert all(item.geometry_ids == ("objects.bowl.collision",) for item in snapshot.attachments)

    a_to_b = GeometryAttachmentRecord(
        attachment_id="constraints.a-to-b",
        parent_entity_id="objects.a",
        child_entity_id="objects.b",
        parent_frame_id="objects.a.frame",
        child_frame_id="objects.b.frame",
        parent_T_child=_pose("objects.a.frame"),
        geometry_ids=("objects.b.collision",),
    )
    b_to_a = GeometryAttachmentRecord(
        attachment_id="constraints.b-to-a",
        parent_entity_id="objects.b",
        child_entity_id="objects.a",
        parent_frame_id="objects.b.frame",
        child_frame_id="objects.a.frame",
        parent_T_child=_pose("objects.b.frame"),
        geometry_ids=("objects.a.collision",),
    )
    closed_chain = replace(
        snapshot,
        transforms=(
            GeometryTransform("objects.a.collision", _pose("frames.map")),
            GeometryTransform("objects.b.collision", _pose("frames.map")),
        ),
        attachments=(a_to_b, b_to_a),
    )
    assert tuple(item.attachment_id for item in closed_chain.attachments) == (
        "constraints.a-to-b",
        "constraints.b-to-a",
    )


def test_attachment_self_frame_requires_canonical_identity_and_geometry_closure() -> None:
    with pytest.raises(ValueError, match=r"self-frame transform.*identity"):
        GeometryAttachmentRecord(
            attachment_id="attachments.self-frame",
            parent_entity_id="robots.droid",
            child_entity_id="objects.bowl",
            parent_frame_id="shared.frame",
            child_frame_id="shared.frame",
            parent_T_child=_pose("shared.frame", (0.01, 0.0, 0.0)),
            geometry_ids=("objects.bowl.collision",),
        )
    identity = GeometryAttachmentRecord(
        attachment_id="attachments.self-frame",
        parent_entity_id="robots.droid",
        child_entity_id="objects.bowl",
        parent_frame_id="shared.frame",
        child_frame_id="shared.frame",
        parent_T_child=_pose("shared.frame"),
        geometry_ids=("objects.bowl.collision",),
    )
    with pytest.raises(ValueError, match="transform/catalog closure"):
        _geometry_transform_snapshot(
            run_id="run-1",
            generation=1,
            sim_tick=10,
            sim_time_s=0.2,
            sequence=3,
            captured_monotonic_ns=90,
            world_revision=4,
            geometry_revision=2,
            transform_revision=7,
            attachment_revision=2,
            world_frame_id="frames.map",
            transforms=(),
            attachments=(identity,),
        )


def test_projection_validator_closes_scene_frame_geometry_and_attachment_owners() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    validate_geometry_projection(scene, state, frames, catalog, snapshot)

    with pytest.raises(ValueError, match="entity owner"):
        validate_geometry_projection(
            scene,
            state,
            frames,
            replace(
                catalog,
                entries=(replace(catalog.entries[0], entity_id="robots.droid"),),
            ),
            snapshot,
        )
    with pytest.raises(ValueError, match="unique catalogued world frame"):
        validate_geometry_projection(
            scene,
            state,
            frames,
            catalog,
            replace(
                snapshot,
                world_frame_id="frames.odom",
                transforms=(
                    GeometryTransform(
                        "objects.bowl.collision",
                        _pose("frames.odom"),
                    ),
                ),
            ),
        )


def test_projection_rejects_entity_frame_ids_missing_from_frame_catalog() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    bowl = replace(scene.entities[0], frame_ids=("bowl.base", "bowl.extra"))
    with pytest.raises(ValueError, match="exactly close its FrameCatalog ownership"):
        bad_scene = replace(scene, entities=(bowl, scene.entities[1]))
        validate_geometry_projection(bad_scene, state, frames, catalog, snapshot)


def test_projection_rejects_frame_catalog_nodes_absent_from_entity_frame_ids() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    extra = FrameDescriptor(
        frame_id="bowl.extra",
        kind=FrameKind.REFERENCE,
        parent_frame_id="bowl.base",
        owner_entity_id="objects.bowl",
        name="extra",
    )
    bad_frames = replace(frames, frames=tuple(sorted((*frames.frames, extra), key=lambda item: item.frame_id)))
    with pytest.raises(ValueError, match="declaring scene entity"):
        validate_geometry_projection(scene, state, bad_frames, catalog, snapshot)


def test_projection_rejects_a_link_without_its_exact_primary_physical_frame() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    wrong_frames = replace(
        frames,
        frames=tuple(
            replace(frame, kind=FrameKind.EE, name="not-a-link") if frame.frame_id == "droid.gripper_center" else frame
            for frame in frames.frames
        ),
    )
    with pytest.raises(ValueError, match="physical link frames must exactly close"):
        validate_geometry_projection(scene, state, wrong_frames, catalog, snapshot)


def test_projection_rejects_a_non_root_link_edge_without_one_physical_joint() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    robot = replace(
        scene.entities[1],
        link_ids=("robots.droid.finger", "robots.droid.gripper"),
        frame_ids=("droid.base", "droid.finger", "droid.gripper_center"),
    )
    finger_link = LinkDescriptor(
        link_id="robots.droid.finger",
        entity_id="robots.droid",
        authored_name="finger",
        frame_id="droid.finger",
        parent_link_id="robots.droid.gripper",
    )
    bad_scene = replace(
        scene,
        entities=(scene.entities[0], robot),
        links=(finger_link, scene.links[0]),
    )
    finger_frame = FrameDescriptor(
        frame_id="droid.finger",
        kind=FrameKind.LINK,
        parent_frame_id="droid.gripper_center",
        owner_entity_id="robots.droid",
        owner_link_id="robots.droid.finger",
    )
    bad_frames = replace(
        frames,
        frames=tuple(sorted((*frames.frames, finger_frame), key=lambda item: item.frame_id)),
    )
    finger_state = LinkState("robots.droid.finger", _pose("frames.map"), _twist())
    bad_state = replace(
        state,
        link_states=tuple(sorted((*state.link_states, finger_state), key=lambda item: item.link_id)),
    )
    with pytest.raises(ValueError, match="exactly one matching physical joint"):
        validate_geometry_projection(bad_scene, bad_state, bad_frames, catalog, snapshot)


def test_projection_accepts_exact_dedicated_joint_frame_topology() -> None:
    projection = _articulated_projection()
    scene, state, frames, catalog, snapshot = projection
    validate_geometry_projection(
        *projection,
        frame_transforms=_committed_frame_transforms(state, frames),
    )
    bad_frames = replace(
        frames,
        frames=tuple(
            replace(frame, parent_frame_id="droid.base") if frame.frame_id == "droid.finger_joint" else frame
            for frame in frames.frames
        ),
    )
    with pytest.raises(ValueError, match="joint frame must be parented by the parent link frame"):
        validate_geometry_projection(scene, state, bad_frames, catalog, snapshot)


def test_projection_rejects_dedicated_joint_frame_owned_by_parent_link() -> None:
    scene, state, frames, catalog, snapshot = _articulated_projection()
    wrong_owner_frames = replace(
        frames,
        frames=tuple(
            replace(frame, owner_link_id="robots.droid.gripper") if frame.frame_id == "droid.finger_joint" else frame
            for frame in frames.frames
        ),
    )

    with pytest.raises(ValueError, match="joint frame must be owned by its child link"):
        validate_geometry_projection(scene, state, wrong_owner_frames, catalog, snapshot)


def test_projection_closes_real_se3_geometry_and_attachment_transforms() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    root_pose = Pose(
        "frames.map",
        (1.0, 2.0, 3.0),
        (0.0, 0.0, math.sqrt(0.5), math.sqrt(0.5)),
    )
    local_pose = Pose(
        "bowl.base",
        (0.25, 0.0, 0.0),
        (math.sqrt(0.5), 0.0, 0.0, math.sqrt(0.5)),
    )
    expected_geometry_pose = Pose(
        "frames.map",
        (1.0, 2.25, 3.0),
        (0.5, 0.5, 0.5, 0.5),
    )
    attachment_pose = Pose(
        "droid.gripper_center",
        root_pose.xyz_m,
        root_pose.quat_xyzw,
    )
    coherent_state = replace(
        state,
        entity_states=(
            replace(state.entity_states[0], pose=root_pose),
            state.entity_states[1],
        ),
        attachments=(replace(state.attachments[0], parent_T_child=attachment_pose),),
    )
    coherent_catalog = replace(
        catalog,
        entries=(replace(catalog.entries[0], local_pose=local_pose),),
    )
    coherent_snapshot = replace(
        snapshot,
        transforms=(GeometryTransform("objects.bowl.collision", expected_geometry_pose),),
        attachments=(replace(snapshot.attachments[0], parent_T_child=attachment_pose),),
    )
    committed_frames = _committed_frame_transforms(
        coherent_state,
        frames,
        poses={"bowl.base": root_pose},
    )

    validate_geometry_projection(
        scene,
        coherent_state,
        frames,
        coherent_catalog,
        coherent_snapshot,
        frame_transforms=committed_frames,
    )
    validate_geometry_projection(
        scene,
        coherent_state,
        frames,
        coherent_catalog,
        replace(
            coherent_snapshot,
            transforms=(
                GeometryTransform(
                    "objects.bowl.collision",
                    replace(expected_geometry_pose, xyz_m=(1.0000005, 2.25, 3.0)),
                ),
            ),
        ),
        frame_transforms=committed_frames,
    )

    with pytest.raises(ValueError, match=r"geometry world pose.*transform composition"):
        validate_geometry_projection(
            scene,
            coherent_state,
            frames,
            coherent_catalog,
            replace(
                coherent_snapshot,
                transforms=(
                    GeometryTransform(
                        "objects.bowl.collision",
                        replace(expected_geometry_pose, xyz_m=(1.0, 2.250002, 3.0)),
                    ),
                ),
            ),
            frame_transforms=committed_frames,
        )

    wrong_attachment = replace(attachment_pose, xyz_m=(1.0, 2.0, 3.000002))
    with pytest.raises(ValueError, match=r"attachment relative pose.*endpoint transforms"):
        validate_geometry_projection(
            scene,
            replace(
                coherent_state,
                attachments=(replace(coherent_state.attachments[0], parent_T_child=wrong_attachment),),
            ),
            frames,
            coherent_catalog,
            replace(
                coherent_snapshot,
                attachments=(replace(coherent_snapshot.attachments[0], parent_T_child=wrong_attachment),),
            ),
            frame_transforms=committed_frames,
        )


def test_projection_rejects_scene_frame_pose_contradictions_at_one_committed_tick() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    committed_frames = _committed_frame_transforms(state, frames)

    moved_entity = replace(
        state.entity_states[0],
        pose=replace(state.entity_states[0].pose, xyz_m=(0.000002, 0.0, 0.0)),
    )
    with pytest.raises(ValueError, match=r"entity world pose.*root/base frame"):
        validate_geometry_projection(
            scene,
            replace(state, entity_states=(moved_entity, state.entity_states[1])),
            frames,
            catalog,
            snapshot,
            frame_transforms=committed_frames,
        )

    moved_link = replace(
        state.link_states[0],
        pose=replace(state.link_states[0].pose, xyz_m=(0.0, 0.000002, 0.0)),
    )
    with pytest.raises(ValueError, match=r"link world pose.*physical frame"):
        validate_geometry_projection(
            scene,
            replace(state, link_states=(moved_link,)),
            frames,
            catalog,
            snapshot,
            frame_transforms=committed_frames,
        )


def test_projection_requires_complete_same_tick_frame_transform_tuple() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    committed_frames = _committed_frame_transforms(state, frames)

    with pytest.raises(TypeError, match="bounded immutable TransformStamped tuple"):
        validate_geometry_projection(
            scene,
            state,
            frames,
            catalog,
            snapshot,
            frame_transforms=list(committed_frames),  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match=r"exactly close.*FrameCatalog"):
        validate_geometry_projection(
            scene,
            state,
            frames,
            catalog,
            snapshot,
            frame_transforms=committed_frames[:-1],
        )
    non_world_frame = replace(
        committed_frames[0],
        target_frame=committed_frames[0].source_frame,
        target_T_source=_pose(committed_frames[0].source_frame),
    )
    with pytest.raises(ValueError, match="world poses in the unique world frame"):
        validate_geometry_projection(
            scene,
            state,
            frames,
            catalog,
            snapshot,
            frame_transforms=(non_world_frame, *committed_frames[1:]),
        )
    with pytest.raises(SceneGeometryError, match="scene tick and frame catalog"):
        validate_geometry_projection(
            scene,
            state,
            frames,
            catalog,
            snapshot,
            frame_transforms=tuple(
                replace(item, sequence=item.sequence + 1) if item.source_frame == "bowl.base" else item
                for item in committed_frames
            ),
        )
    with pytest.raises(SceneGeometryError, match=r"frame and geometry transforms.*revision"):
        validate_geometry_projection(
            scene,
            state,
            frames,
            catalog,
            snapshot,
            frame_transforms=tuple(replace(item, transform_revision=8) for item in committed_frames),
        )


def test_projection_closes_named_attachment_endpoints_from_committed_frame_transforms() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    robot = replace(
        scene.entities[1],
        frame_ids=("droid.base", "droid.gripper_center", "droid.tool"),
    )
    named_scene = replace(scene, entities=(scene.entities[0], robot))
    tool_frame = FrameDescriptor(
        frame_id="droid.tool",
        kind=FrameKind.TOOL,
        parent_frame_id="droid.gripper_center",
        owner_entity_id="robots.droid",
        owner_link_id="robots.droid.gripper",
        name="tcp",
    )
    named_frames = replace(
        frames,
        frames=tuple(sorted((*frames.frames, tool_frame), key=lambda item: item.frame_id)),
    )
    bowl_pose = _pose("frames.map", (0.4, 0.0, 0.0))
    relative_pose = _pose("droid.tool", (0.3, 0.0, 0.0))
    named_state = replace(
        state,
        entity_states=(replace(state.entity_states[0], pose=bowl_pose), state.entity_states[1]),
        attachments=(
            replace(
                state.attachments[0],
                parent_frame_id="droid.tool",
                parent_T_child=relative_pose,
            ),
        ),
    )
    named_snapshot = replace(
        snapshot,
        transforms=(GeometryTransform("objects.bowl.collision", bowl_pose),),
        attachments=(
            replace(
                snapshot.attachments[0],
                parent_frame_id="droid.tool",
                parent_T_child=relative_pose,
            ),
        ),
    )
    committed_frames = _committed_frame_transforms(
        named_state,
        named_frames,
        poses={
            "bowl.base": bowl_pose,
            "droid.tool": _pose("frames.map", (0.1, 0.0, 0.0)),
        },
    )

    validate_geometry_projection(
        named_scene,
        named_state,
        named_frames,
        catalog,
        named_snapshot,
        frame_transforms=committed_frames,
    )
    with pytest.raises(ValueError, match=r"complete committed frame transforms.*joint and named"):
        validate_geometry_projection(named_scene, named_state, named_frames, catalog, named_snapshot)


def test_projection_preserves_numerically_coherent_multi_parent_attachments() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    helper = EntityDescriptor(
        entity_id="robots.helper",
        authored_name="Helper",
        kind="robot",
        enabled=True,
        component_identity="robot://helper",
        component_version="1.0.0",
        frame_ids=("helper.base",),
    )
    helper_frame = FrameDescriptor(
        frame_id="helper.base",
        kind=FrameKind.BASE,
        parent_frame_id="frames.map",
        owner_entity_id="robots.helper",
    )
    second_scene_attachment = replace(
        state.attachments[0],
        attachment_id="attachments.bowl.second",
        parent_entity_id="robots.helper",
        parent_frame_id="helper.base",
        parent_link_id=None,
        parent_T_child=_pose("helper.base"),
    )
    second_geometry_attachment = replace(
        snapshot.attachments[0],
        attachment_id="attachments.bowl.second",
        parent_entity_id="robots.helper",
        parent_frame_id="helper.base",
        parent_link_id=None,
        parent_T_child=_pose("helper.base"),
    )
    multi_scene = replace(scene, entities=tuple(sorted((*scene.entities, helper), key=lambda item: item.entity_id)))
    multi_frames = replace(
        frames,
        frames=tuple(sorted((*frames.frames, helper_frame), key=lambda item: item.frame_id)),
    )
    multi_state = replace(
        state,
        entity_states=tuple(
            sorted(
                (*state.entity_states, EntityState("robots.helper", _pose("frames.map"), _twist())),
                key=lambda item: item.entity_id,
            )
        ),
        attachments=tuple(sorted((*state.attachments, second_scene_attachment), key=lambda item: item.attachment_id)),
    )
    multi_snapshot = replace(
        snapshot,
        attachments=tuple(
            sorted((*snapshot.attachments, second_geometry_attachment), key=lambda item: item.attachment_id)
        ),
    )

    validate_geometry_projection(
        multi_scene,
        multi_state,
        multi_frames,
        catalog,
        multi_snapshot,
        frame_transforms=_committed_frame_transforms(multi_state, multi_frames),
    )


def test_projection_accepts_named_frame_with_matching_link_parent_and_owner() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    robot = replace(
        scene.entities[1],
        frame_ids=("droid.base", "droid.gripper_center", "droid.tool"),
    )
    named_scene = replace(scene, entities=(scene.entities[0], robot))
    tool = FrameDescriptor(
        frame_id="droid.tool",
        kind=FrameKind.TOOL,
        parent_frame_id="droid.gripper_center",
        owner_entity_id="robots.droid",
        owner_link_id="robots.droid.gripper",
        name="tcp",
    )
    named_frames = replace(frames, frames=tuple(sorted((*frames.frames, tool), key=lambda item: item.frame_id)))
    validate_geometry_projection(
        named_scene,
        state,
        named_frames,
        catalog,
        snapshot,
        frame_transforms=_committed_frame_transforms(state, named_frames),
    )


def test_projection_accepts_world_and_entity_owned_physical_reference_frames() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    bowl = replace(scene.entities[0], frame_ids=("bowl.base", "bowl.inspection"))
    reference_scene = replace(scene, entities=(bowl, scene.entities[1]))
    world_reference = FrameDescriptor(
        frame_id="frames.calibration",
        kind=FrameKind.REFERENCE,
        parent_frame_id="frames.map",
        name="calibration-origin",
    )
    entity_reference = FrameDescriptor(
        frame_id="bowl.inspection",
        kind=FrameKind.REFERENCE,
        parent_frame_id="bowl.base",
        owner_entity_id="objects.bowl",
        name="inspection-origin",
    )
    reference_frames = replace(
        frames,
        frames=tuple(sorted((*frames.frames, world_reference, entity_reference), key=lambda item: item.frame_id)),
    )
    validate_geometry_projection(
        reference_scene,
        state,
        reference_frames,
        catalog,
        snapshot,
        frame_transforms=_committed_frame_transforms(state, reference_frames),
    )

    wrong_parent = replace(entity_reference, parent_frame_id="droid.base")
    wrong_frames = replace(
        reference_frames,
        frames=tuple(
            wrong_parent if frame.frame_id == wrong_parent.frame_id else frame for frame in reference_frames.frames
        ),
    )
    with pytest.raises(ValueError, match="parent must belong to the same scene entity"):
        validate_geometry_projection(
            reference_scene,
            state,
            wrong_frames,
            catalog,
            snapshot,
            frame_transforms=_committed_frame_transforms(state, wrong_frames),
        )


def test_projection_rejects_named_frame_parent_that_changes_declared_link_owner() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    robot = replace(
        scene.entities[1],
        frame_ids=("droid.base", "droid.gripper_center", "droid.tool"),
    )
    bad_scene = replace(scene, entities=(scene.entities[0], robot))
    tool = FrameDescriptor(
        frame_id="droid.tool",
        kind=FrameKind.TOOL,
        parent_frame_id="droid.base",
        owner_entity_id="robots.droid",
        owner_link_id="robots.droid.gripper",
        name="tcp",
    )
    bad_frames = replace(frames, frames=tuple(sorted((*frames.frames, tool), key=lambda item: item.frame_id)))
    with pytest.raises(ValueError, match=r"parent must preserve.*link ownership"):
        validate_geometry_projection(bad_scene, state, bad_frames, catalog, snapshot)


def test_projection_rejects_entity_or_link_state_frames_outside_frame_catalog() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    bowl_state = replace(
        state.entity_states[0],
        pose=_pose("frames.missing"),
        twist=_twist("frames.missing"),
    )
    bad_state = replace(state, entity_states=(bowl_state, state.entity_states[1]))
    with pytest.raises(ValueError, match="pose and twist frame references must close"):
        validate_geometry_projection(scene, bad_state, frames, catalog, snapshot)
    gripper_state = replace(
        state.link_states[0],
        pose=_pose("frames.missing"),
        twist=_twist("frames.missing"),
    )
    bad_link_state = replace(state, link_states=(gripper_state,))
    with pytest.raises(ValueError, match="pose and twist frame references must close"):
        validate_geometry_projection(scene, bad_link_state, frames, catalog, snapshot)
    local_link_state = replace(
        state.link_states[0],
        pose=_pose("droid.base"),
        twist=_twist("droid.base"),
    )
    with pytest.raises(ValueError, match="world pose and twist must use the unique world frame"):
        validate_geometry_projection(scene, replace(state, link_states=(local_link_state,)), frames, catalog, snapshot)


def test_projection_rejects_link_declared_geometry_with_root_owned_catalog_entry() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    geometry_id = "robots.droid.gripper.collision"
    bowl = replace(scene.entities[0], geometry_ids=())
    robot = replace(scene.entities[1], geometry_ids=(geometry_id,))
    link = replace(scene.links[0], geometry_ids=(geometry_id,))
    bad_scene = replace(scene, entities=(bowl, robot), links=(link,))
    bad_state = replace(state, attachments=())
    root_owned = replace(
        catalog.entries[0],
        geometry_id=geometry_id,
        entity_id="robots.droid",
        link_id=None,
        local_pose=_pose("droid.base"),
    )
    bad_catalog = replace(catalog, entries=(root_owned,))
    bad_snapshot = replace(
        snapshot,
        transforms=(GeometryTransform(geometry_id, _pose("frames.map")),),
        attachments=(),
    )
    with pytest.raises(ValueError, match="link ownership must exactly match"):
        validate_geometry_projection(bad_scene, bad_state, frames, bad_catalog, bad_snapshot)


def test_projection_rejects_attachment_endpoint_frame_owned_by_another_entity() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    bad_scene_attachment = replace(
        state.attachments[0],
        parent_frame_id="bowl.base",
        parent_T_child=_pose("bowl.base"),
    )
    bad_geometry_attachment = replace(
        snapshot.attachments[0],
        parent_frame_id="bowl.base",
        parent_T_child=_pose("bowl.base"),
    )
    bad_state = replace(state, attachments=(bad_scene_attachment,))
    bad_snapshot = replace(snapshot, attachments=(bad_geometry_attachment,))
    with pytest.raises(ValueError, match="frame references must close against their entity owners"):
        validate_geometry_projection(scene, bad_state, frames, catalog, bad_snapshot)


def test_simulator_effective_state_must_use_unique_world_frame() -> None:
    scene, state, frames, catalog, snapshot = _scoped_projection()
    system_frame_id = "environment.simulator_effective"
    system_geometry_id = "environment.simulator_effective.ground"
    system = EntityDescriptor(
        entity_id=SIMULATOR_EFFECTIVE_ENTITY_ID,
        authored_name="Simulator effective environment",
        kind=SIMULATOR_EFFECTIVE_ENTITY_KIND,
        enabled=True,
        component_identity=SIMULATOR_EFFECTIVE_COMPONENT_IDENTITY,
        component_version=SIMULATOR_EFFECTIVE_COMPONENT_VERSION,
        frame_ids=(system_frame_id,),
        geometry_ids=(system_geometry_id,),
    )
    system_frame = FrameDescriptor(
        frame_id=system_frame_id,
        kind=FrameKind.BASE,
        parent_frame_id="frames.map",
        owner_entity_id=SIMULATOR_EFFECTIVE_ENTITY_ID,
    )
    system_geometry = GeometryCatalogEntry(
        geometry_id=system_geometry_id,
        entity_id=SIMULATOR_EFFECTIVE_ENTITY_ID,
        link_id=None,
        purpose=GeometryPurpose.COLLISION,
        representation=GeometryRepresentation.HALFSPACE,
        local_pose=_pose(system_frame_id),
        scale_xyz=(1.0, 1.0, 1.0),
        motion_class=GeometryMotionClass.STATIC,
        collision_filter=_filter(),
        provenance_sha256="a" * 64,
        inline=InlineHalfspace(),
    )
    good_scene = replace(scene, entities=(system, *scene.entities))
    good_frames = replace(
        frames,
        frames=tuple(sorted((*frames.frames, system_frame), key=lambda item: item.frame_id)),
    )
    system_state = EntityState(SIMULATOR_EFFECTIVE_ENTITY_ID, _pose("frames.map"), _twist())
    good_state = replace(state, entity_states=(system_state, *state.entity_states))
    good_catalog = replace(
        catalog,
        entries=tuple(sorted((system_geometry, *catalog.entries), key=lambda item: item.geometry_id)),
    )
    system_transform = GeometryTransform(system_geometry_id, _pose("frames.map"))
    good_snapshot = replace(
        snapshot,
        transforms=tuple(sorted((system_transform, *snapshot.transforms), key=lambda item: item.geometry_id)),
    )
    validate_geometry_projection(good_scene, good_state, good_frames, good_catalog, good_snapshot)

    wrong_system_state = replace(
        system_state,
        pose=_pose("bowl.base"),
        twist=_twist("bowl.base"),
    )
    bad_state = replace(good_state, entity_states=(wrong_system_state, *state.entity_states))
    with pytest.raises(ValueError, match="pose and twist must use the unique world frame"):
        validate_geometry_projection(good_scene, bad_state, good_frames, good_catalog, good_snapshot)


def test_structural_delta_requires_matching_geometry_and_attachment_revision_advances() -> None:
    delta = _delta(
        GeometryDeltaKind.STRUCTURAL,
        geometry_revision=3,
        attachment_revision=2,
        upserted_entries=(_triangle_bowl(),),
        attachments=(_attachment(),),
    )
    assert delta.world_revision == 5
    assert delta.geometry_revision == 3
    assert delta.attachment_revision == 2
    with pytest.raises(ValueError, match="geometry_revision advance must agree"):
        replace(delta, geometry_revision=2)
    with pytest.raises(ValueError, match="cannot upsert and remove"):
        replace(delta, removed_geometry_ids=("objects.bowl.collision",))
    with pytest.raises(ValueError, match="cannot change transform_revision"):
        replace(delta, transform_revision=9)


def test_structural_delta_rejects_same_delta_dangling_and_prior_attachment_dangling() -> None:
    with pytest.raises(ValueError, match="attachment cannot reference removed geometry"):
        _delta(
            GeometryDeltaKind.STRUCTURAL,
            geometry_revision=3,
            attachment_revision=2,
            removed_geometry_ids=("objects.bowl.collision",),
            attachments=(_attachment(),),
        )

    removal = _delta(
        GeometryDeltaKind.STRUCTURAL,
        geometry_revision=3,
        removed_geometry_ids=("objects.bowl.collision",),
    )
    with pytest.raises(ValueError, match="closure"):
        validate_geometry_delta_against(
            _geometry_catalog(generation=1),
            (_attachment(),),
            removal,
        )

    closed_removal = replace(
        removal,
        attachment_revision=2,
        removed_attachment_ids=("attachments.bowl",),
    )
    resulting_entries, resulting_attachments = validate_geometry_delta_against(
        _geometry_catalog(generation=1),
        (_attachment(),),
        closed_removal,
    )
    assert resulting_entries == ()
    assert resulting_attachments == ()


def test_transform_delta_is_exclusive_and_advances_only_transform_and_world_revisions() -> None:
    delta = _delta(
        GeometryDeltaKind.TRANSFORM,
        transform_revision=9,
        transforms=(GeometryTransform("objects.bowl.collision", _pose("frames.map")),),
    )
    assert delta.kind is GeometryDeltaKind.TRANSFORM
    with pytest.raises(ValueError, match="only transforms"):
        replace(delta, upserted_entries=(_triangle_bowl(),), geometry_revision=3)
    with pytest.raises(ValueError, match="advance transform_revision"):
        replace(delta, transform_revision=8)
    with pytest.raises(ValueError, match="cannot change geometry_revision"):
        replace(delta, geometry_revision=3)


def test_resync_delta_is_terminal_supports_reset_generation_and_carries_no_partial_payload() -> None:
    reset = _delta(
        GeometryDeltaKind.RESYNC,
        generation=2,
        previous_world_revision=0,
        world_revision=1,
        previous_geometry_revision=1,
        geometry_revision=1,
        previous_transform_revision=0,
        transform_revision=1,
        previous_attachment_revision=0,
        attachment_revision=1,
        resync_required=True,
    )
    assert reset.generation == 2
    assert reset.resync_required
    assert replace(reset, base_sequence=reset.sequence).base_sequence == reset.sequence
    assert replace(reset, base_sequence=reset.sequence + 7).base_sequence > reset.sequence
    non_resync = _delta(
        GeometryDeltaKind.TRANSFORM,
        transform_revision=9,
        transforms=(GeometryTransform("objects.bowl.collision", _pose("frames.map")),),
    )
    with pytest.raises(ValueError, match="advance beyond base_sequence"):
        replace(non_resync, base_sequence=non_resync.sequence)
    with pytest.raises(ValueError, match="no partial payload"):
        replace(reset, transforms=(GeometryTransform("objects.bowl.collision", _pose("frames.map")),))
    with pytest.raises(ValueError, match="only a resync"):
        replace(
            reset,
            kind=GeometryDeltaKind.TRANSFORM,
            previous_catalog_content_sha256="e" * 64,
            catalog_content_sha256="e" * 64,
        )
    with pytest.raises(ValueError, match="must not move backwards"):
        replace(reset, previous_geometry_revision=2)


def test_portable_scalar_subclasses_are_rejected_or_canonicalized_to_closed_enums() -> None:
    with pytest.raises(TypeError, match="exact integer"):
        replace(_resource(), generation=HostileInt(2))
    with pytest.raises(TypeError, match="finite number"):
        InlineBox(size_xyz_m=(HostileFloat(0.1), 0.2, 0.3))
    detached = replace(_triangle_bowl(), geometry_id=HostileStr("objects.bowl.hostile"))
    assert type(detached.geometry_id) is str
    assert not hasattr(detached.geometry_id, "native_handle")
    query = GeometryQuery(representations=(HostileStr("triangle_mesh"),))
    assert query.representations == (GeometryRepresentation.TRIANGLE_MESH,)
    assert type(query.representations[0]) is GeometryRepresentation
    with pytest.raises(ValueError, match="right-handed"):
        replace(
            _resource(),
            axis_convention=GeometryAxisConvention(
                SignedGeometryAxis.POSITIVE_Z,
                SignedGeometryAxis.POSITIVE_X,
                handedness=HostileStr("right_handed"),
            ),
        )
    with pytest.raises(ValueError, match="SI metres"):
        replace(_resource(), units=HostileStr("m"))


def test_all_public_enum_paths_detach_hostile_string_subclasses_before_conversion() -> None:
    mesh = MeshResourceSchema(
        HostileEnumStr("float32"),
        (1, 3),
        HostileEnumStr("uint32"),
        (1, 3),
    )
    assert type(mesh.vertex_dtype) is GeometryDType
    assert type(mesh.index_dtype) is GeometryDType

    axes = GeometryAxisConvention(
        HostileEnumStr("+z"),
        HostileEnumStr("+x"),
    )
    assert type(axes.up_axis) is SignedGeometryAxis
    assert type(axes.forward_axis) is SignedGeometryAxis

    sdf = SdfResourceSchema(
        HostileEnumStr("float32"),
        (1, 1, 1),
        (0.0, 0.0, 0.0),
        (1.0, 1.0, 1.0),
        HostileEnumStr("negative_inside"),
    )
    voxel = VoxelResourceSchema(
        HostileEnumStr("uint8"),
        (1, 1, 1),
        (0.0, 0.0, 0.0),
        (1.0, 1.0, 1.0),
        HostileEnumStr("zero_free_nonzero_occupied"),
    )
    assert type(sdf.sign_convention) is GeometrySdfSignConvention
    assert type(voxel.value_semantics) is GeometryVoxelValueSemantics

    capsule = InlineCapsule(
        0.1,
        0.2,
        HostileEnumStr("z"),
        HostileEnumStr("capsule"),
    )
    cylinder = InlineCylinder(
        0.1,
        0.2,
        HostileEnumStr("z"),
        HostileEnumStr("cylinder"),
    )
    box = InlineBox((0.1, 0.2, 0.3), HostileEnumStr("box"))
    sphere = InlineSphere(0.1, HostileEnumStr("sphere"))
    compound = replace(
        _compound_bowl().inline,
        representation=HostileEnumStr("compound"),
    )
    assert type(capsule.axis) is GeometryAxis
    assert type(capsule.representation) is GeometryRepresentation
    assert type(cylinder.axis) is GeometryAxis
    assert type(cylinder.representation) is GeometryRepresentation
    assert type(box.representation) is GeometryRepresentation
    assert type(sphere.representation) is GeometryRepresentation
    assert type(compound.representation) is GeometryRepresentation

    entry = replace(
        _triangle_bowl(),
        purpose=HostileEnumStr("collision"),
        representation=HostileEnumStr("triangle_mesh"),
        motion_class=HostileEnumStr("dynamic"),
        content_profile=HostileEnumStr("fastsim.mesh.raw-le/1"),
    )
    assert type(entry.purpose) is GeometryPurpose
    assert type(entry.representation) is GeometryRepresentation
    assert type(entry.motion_class) is GeometryMotionClass
    assert type(entry.content_profile) is GeometryContentProfile

    query = GeometryQuery(
        motion_classes=(HostileEnumStr("dynamic"),),
        purposes=(HostileEnumStr("collision"),),
        representations=(HostileEnumStr("triangle_mesh"),),
    )
    assert type(query.motion_classes[0]) is GeometryMotionClass
    assert type(query.purposes[0]) is GeometryPurpose
    assert type(query.representations[0]) is GeometryRepresentation

    capabilities = GeometryCapabilities(
        representations=(HostileEnumStr("triangle_mesh"),),
        storage_kinds=(HostileEnumStr("mmap"),),
        content_profiles=(HostileEnumStr("fastsim.mesh.raw-le/1"),),
        max_catalog_entries=1,
        max_subscription_capacity=1,
        max_resource_bytes=1,
        max_decoded_resource_bytes=1,
        supports_structural_deltas=True,
        supports_transform_deltas=True,
    )
    assert type(capabilities.representations[0]) is GeometryRepresentation
    assert type(capabilities.storage_kinds[0]) is GeometryStorageKind
    assert type(capabilities.content_profiles[0]) is GeometryContentProfile
    assert capabilities.supports(HostileEnumStr("triangle_mesh"))
    assert capabilities.supports_content(
        HostileEnumStr("triangle_mesh"),
        HostileEnumStr("fastsim.mesh.raw-le/1"),
    )

    locator = ScopedResourceLocator(HostileEnumStr("fastsim-mmap"), "locator-hostile")
    descriptor = replace(
        _resource(),
        representation=HostileEnumStr("triangle_mesh"),
        storage_kind=HostileEnumStr("mmap"),
        locator=locator,
        format=HostileEnumStr("fastsim.mesh.raw-le/1"),
    )
    assert type(locator.scheme) is GeometryLocatorScheme
    assert type(descriptor.representation) is GeometryRepresentation
    assert type(descriptor.storage_kind) is GeometryStorageKind
    assert type(descriptor.format) is GeometryContentProfile

    delta = replace(
        _delta(
            GeometryDeltaKind.TRANSFORM,
            transform_revision=9,
            transforms=(GeometryTransform("objects.bowl.collision", _pose("frames.map")),),
        ),
        kind=HostileEnumStr("transform"),
    )
    error = SceneGeometryError(HostileEnumStr("SERVICE_REVOKED"), "revoked")
    assert type(delta.kind) is GeometryDeltaKind
    assert type(error.code) is str
    assert not hasattr(error.code, "native_handle")


@pytest.mark.parametrize(
    "factory",
    (
        lambda: MeshResourceSchema(HostileEnumStr("invalid"), (1, 3), GeometryDType.UINT32, (1, 3)),
        lambda: GeometryAxisConvention(HostileEnumStr("invalid"), SignedGeometryAxis.POSITIVE_X),
        lambda: SdfResourceSchema(
            GeometryDType.FLOAT32,
            (1, 1, 1),
            (0.0, 0.0, 0.0),
            (1.0, 1.0, 1.0),
            HostileEnumStr("invalid"),
        ),
        lambda: VoxelResourceSchema(
            GeometryDType.UINT8,
            (1, 1, 1),
            (0.0, 0.0, 0.0),
            (1.0, 1.0, 1.0),
            HostileEnumStr("invalid"),
        ),
        lambda: InlineCapsule(0.1, 0.2, HostileEnumStr("invalid")),
        lambda: replace(_triangle_bowl(), purpose=HostileEnumStr("invalid")),
        lambda: replace(_triangle_bowl(), representation=HostileEnumStr("invalid")),
        lambda: replace(_triangle_bowl(), motion_class=HostileEnumStr("invalid")),
        lambda: replace(_triangle_bowl(), content_profile=HostileEnumStr("invalid")),
        lambda: GeometryQuery(representations=(HostileEnumStr("invalid"),)),
        lambda: replace(_geometry_capabilities(), representations=(HostileEnumStr("invalid"),)),
        lambda: replace(_geometry_capabilities(), storage_kinds=(HostileEnumStr("invalid"),)),
        lambda: replace(_geometry_capabilities(), content_profiles=(HostileEnumStr("invalid"),)),
        lambda: ScopedResourceLocator(HostileEnumStr("invalid"), "locator-hostile"),
        lambda: replace(_resource(), representation=HostileEnumStr("invalid")),
        lambda: replace(_resource(), storage_kind=HostileEnumStr("invalid")),
        lambda: replace(_resource(), format=HostileEnumStr("invalid")),
        lambda: replace(
            _delta(
                GeometryDeltaKind.TRANSFORM,
                transform_revision=9,
                transforms=(GeometryTransform("objects.bowl.collision", _pose("frames.map")),),
            ),
            kind=HostileEnumStr("invalid"),
        ),
        lambda: SceneGeometryError(HostileEnumStr("INVALID"), "bad code"),
    ),
)
def test_invalid_hostile_enum_inputs_are_sanitized_without_exception_graphs(factory) -> None:
    with pytest.raises((TypeError, ValueError)) as captured:
        factory()
    assert "secret native" not in str(captured.value)
    assert captured.value.__cause__ is None
    assert captured.value.__context__ is None


def _assert_hostile_class_is_safely_rejected(factory) -> None:
    hostile = HostileClassSpoof()
    with pytest.raises((TypeError, ValueError)) as captured:
        factory(hostile)
    error = captured.value
    assert "secret caller" not in str(error)
    assert error.__cause__ is None
    assert error.__context__ is None
    assert all(type(item) is str for item in error.args)
    assert vars(error) == {}


@pytest.mark.parametrize(
    "factory",
    (
        lambda value: MeshResourceSchema(value, (1, 3), GeometryDType.UINT32, (1, 3)),
        lambda value: GeometryAxisConvention(value, SignedGeometryAxis.POSITIVE_X),
        lambda value: InlineCapsule(0.1, 0.2, value),
        lambda value: replace(_triangle_bowl(), purpose=value),
        lambda value: GeometryQuery(representations=(value,)),
        lambda value: replace(_geometry_capabilities(), storage_kinds=(value,)),
        lambda value: ScopedResourceLocator(value, "locator-hostile"),
        lambda value: replace(_resource(), representation=value),
        lambda value: replace(_resource(), format=value),
        lambda value: replace(
            _delta(
                GeometryDeltaKind.TRANSFORM,
                transform_revision=9,
                transforms=(GeometryTransform("objects.bowl.collision", _pose("frames.map")),),
            ),
            kind=value,
        ),
        lambda value: SceneGeometryError(value, "bad code"),
    ),
)
def test_spoofed_class_objects_are_sanitized_at_every_enum_boundary(factory) -> None:
    _assert_hostile_class_is_safely_rejected(factory)


def test_capability_enum_preflight_never_consults_a_spoofed_class_attribute() -> None:
    capabilities = _geometry_capabilities()
    assert not capabilities.supports(HostileClassSpoof())
    assert not capabilities.supports_content(
        HostileClassSpoof(),
        GeometryContentProfile.MESH_RAW_LE_V1,
    )
    assert not capabilities.supports_content(
        GeometryRepresentation.TRIANGLE_MESH,
        HostileClassSpoof(),
    )


@pytest.mark.parametrize(
    "factory",
    (
        lambda value: replace(_triangle_bowl(), geometry_id=value),
        lambda value: replace(_geometry_catalog(), run_id=value),
        lambda value: replace(_geometry_catalog(), plan_digest=value),
        lambda value: ScopedResourceLocator(GeometryLocatorScheme.MMAP, value),
        lambda value: replace(_resource(), lease_token=value),
        lambda value: replace(_resource(), sha256=value),
        lambda value: replace(_attachment(), attachment_id=value),
        lambda value: GeometryTransform(value, _pose("frames.map")),
    ),
)
def test_public_identifiers_reject_spoofed_class_objects_without_native_graphs(factory) -> None:
    _assert_hostile_class_is_safely_rejected(factory)


@pytest.mark.parametrize(
    "factory",
    (
        lambda value: InlineCompoundPart(
            "part",
            value,
            (1.0, 1.0, 1.0),
            InlineBox((0.1, 0.1, 0.1)),
        ),
        lambda value: InlineCompoundPart(
            "part",
            _local_pose(),
            (1.0, 1.0, 1.0),
            value,
        ),
        lambda value: replace(_triangle_bowl(), local_pose=value),
        lambda value: replace(_triangle_bowl(), collision_filter=value),
        lambda value: replace(_triangle_bowl(), inline=value),
        lambda value: GeometryQuery(aabb=value),
        lambda value: replace(_resource(), locator=value),
        lambda value: replace(_resource(), axis_convention=value),
        lambda value: replace(_resource(), schema=value),
        lambda value: GeometryTransform("objects.bowl.collision", value),
        lambda value: replace(_attachment(), parent_T_child=value),
        lambda value: _geometry_catalog_snapshot("run-1", "d" * 64, 1, 1, 1, (value,)),
        lambda value: _geometry_transform_snapshot(
            run_id="run-1",
            generation=1,
            sim_tick=1,
            sim_time_s=0.1,
            sequence=1,
            captured_monotonic_ns=1,
            world_revision=1,
            geometry_revision=1,
            transform_revision=1,
            attachment_revision=1,
            world_frame_id="frames.map",
            transforms=(value,),
            attachments=(),
        ),
    ),
)
def test_exact_public_value_type_gates_never_consult_spoofed_class_objects(factory) -> None:
    _assert_hostile_class_is_safely_rejected(factory)


def _assert_forged_success_is_safely_rejected(value, factory) -> None:
    with pytest.raises((TypeError, ValueError)) as captured:
        factory(value)
    error = captured.value
    assert "FORGED" not in str(error)
    assert "credential" not in str(error)
    assert error.__cause__ is None
    assert error.__context__ is None
    assert all(type(item) is str and item is not value for item in error.args)
    assert vars(error) == {}


@pytest.mark.parametrize(
    ("forged_bases", "factory"),
    (
        (
            (bool, int),
            lambda value: replace(
                _geometry_capabilities(),
                supports_structural_deltas=value,
            ),
        ),
        ((str,), lambda value: GeometryQuery(representations=(value,))),
        ((int,), lambda value: replace(_resource(), generation=value)),
        ((float,), lambda value: InlineBox((value, 0.2, 0.3))),
        ((dict,), lambda value: GeometryQuery(entity_ids=value)),
        ((Mapping,), lambda value: GeometryQuery(entity_ids=value)),
        ((list,), lambda value: GeometryQuery(entity_ids=value)),
        ((tuple,), lambda value: GeometryQuery(entity_ids=value)),
    ),
)
def test_forged_success_mro_cannot_enter_any_scalar_or_container_branch(forged_bases, factory) -> None:
    forged = _forged_success_value(*forged_bases)
    forged_type = type(forged)
    dynamic_mro = type.__getattribute__(forged_type, "__mro__")
    assert type(dynamic_mro) is tuple
    assert any(candidate is forged_bases[0] for candidate in dynamic_mro)
    assert not any(candidate is forged_bases[0] for candidate in type.mro(forged_type))
    assert type.__getattribute__(forged_type, "__name__") == "credential=FORGED_NAME_MUST_NOT_ESCAPE"
    _assert_forged_success_is_safely_rejected(forged, factory)


def test_forged_success_string_classification_returns_only_exact_safe_booleans() -> None:
    forged = _forged_success_value(str)
    capabilities = _geometry_capabilities()
    assert capabilities.supports(forged) is False
    assert (
        capabilities.supports_content(
            forged,
            GeometryContentProfile.MESH_RAW_LE_V1,
        )
        is False
    )
    assert (
        capabilities.supports_content(
            GeometryRepresentation.TRIANGLE_MESH,
            forged,
        )
        is False
    )


def test_real_string_subclass_ignores_forged_metaclass_metadata_and_detaches_exactly() -> None:
    valid = ForgedMetadataStr("triangle_mesh")
    dynamic_mro = type.__getattribute__(type(valid), "__mro__")
    assert not any(candidate is str for candidate in dynamic_mro)
    assert any(candidate is str for candidate in type.mro(type(valid)))
    assert type.__getattribute__(type(valid), "__name__") == ("credential=FORGED_STRING_NAME_MUST_NOT_ESCAPE")
    query = GeometryQuery(representations=(valid,))
    assert query.representations == (GeometryRepresentation.TRIANGLE_MESH,)
    assert type(query.representations[0]) is GeometryRepresentation
    assert query.representations[0] is not valid
    assert not hasattr(query.representations[0], "native_handle")
    assert not hasattr(query.representations[0], "mutable")

    error = SceneGeometryError(ForgedMetadataStr("SERVICE_REVOKED"), "revoked")
    assert type(error.code) is str
    assert not hasattr(error.code, "native_handle")
    assert not hasattr(error.code, "mutable")

    with pytest.raises(ValueError) as captured:
        GeometryQuery(representations=(ForgedMetadataStr("invalid"),))
    assert "FORGED" not in str(captured.value)
    assert "credential" not in str(captured.value)
    assert captured.value.__cause__ is None
    assert captured.value.__context__ is None
    assert vars(captured.value) == {}


def test_all_envelope_revision_and_size_integers_are_bounded_to_signed_64_bit() -> None:
    with pytest.raises(TypeError, match="bounded positive"):
        replace(_resource(), generation=2**63)
    with pytest.raises(TypeError, match="bounded positive"):
        replace(
            _geometry_catalog_snapshot("run-1", "d" * 64, 1, 1, 1, (_triangle_bowl(),)),
            world_revision=2**63,
        )
    with pytest.raises(TypeError, match="bounded non-negative"):
        replace(_resource(), byte_size=2**63)
    with pytest.raises(TypeError, match="bounded positive"):
        _delta(
            GeometryDeltaKind.TRANSFORM,
            sequence=2**63,
            transform_revision=9,
            transforms=(GeometryTransform("objects.bowl.collision", _pose("frames.map")),),
        )


def test_typed_errors_are_bounded_portable_and_fail_closed() -> None:
    error = SceneGeometryError(
        SceneGeometryErrorCode.REPRESENTATION_UNAVAILABLE,
        "x" * 4096,
        run_id="run-1",
        generation=1,
    )
    assert error.code == "REPRESENTATION_UNAVAILABLE"
    assert error.service_id == SCENE_GEOMETRY_SERVICE_ID
    assert len(error.message) == 4096
    with pytest.raises((TypeError, ValueError), match="bounded") as over_limit:
        SceneGeometryError(
            SceneGeometryErrorCode.REPRESENTATION_UNAVAILABLE,
            HostileEnumStr("é" * 2049),
        )
    assert over_limit.value.__cause__ is None
    assert over_limit.value.__context__ is None
    detached = SceneGeometryError(
        SceneGeometryErrorCode.REPRESENTATION_UNAVAILABLE,
        HostileEnumStr("bounded"),
    )
    assert type(detached.message) is str
    assert not hasattr(detached.message, "native_handle")
    with pytest.raises(TypeError, match="not part of the @2 contract"):
        SceneGeometryError("FALLBACK_TO_CONVEX", "forbidden")
    with pytest.raises(ValueError, match="without NUL"):
        SceneGeometryError(SceneGeometryErrorCode.GEOMETRY_HASH_MISMATCH, "bad\x00hash")
    with pytest.raises(ValueError, match="valid portable Unicode"):
        SceneGeometryError(SceneGeometryErrorCode.SERVICE_REVOKED, "bad", run_id="run\ud800")
    assert type(SceneGeometryError(SceneGeometryErrorCode.SERVICE_REVOKED, HostileStr("bad")).message) is str


def test_service_and_bounded_async_subscription_protocols_are_runtime_checkable() -> None:
    class Batch:
        descriptors = ()
        closed = False

        def read(self, geometry_id, offset=0, length=None):
            del geometry_id, offset, length
            return b""

        def read_many(self, requests, *, max_total_bytes=GEOMETRY_RESOURCE_BATCH_READ_LIMIT_BYTES):
            del requests, max_total_bytes
            return ()

        def close(self):
            self.closed = True

    class Subscription:
        dropped = 0
        closed = False

        async def get_async(self, timeout=None):
            del timeout
            raise TimeoutError

        def close(self):
            self.closed = True

    class LegacyService:
        service_id = SCENE_GEOMETRY_SERVICE_ID
        capabilities = GeometryCapabilities(
            representations=(GeometryRepresentation.TRIANGLE_MESH,),
            storage_kinds=(GeometryStorageKind.MMAP,),
            content_profiles=(GeometryContentProfile.MESH_RAW_LE_V1,),
            max_catalog_entries=1,
            max_subscription_capacity=1,
            max_resource_bytes=1024,
            max_decoded_resource_bytes=1024,
            supports_structural_deltas=True,
            supports_transform_deltas=True,
        )

        def catalog(self, query=None):
            del query

        async def resolve(self, geometry_id, representation=None):
            del geometry_id, representation

        def transforms(self, query=None):
            del query

        def subscribe(self, query=None, capacity=16):
            del query, capacity
            return Subscription()

    class Service(LegacyService):
        async def resolve_many(self, geometry_ids=None):
            del geometry_ids
            return Batch()

    assert isinstance(Subscription(), GeometryDeltaSubscription)
    assert isinstance(Batch(), ResolvedGeometryResourceBatch)
    assert isinstance(LegacyService(), SceneGeometryService)
    assert not isinstance(LegacyService(), SceneGeometryBatchService)
    assert isinstance(Service(), SceneGeometryService)
    assert isinstance(Service(), SceneGeometryBatchService)
