from __future__ import annotations

from dataclasses import FrozenInstanceError, fields, replace

import pytest

from fastsim.api.scene import (
    ANGLE_UNIT,
    COORDINATE_HANDEDNESS,
    LENGTH_UNIT,
    QUATERNION_ORDER,
    SCENE_QUERY_SERVICE_ID,
    SCENE_QUERY_SERVICE_KEY,
    TIME_UNIT,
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
    SceneDelta,
    SceneDeltaKind,
    SceneDeltaSubscription,
    SceneQuery,
    SceneQueryError,
    SceneQueryErrorCode,
    SceneQueryService,
    SceneStateSnapshot,
    Twist,
)


class _HostileUnit(str):
    def __new__(cls, value: str):
        instance = super().__new__(cls, value)
        instance.native_handle = object()
        instance.mutable = []
        return instance

    def __str__(self):
        raise AssertionError("subclass __str__ must not be invoked")


class _UnitEqualityMimic:
    def __init__(self) -> None:
        self.native_handle = object()
        self.mutable: list[object] = []

    def __hash__(self) -> int:
        return hash("rad")

    def __eq__(self, other: object) -> bool:
        return other in {"rad", "rad/s"}


class _HostileEnumText(str):
    def __new__(cls, value: str):
        instance = super().__new__(cls, value)
        instance.native_handle = object()
        return instance

    def __hash__(self):
        raise RuntimeError("TOKEN_SHOULD_NOT_ESCAPE")

    def __eq__(self, other: object):
        raise RuntimeError("TOKEN_SHOULD_NOT_ESCAPE")

    def __str__(self):
        raise RuntimeError("TOKEN_SHOULD_NOT_ESCAPE")

    def __repr__(self):
        return "TOKEN_SHOULD_NOT_ESCAPE"


class _ClassTrapEnumText(_HostileEnumText):
    @property
    def __class__(self):  # type: ignore[override]
        raise RuntimeError("TOKEN_SHOULD_NOT_ESCAPE")


class _ClassTrapUnit(_HostileUnit):
    @property
    def __class__(self):  # type: ignore[override]
        raise RuntimeError("TOKEN_SHOULD_NOT_ESCAPE")


class _HostileTypePretender:
    def __init__(self, *, forged_class: type | None = None) -> None:
        self.class_reads = 0
        self.forged_class = forged_class
        self.native_handle = object()

    @property
    def __class__(self):  # type: ignore[override]
        self.class_reads += 1
        if self.forged_class is not None:
            return self.forged_class
        raise RuntimeError("TOKEN_SHOULD_NOT_ESCAPE")

    def __repr__(self) -> str:
        return "TOKEN_SHOULD_NOT_ESCAPE"


class _ExplodingMroMeta(type):
    @property
    def __mro__(cls):  # type: ignore[override]
        raise RuntimeError("TOKEN_SHOULD_NOT_ESCAPE")


class _MroInspectionTrap(metaclass=_ExplodingMroMeta):
    def __init__(self) -> None:
        self.native_handle = object()

    def __repr__(self) -> str:
        return "TOKEN_SHOULD_NOT_ESCAPE"


class _ForgedMroMeta(type):
    @property
    def __mro__(cls):  # type: ignore[override]
        return (cls, str, object)


class _ForgedMroTrap(metaclass=_ForgedMroMeta):
    def __init__(self) -> None:
        self.native_handle = object()
        self.mutable: list[object] = []

    def __repr__(self) -> str:
        return "TOKEN_SHOULD_NOT_ESCAPE"


def _pose(frame_id: str = "world") -> Pose:
    return Pose(frame_id=frame_id, xyz_m=(0.0, 0.0, 0.0), quat_xyzw=(0.0, 0.0, 0.0, 1.0))


def _twist(frame_id: str = "world") -> Twist:
    return Twist(frame_id=frame_id, linear_m_s=(0.0, 0.0, 0.0), angular_rad_s=(0.0, 0.0, 0.0))


def _scene_catalog_snapshot(*args, **kwargs) -> SceneCatalogSnapshot:
    if args:
        names = (
            "run_id",
            "plan_digest",
            "generation",
            "catalog_revision",
            "entities",
            "links",
            "articulations",
        )
        kwargs = {**dict(zip(names, args, strict=True)), **kwargs}
    kwargs.setdefault("content_sha256", "c" * 64)
    return SceneCatalogSnapshot(**kwargs)


def _scene_state_snapshot(*args, **kwargs) -> SceneStateSnapshot:
    if args:
        names = (
            "run_id",
            "generation",
            "sim_tick",
            "sim_time_s",
            "sequence",
            "captured_monotonic_ns",
            "world_revision",
            "entity_states",
            "link_states",
            "articulation_states",
            "attachments",
        )
        kwargs = {**dict(zip(names, args, strict=True)), **kwargs}
    kwargs.setdefault("catalog_revision", 1)
    kwargs.setdefault("catalog_content_sha256", "c" * 64)
    kwargs.setdefault("attachment_revision", 1)
    return SceneStateSnapshot(**kwargs)


def test_articulation_identity_is_joint_id_not_authored_display_name() -> None:
    joints = tuple(
        JointDescriptor(
            joint_id=f"objects.cabinet.compartment_{index}.hinge",
            authored_name="door hinge",
            parent_link_id="objects.cabinet.body",
            child_link_id=f"objects.cabinet.door_{index}",
            joint_type="revolute",
            axis_frame_id=f"objects.cabinet.door_{index}.hinge_frame",
            axis_xyz=(0.0, 0.0, 1.0),
            position_unit="rad",
            lower=-1.5,
            upper=1.5,
        )
        for index in (1, 2)
    )

    articulation = ArticulationDescriptor("objects.cabinet", joints)

    assert articulation.joint_ids == (
        "objects.cabinet.compartment_1.hinge",
        "objects.cabinet.compartment_2.hinge",
    )
    assert articulation.joint_names == ("door hinge", "door hinge")


def _scene_delta(*args, **kwargs) -> SceneDelta:
    if args:
        names = (
            "run_id",
            "generation",
            "sim_tick",
            "sim_time_s",
            "sequence",
            "captured_monotonic_ns",
            "previous_world_revision",
            "world_revision",
            "kind",
        )
        kwargs = {**dict(zip(names, args, strict=True)), **kwargs}
    kind = kwargs.get("kind")
    try:
        kind_mro = type.mro(type(kind))
        kind_text = str.__str__(kind) if any(base is str for base in kind_mro) else ""
    except Exception:
        kind_text = ""
    sequence = kwargs.get("sequence", 1)
    if type(sequence) is int and sequence == 1:
        sequence = 2
        kwargs["sequence"] = sequence
    kwargs.setdefault("base_sequence", sequence - 1 if type(sequence) is int and sequence > 1 else 1)
    kwargs.setdefault("previous_catalog_revision", 1)
    kwargs.setdefault("catalog_revision", 2 if kind_text == "structural" else 1)
    kwargs.setdefault("previous_attachment_revision", 1)
    kwargs.setdefault("attachment_revision", 2 if kind_text == "attachment" else 1)
    if kind_text == "resync":
        kwargs.setdefault("previous_catalog_content_sha256", None)
        kwargs.setdefault("catalog_content_sha256", None)
    else:
        kwargs.setdefault("previous_catalog_content_sha256", "c" * 64)
        kwargs.setdefault("catalog_content_sha256", "d" * 64 if kind_text == "structural" else "c" * 64)
    return SceneDelta(**kwargs)


def _attachment_state(*args, **kwargs) -> AttachmentState:
    if args:
        names = (
            "attachment_id",
            "parent_entity_id",
            "child_entity_id",
            "parent_frame_id",
            "child_frame_id",
            "parent_T_child",
        )
        kwargs = {**dict(zip(names, args, strict=True)), **kwargs}
    child = kwargs.get("child_entity_id", "objects.child")
    kwargs.setdefault("geometry_ids", (f"{child}.geometry",))
    return AttachmentState(**kwargs)


def _entity() -> EntityDescriptor:
    return EntityDescriptor(
        entity_id="objects.microwave",
        authored_name="microwave",
        kind="articulation",
        enabled=True,
        component_identity="object://fixtures/microwave",
        component_version="1.2.0",
        link_ids=("objects.microwave.body", "objects.microwave.door"),
        frame_ids=("microwave.body", "microwave.door", "microwave.handle"),
        geometry_ids=("microwave.body.collider", "microwave.door.collider"),
        control_resource_groups=("door",),
    )


def _other_entity() -> EntityDescriptor:
    return EntityDescriptor(
        entity_id="objects.other",
        authored_name="other articulation",
        kind="articulation",
        enabled=True,
        component_identity="object://fixtures/other",
        component_version="1.0.0",
        link_ids=("objects.other.body", "objects.other.door"),
        frame_ids=("other.body", "other.door"),
        geometry_ids=("other.body.collider", "other.door.collider"),
        control_resource_groups=("door",),
    )


def _links() -> tuple[LinkDescriptor, ...]:
    return (
        LinkDescriptor(
            link_id="objects.microwave.body",
            entity_id="objects.microwave",
            authored_name="body",
            frame_id="microwave.body",
            geometry_ids=("microwave.body.collider",),
        ),
        LinkDescriptor(
            link_id="objects.microwave.door",
            entity_id="objects.microwave",
            authored_name="door",
            frame_id="microwave.door",
            parent_link_id="objects.microwave.body",
            geometry_ids=("microwave.door.collider",),
        ),
    )


def _articulation() -> ArticulationDescriptor:
    return ArticulationDescriptor(
        entity_id="objects.microwave",
        joints=(
            JointDescriptor(
                joint_id="objects.microwave.door_hinge",
                authored_name="door hinge 门",
                parent_link_id="objects.microwave.body",
                child_link_id="objects.microwave.door",
                joint_type="revolute",
                axis_frame_id="microwave.body",
                axis_xyz=(0.0, 0.0, 1.0),
                position_unit="rad",
                lower=0.0,
                upper=1.6,
                max_velocity=1.0,
                max_effort=30.0,
            ),
        ),
    )


def _other_links() -> tuple[LinkDescriptor, ...]:
    return (
        LinkDescriptor(
            link_id="objects.other.body",
            entity_id="objects.other",
            authored_name="body",
            frame_id="other.body",
            geometry_ids=("other.body.collider",),
        ),
        LinkDescriptor(
            link_id="objects.other.door",
            entity_id="objects.other",
            authored_name="door",
            frame_id="other.door",
            parent_link_id="objects.other.body",
            geometry_ids=("other.door.collider",),
        ),
    )


def _other_articulation(*, joint_id: str = "objects.other.door_hinge") -> ArticulationDescriptor:
    return ArticulationDescriptor(
        entity_id="objects.other",
        joints=(
            JointDescriptor(
                joint_id=joint_id,
                authored_name="门 hinge",
                parent_link_id="objects.other.body",
                child_link_id="objects.other.door",
                joint_type="revolute",
                axis_frame_id="other.body",
                axis_xyz=(0.0, 0.0, 1.0),
                position_unit="rad",
                lower=0.0,
                upper=1.0,
            ),
        ),
    )


def test_service_ids_and_spatial_convention_are_exact() -> None:
    assert SCENE_QUERY_SERVICE_KEY == "scene.query"
    assert SCENE_QUERY_SERVICE_ID == "fastsim.scene.query@3"
    assert (COORDINATE_HANDEDNESS, LENGTH_UNIT, ANGLE_UNIT, TIME_UNIT, QUATERNION_ORDER) == (
        "right_handed",
        "m",
        "rad",
        "s",
        "xyzw",
    )


def test_pose_and_twist_are_frozen_finite_explicit_frame_values() -> None:
    pose = _pose()
    twist = _twist()
    assert pose.xyz_m == (0.0, 0.0, 0.0)
    assert twist.angular_rad_s == (0.0, 0.0, 0.0)
    with pytest.raises(FrozenInstanceError):
        pose.frame_id = "base"  # type: ignore[misc]
    with pytest.raises(TypeError, match="immutable 3-element tuple"):
        replace(pose, xyz_m=[0.0, 0.0, 0.0])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unit quaternion"):
        replace(pose, quat_xyzw=(0.0, 0.0, 0.0, 2.0))
    with pytest.raises(ValueError, match="finite"):
        replace(twist, linear_m_s=(float("nan"), 0.0, 0.0))


def test_pose_canonicalizes_quaternion_sign_norm_and_negative_zero() -> None:
    positive = Pose("world", (-0.0, 0.0, -0.0), (-0.0, 0.0, -0.0, 1.0))
    negative = Pose("world", (0.0, -0.0, 0.0), (0.0, -0.0, 0.0, -1.0))
    near_unit = Pose("world", (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.00001))
    assert positive == negative == near_unit
    assert positive.xyz_m == (0.0, 0.0, 0.0)
    assert positive.quat_xyzw == (0.0, 0.0, 0.0, 1.0)
    half_turn = Pose("world", (0.0, 0.0, 0.0), (-1.0, -0.0, 0.0, 0.0))
    assert half_turn.quat_xyzw == (1.0, 0.0, 0.0, 0.0)
    hemisphere_a = Pose("world", (0.0, 0.0, 0.0), (0.5, 0.5, 0.5, 0.5))
    hemisphere_b = Pose("world", (0.0, 0.0, 0.0), (-0.5, -0.5, -0.5, -0.5))
    assert hemisphere_a == hemisphere_b


def test_articulation_contract_is_generic_and_preserves_physical_joint_order() -> None:
    articulation = _articulation()
    assert articulation.entity_id == "objects.microwave"
    assert articulation.joint_ids == ("objects.microwave.door_hinge",)
    assert articulation.joint_names == ("door hinge 门",)
    assert not any(field.name.startswith("robot") for field in fields(ArticulationDescriptor))
    with pytest.raises(ValueError, match="unit vector"):
        replace(articulation.joints[0], axis_xyz=(0.0, 0.0, 0.0))
    with pytest.raises(ValueError, match="either both"):
        replace(articulation.joints[0], upper=None)


def test_joint_and_state_units_are_exact_canonical_strings_without_native_attributes() -> None:
    joint = replace(_articulation().joints[0], position_unit=_HostileUnit("rad"))
    assert type(joint.position_unit) is str
    assert joint.position_unit == "rad"
    assert not hasattr(joint.position_unit, "native_handle")
    with pytest.raises(TypeError, match="must be a string"):
        replace(joint, position_unit=_UnitEqualityMimic())  # type: ignore[arg-type]

    state = ArticulationState(
        entity_id="objects.microwave",
        joint_ids=("objects.microwave.door_hinge",),
        positions=(0.0,),
        velocities=(0.0,),
        position_units=(_HostileUnit("rad"),),
        velocity_units=(_HostileUnit("rad/s"),),
    )
    assert type(state.position_units[0]) is str
    assert type(state.velocity_units[0]) is str
    assert not hasattr(state.position_units[0], "native_handle")
    assert not hasattr(state.velocity_units[0], "mutable")
    with pytest.raises(TypeError, match="must be a string"):
        replace(state, position_units=(_UnitEqualityMimic(),))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="must be a string"):
        replace(state, velocity_units=(_UnitEqualityMimic(),))  # type: ignore[arg-type]


def test_joint_and_state_units_never_consult_untrusted_instance_class() -> None:
    trapped_unit = _ClassTrapUnit("rad")
    joint = replace(_articulation().joints[0], position_unit=trapped_unit)
    assert type(joint.position_unit) is str
    assert joint.position_unit == "rad"

    trapped_position = _ClassTrapUnit("rad")
    trapped_velocity = _ClassTrapUnit("rad/s")
    state = ArticulationState(
        entity_id="objects.microwave",
        joint_ids=("objects.microwave.door_hinge",),
        positions=(0.0,),
        velocities=(0.0,),
        position_units=(trapped_position,),
        velocity_units=(trapped_velocity,),
    )
    assert type(state.position_units[0]) is str
    assert type(state.velocity_units[0]) is str

    for forged_class in (None, str):
        hostile = _HostileTypePretender(forged_class=forged_class)
        with pytest.raises(TypeError, match="must be a string") as caught:
            replace(joint, position_unit=hostile)  # type: ignore[arg-type]
        assert type(caught.value) is TypeError
        assert "TOKEN_SHOULD_NOT_ESCAPE" not in str(caught.value)
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None
        assert hostile.class_reads == 0


def test_scene_catalog_is_deterministic_path_free_and_referentially_closed() -> None:
    catalog = _scene_catalog_snapshot(
        run_id="run-1",
        plan_digest="a" * 64,
        generation=1,
        catalog_revision=1,
        entities=(_entity(),),
        links=_links(),
        articulations=(_articulation(),),
    )
    assert catalog.entities[0].control_resource_groups == ("door",)
    assert not any(
        name in {"path", "native", "handle", "mesh", "vertices", "indices"}
        for value_type in (EntityDescriptor, LinkDescriptor, ArticulationDescriptor)
        for name in (field.name for field in fields(value_type))
    )
    with pytest.raises(ValueError, match="deterministic identifier order"):
        replace(catalog, links=tuple(reversed(catalog.links)))
    with pytest.raises(ValueError, match="exactly close all entity link declarations"):
        replace(catalog, links=(catalog.links[1],), articulations=())
    with pytest.raises(ValueError, match="not declared"):
        replace(
            catalog,
            links=(replace(catalog.links[0], link_id="objects.microwave.ghost"),),
        )
    with pytest.raises(ValueError, match="parent is not declared"):
        replace(
            catalog,
            links=(catalog.links[0], replace(catalog.links[1], parent_link_id="objects.microwave.ghost")),
        )
    with pytest.raises(ValueError, match="link frame is not declared"):
        replace(
            catalog,
            links=(catalog.links[0], replace(catalog.links[1], frame_id="microwave.ghost")),
        )
    with pytest.raises(ValueError, match="geometry IDs must be declared"):
        replace(
            catalog,
            links=(catalog.links[0], replace(catalog.links[1], geometry_ids=("microwave.ghost.collider",))),
        )
    with pytest.raises(ValueError, match="joint axis frame is not declared"):
        replace(
            catalog,
            articulations=(
                replace(
                    catalog.articulations[0],
                    joints=(replace(catalog.articulations[0].joints[0], axis_frame_id="microwave.ghost"),),
                ),
            ),
        )
    with pytest.raises(ValueError, match="unknown entity"):
        replace(catalog, articulations=(replace(_articulation(), entity_id="objects.unknown"),))


def test_scene_catalog_rejects_dangling_declared_and_articulation_links() -> None:
    entity = _entity()
    links = _links()
    with pytest.raises(ValueError, match="exactly close all entity link declarations"):
        _scene_catalog_snapshot(
            run_id="run-1",
            plan_digest="a" * 64,
            generation=1,
            catalog_revision=1,
            entities=(replace(entity, link_ids=(*entity.link_ids, "objects.microwave.ghost")),),
            links=links,
            articulations=(),
        )
    with pytest.raises(ValueError, match="joint links must close"):
        _scene_catalog_snapshot(
            run_id="run-1",
            plan_digest="a" * 64,
            generation=1,
            catalog_revision=1,
            entities=(entity,),
            links=(links[0],),
            articulations=(_articulation(),),
        )


@pytest.mark.parametrize(
    "identity",
    (
        "file:///home/ubuntu/.ssh/id_rsa",
        "file://home/ubuntu/secret",
        "http://example.com/robot",
        "https://example.com/robot",
        "/home/ubuntu/robot",
        "../robot",
        "robot://../franka",
        "robot://user@example.com/franka",
        "robot://franka?access_token=secret",
        "robot://franka#fragment",
        "robot://franka@7",
    ),
)
def test_entity_component_identity_rejects_non_component_paths_credentials_and_selectors(identity: str) -> None:
    with pytest.raises(ValueError, match="canonical component URI") as caught:
        replace(_entity(), component_identity=identity)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert replace(_entity(), component_identity="inline://fixture").component_identity == "inline://fixture"


@pytest.mark.parametrize(
    ("field_name", "shared_id"),
    (
        ("link_ids", "objects.microwave.body"),
        ("frame_ids", "microwave.body"),
        ("geometry_ids", "microwave.body.collider"),
    ),
)
def test_scene_catalog_rejects_ambiguous_entity_relationship_owners(field_name: str, shared_id: str) -> None:
    other = replace(_other_entity(), **{field_name: (shared_id,)})
    with pytest.raises(ValueError, match="multiple entity owners"):
        _scene_catalog_snapshot(
            run_id="run-1",
            plan_digest="a" * 64,
            generation=1,
            catalog_revision=1,
            entities=(_entity(), other),
            links=_links(),
            articulations=(_articulation(),),
        )


def test_scene_catalog_rejects_link_and_joint_topology_cycles_and_contradictions() -> None:
    entity = _entity()
    links = _links()
    articulation = _articulation()
    cyclic_links = (
        replace(links[0], parent_link_id=links[1].link_id),
        links[1],
    )
    with pytest.raises(ValueError, match="link graph must not contain a parent cycle"):
        _scene_catalog_snapshot(
            run_id="run-1",
            plan_digest="a" * 64,
            generation=1,
            catalog_revision=1,
            entities=(entity,),
            links=cyclic_links,
            articulations=(articulation,),
        )
    with pytest.raises(ValueError, match="joint graph must not contain a parent cycle"):
        ArticulationDescriptor(
            entity_id=entity.entity_id,
            joints=(
                articulation.joints[0],
                JointDescriptor(
                    joint_id="objects.microwave.body_hinge",
                    authored_name="body hinge",
                    parent_link_id="objects.microwave.door",
                    child_link_id="objects.microwave.body",
                    joint_type="revolute",
                    axis_frame_id="microwave.door",
                    axis_xyz=(0.0, 0.0, 1.0),
                    position_unit="rad",
                    lower=-1.0,
                    upper=1.0,
                ),
            ),
        )
    with pytest.raises(ValueError, match="contradicts the child LinkDescriptor parent"):
        _scene_catalog_snapshot(
            run_id="run-1",
            plan_digest="a" * 64,
            generation=1,
            catalog_revision=1,
            entities=(entity,),
            links=(links[0], replace(links[1], parent_link_id=None)),
            articulations=(articulation,),
        )


def test_scene_catalog_rejects_globally_ambiguous_joint_ids() -> None:
    with pytest.raises(ValueError, match="multiple articulation owners"):
        _scene_catalog_snapshot(
            run_id="run-1",
            plan_digest="a" * 64,
            generation=1,
            catalog_revision=1,
            entities=(_entity(), _other_entity()),
            links=(*_links(), *_other_links()),
            articulations=(
                _articulation(),
                _other_articulation(joint_id="objects.microwave.door_hinge"),
            ),
        )


@pytest.mark.parametrize("relationship", ("frame", "geometry"))
def test_scene_catalog_and_delta_reject_multiple_link_owners(relationship: str) -> None:
    links = _links()
    if relationship == "frame":
        conflicting = (links[0], replace(links[1], frame_id=links[0].frame_id))
    else:
        conflicting = (links[0], replace(links[1], geometry_ids=links[0].geometry_ids))
    with pytest.raises(ValueError, match=f"{relationship} ID .* multiple link owners"):
        _scene_catalog_snapshot(
            run_id="run-1",
            plan_digest="a" * 64,
            generation=1,
            catalog_revision=1,
            entities=(_entity(),),
            links=conflicting,
            articulations=(),
        )
    with pytest.raises(ValueError, match=f"{relationship} ID .* multiple link owners"):
        _scene_delta(
            run_id="run-1",
            generation=1,
            sim_tick=1,
            sim_time_s=0.1,
            sequence=1,
            captured_monotonic_ns=1,
            previous_world_revision=1,
            world_revision=2,
            kind=SceneDeltaKind.STRUCTURAL,
            added_links=conflicting,
        )


def test_scene_structural_delta_rejects_locally_invalid_topology() -> None:
    base = dict(
        run_id="run-1",
        generation=1,
        sim_tick=1,
        sim_time_s=0.1,
        sequence=1,
        captured_monotonic_ns=1,
        previous_world_revision=1,
        world_revision=2,
        kind=SceneDeltaKind.STRUCTURAL,
    )
    links = _links()
    with pytest.raises(ValueError, match="multiple entity owners"):
        _scene_delta(
            **base,
            added_entities=(
                _entity(),
                replace(_other_entity(), frame_ids=("microwave.body",)),
            ),
        )
    with pytest.raises(ValueError, match="link graph must not contain a parent cycle"):
        _scene_delta(
            **base,
            added_links=(replace(links[0], parent_link_id=links[1].link_id), links[1]),
        )
    with pytest.raises(ValueError, match="contradicts the child LinkDescriptor parent"):
        _scene_delta(
            **base,
            added_links=(replace(links[1], parent_link_id=None),),
            added_articulations=(_articulation(),),
        )
    with pytest.raises(ValueError, match="multiple articulation owners"):
        _scene_delta(
            **base,
            added_articulations=(
                _articulation(),
                _other_articulation(joint_id="objects.microwave.door_hinge"),
            ),
        )


def test_scene_structural_delta_rejects_all_locally_determinable_removed_references() -> None:
    base = {
        "run_id": "run-1",
        "generation": 1,
        "sim_tick": 1,
        "sim_time_s": 0.1,
        "sequence": 1,
        "captured_monotonic_ns": 1,
        "previous_world_revision": 1,
        "world_revision": 2,
        "kind": SceneDeltaKind.STRUCTURAL,
    }
    entity = _entity()
    links = _links()
    articulation = _articulation()
    cross_entity_parent = replace(links[0], parent_link_id=_other_links()[0].link_id)
    cases = (
        {
            "added_entities": (entity,),
            "removed_link_ids": (links[0].link_id,),
        },
        {
            "added_entities": (entity,),
            "removed_articulation_entity_ids": (entity.entity_id,),
        },
        {
            "added_links": (links[0],),
            "removed_entity_ids": (links[0].entity_id,),
        },
        {
            "added_links": (links[1],),
            "removed_link_ids": (links[1].parent_link_id,),
        },
        {
            "added_links": (cross_entity_parent, _other_links()[0]),
        },
        {
            "added_articulations": (articulation,),
            "removed_entity_ids": (articulation.entity_id,),
        },
        {
            "added_articulations": (articulation,),
            "removed_link_ids": (articulation.joints[0].parent_link_id,),
        },
        {
            "added_articulations": (articulation,),
            "removed_link_ids": (articulation.joints[0].child_link_id,),
        },
    )
    for payload in cases:
        with pytest.raises(ValueError):
            _scene_delta(**base, **payload)


def test_scene_delta_cross_descriptor_closure_checks_both_joint_ends_and_declared_owners() -> None:
    base = {
        "run_id": "run-1",
        "generation": 1,
        "sim_tick": 1,
        "sim_time_s": 0.1,
        "sequence": 1,
        "captured_monotonic_ns": 1,
        "previous_world_revision": 1,
        "world_revision": 2,
        "kind": SceneDeltaKind.STRUCTURAL,
    }
    articulation = _articulation()
    microwave_links = _links()
    other_links = _other_links()

    parent_from_other = replace(
        articulation,
        joints=(replace(articulation.joints[0], parent_link_id=other_links[0].link_id),),
    )
    with pytest.raises(ValueError, match="parent link belongs to a different entity"):
        _scene_delta(
            **base,
            added_links=(microwave_links[1], other_links[0]),
            added_articulations=(parent_from_other,),
        )

    child_from_other = replace(
        articulation,
        joints=(replace(articulation.joints[0], child_link_id=other_links[1].link_id),),
    )
    with pytest.raises(ValueError, match="child link belongs to a different entity"):
        _scene_delta(
            **base,
            added_links=(microwave_links[0], other_links[1]),
            added_articulations=(child_from_other,),
        )

    wrong_frame_owner = replace(other_links[0], frame_id=_entity().frame_ids[0])
    with pytest.raises(ValueError, match="frame is declared by a different co-present entity"):
        _scene_delta(**base, added_entities=(_entity(),), added_links=(wrong_frame_owner,))

    wrong_geometry_owner = replace(other_links[0], geometry_ids=(_entity().geometry_ids[0],))
    with pytest.raises(ValueError, match="geometry is declared by a different co-present entity"):
        _scene_delta(**base, added_entities=(_entity(),), added_links=(wrong_geometry_owner,))


def test_scene_delta_states_and_attachments_never_reference_explicitly_removed_owners() -> None:
    entity_state = EntityState("objects.microwave", _pose(), _twist())
    link_state = LinkState("objects.microwave.door", _pose(), _twist())
    articulation_state = ArticulationState(
        "objects.microwave",
        ("objects.microwave.door_hinge",),
        (0.0,),
        (0.0,),
        ("rad",),
        ("rad/s",),
    )
    attachment = _attachment_state(
        "attachments.cube",
        "objects.microwave",
        "objects.cube",
        "microwave.body",
        "cube.base",
        _pose("microwave.body"),
        parent_link_id="objects.microwave.body",
    )
    base = {
        "run_id": "run-1",
        "generation": 1,
        "sim_tick": 1,
        "sim_time_s": 0.1,
        "sequence": 1,
        "captured_monotonic_ns": 1,
        "previous_world_revision": 1,
        "world_revision": 2,
    }
    cases = (
        {
            "kind": SceneDeltaKind.STATE,
            "entity_states": (entity_state,),
            "removed_entity_ids": (entity_state.entity_id,),
        },
        {"kind": SceneDeltaKind.STATE, "link_states": (link_state,), "removed_link_ids": (link_state.link_id,)},
        {
            "kind": SceneDeltaKind.STATE,
            "articulation_states": (articulation_state,),
            "removed_articulation_entity_ids": (articulation_state.entity_id,),
        },
        {
            "kind": SceneDeltaKind.ATTACHMENT,
            "attachments": (attachment,),
            "removed_entity_ids": (attachment.parent_entity_id,),
        },
        {
            "kind": SceneDeltaKind.ATTACHMENT,
            "attachments": (attachment,),
            "removed_link_ids": (attachment.parent_link_id,),
        },
    )
    for payload in cases:
        with pytest.raises(ValueError):
            _scene_delta(**base, **payload)


def test_compact_state_has_one_committed_envelope_and_declared_joint_units() -> None:
    articulation_state = ArticulationState(
        entity_id="objects.microwave",
        joint_ids=("objects.microwave.door_hinge",),
        positions=(0.5,),
        velocities=(0.1,),
        position_units=("rad",),
        velocity_units=("rad/s",),
    )
    state = _scene_state_snapshot(
        run_id="run-1",
        generation=1,
        sim_tick=12,
        sim_time_s=0.2,
        sequence=4,
        captured_monotonic_ns=10,
        world_revision=3,
        entity_states=(EntityState("objects.microwave", _pose(), _twist()),),
        link_states=(LinkState("objects.microwave.door", _pose(), _twist()),),
        articulation_states=(articulation_state,),
        attachments=(),
    )
    assert state.sim_tick == 12
    assert state.articulation_states[0].joint_ids == _articulation().joint_ids
    with pytest.raises(ValueError, match="velocity_units"):
        replace(articulation_state, velocity_units=("m/s",))
    with pytest.raises(TypeError, match="positive exact integer"):
        replace(state, generation=0)


def test_scene_state_and_delta_reject_joint_ids_with_multiple_articulation_owners() -> None:
    states = (
        ArticulationState("objects.a", ("joints.shared",), (0.0,), (0.0,), ("rad",), ("rad/s",)),
        ArticulationState("objects.b", ("joints.shared",), (0.0,), (0.0,), ("rad",), ("rad/s",)),
    )
    with pytest.raises(ValueError, match="multiple articulation owners"):
        _scene_state_snapshot("run-1", 1, 1, 0.1, 1, 1, 1, (), (), states, ())
    with pytest.raises(ValueError, match="multiple articulation owners"):
        _scene_delta(
            "run-1",
            1,
            1,
            0.1,
            1,
            1,
            1,
            2,
            SceneDeltaKind.STATE,
            articulation_states=states,
        )


def test_attachment_pose_names_its_parent_frame() -> None:
    attachment = _attachment_state(
        attachment_id="attachments.cube",
        parent_entity_id="robots.droid",
        child_entity_id="objects.cube",
        parent_frame_id="droid.gripper_center",
        child_frame_id="cube.base",
        parent_T_child=_pose("droid.gripper_center"),
        parent_link_id="robots.droid.gripper",
    )
    assert attachment.child_link_id is None
    with pytest.raises(ValueError, match="parent_frame_id"):
        replace(attachment, parent_T_child=_pose("world"))


def test_attachment_is_cross_entity_and_self_frame_transform_is_identity_without_tree_semantics() -> None:
    with pytest.raises(ValueError, match="different entities"):
        _attachment_state(
            "attachments.same-entity",
            "objects.a",
            "objects.a",
            "frames.a",
            "frames.a",
            _pose("frames.a"),
        )
    identity = _attachment_state(
        "attachments.self-frame",
        "objects.a",
        "objects.b",
        "frames.shared",
        "frames.shared",
        _pose("frames.shared"),
    )
    assert identity.parent_T_child.xyz_m == (0.0, 0.0, 0.0)
    with pytest.raises(ValueError, match="canonical identity"):
        replace(
            identity,
            parent_T_child=Pose("frames.shared", (0.1, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)),
        )

    multi_parent_and_closed_graph = (
        _attachment_state("attachments.a", "objects.a", "objects.c", "frames.a", "frames.c", _pose("frames.a")),
        _attachment_state("attachments.b", "objects.b", "objects.c", "frames.b", "frames.c", _pose("frames.b")),
        _attachment_state("attachments.c", "objects.c", "objects.a", "frames.c", "frames.a", _pose("frames.c")),
    )
    state = _scene_state_snapshot("run-1", 1, 1, 0.1, 1, 1, 1, (), (), (), multi_parent_and_closed_graph)
    assert state.attachments == multi_parent_and_closed_graph


def test_scene_delta_is_bounded_fail_closed_and_contains_no_geometry_payload_shape() -> None:
    delta = _scene_delta(
        run_id="run-1",
        generation=1,
        sim_tick=2,
        sim_time_s=0.04,
        sequence=2,
        captured_monotonic_ns=20,
        previous_world_revision=1,
        world_revision=2,
        kind=SceneDeltaKind.STATE,
        articulation_states=(
            ArticulationState(
                entity_id="objects.microwave",
                joint_ids=("objects.microwave.door_hinge",),
                positions=(0.2,),
                velocities=(0.0,),
                position_units=("rad",),
                velocity_units=("rad/s",),
            ),
        ),
    )
    assert not {"mesh", "vertices", "indices", "geometry_payload"}.intersection(field.name for field in fields(delta))
    with pytest.raises(ValueError, match="must advance"):
        replace(delta, world_revision=1)
    with pytest.raises(ValueError, match="only a resync"):
        replace(delta, resync_required=True)
    with pytest.raises(ValueError, match="only state payload"):
        replace(delta, removed_entity_ids=("objects.old",))
    with pytest.raises(ValueError, match="only attachment payload"):
        replace(delta, kind=SceneDeltaKind.ATTACHMENT)
    structural = replace(
        delta,
        kind=SceneDeltaKind.STRUCTURAL,
        catalog_revision=2,
        catalog_content_sha256="d" * 64,
        articulation_states=(),
        removed_entity_ids=("objects.old",),
    )
    assert structural.removed_entity_ids == ("objects.old",)
    with pytest.raises(ValueError, match="only structural payload"):
        replace(structural, articulation_states=delta.articulation_states)
    attachment = _attachment_state(
        attachment_id="attachments.cube",
        parent_entity_id="robots.droid",
        child_entity_id="objects.cube",
        parent_frame_id="droid.gripper_center",
        child_frame_id="cube.base",
        parent_T_child=_pose("droid.gripper_center"),
    )
    attachment_delta = replace(
        delta,
        kind=SceneDeltaKind.ATTACHMENT,
        attachment_revision=2,
        articulation_states=(),
        attachments=(attachment,),
    )
    assert attachment_delta.attachments == (attachment,)
    resync = replace(
        delta,
        kind=SceneDeltaKind.RESYNC,
        previous_catalog_content_sha256=None,
        catalog_content_sha256=None,
        articulation_states=(),
        resync_required=True,
    )
    assert resync.resync_required
    assert replace(resync, base_sequence=resync.sequence).base_sequence == resync.sequence
    assert replace(resync, base_sequence=resync.sequence + 7).base_sequence > resync.sequence
    with pytest.raises(ValueError, match="advance beyond base_sequence"):
        replace(delta, base_sequence=delta.sequence)
    with pytest.raises(ValueError, match="no partial payload"):
        replace(resync, articulation_states=delta.articulation_states)


def test_scene_delta_add_remove_ids_are_disjoint_for_every_public_relationship() -> None:
    base = {
        "run_id": "run-1",
        "generation": 1,
        "sim_tick": 1,
        "sim_time_s": 0.1,
        "sequence": 1,
        "captured_monotonic_ns": 1,
        "previous_world_revision": 1,
        "world_revision": 2,
    }
    link = _links()[0]
    articulation = _articulation()
    attachment = _attachment_state(
        "attachments.a",
        "objects.a",
        "objects.b",
        "frames.a",
        "frames.b",
        _pose("frames.a"),
    )
    cases = (
        {
            "kind": SceneDeltaKind.STRUCTURAL,
            "added_entities": (_entity(),),
            "removed_entity_ids": (_entity().entity_id,),
        },
        {
            "kind": SceneDeltaKind.STRUCTURAL,
            "added_links": (link,),
            "removed_link_ids": (link.link_id,),
        },
        {
            "kind": SceneDeltaKind.STRUCTURAL,
            "added_articulations": (articulation,),
            "removed_articulation_entity_ids": (articulation.entity_id,),
        },
        {
            "kind": SceneDeltaKind.ATTACHMENT,
            "attachments": (attachment,),
            "removed_attachment_ids": (attachment.attachment_id,),
        },
    )
    for payload in cases:
        with pytest.raises(ValueError, match="add and remove IDs must be disjoint"):
            _scene_delta(**base, **payload)


def test_query_and_catalog_order_are_never_silently_reordered() -> None:
    query = SceneQuery(entity_ids=("objects.a", "objects.b"), kinds=("articulation", "rigid"))
    assert query.entity_ids == ("objects.a", "objects.b")
    with pytest.raises(ValueError, match="deterministic"):
        SceneQuery(entity_ids=("objects.b", "objects.a"))
    with pytest.raises(ValueError, match="duplicates"):
        SceneQuery(link_ids=("link.a", "link.a"))


def test_error_envelope_has_only_frozen_stable_codes_and_bounded_text() -> None:
    error = SceneQueryError(
        SceneQueryErrorCode.ENTITY_OUT_OF_SCOPE,
        "x" * 4096,
        run_id="run-1",
        generation=2,
    )
    assert error.code == "ENTITY_OUT_OF_SCOPE"
    assert error.service_id == SCENE_QUERY_SERVICE_ID
    assert len(error.message) == 4096
    with pytest.raises((TypeError, ValueError), match="bounded") as over_limit:
        SceneQueryError(SceneQueryErrorCode.ENTITY_OUT_OF_SCOPE, _HostileEnumText("é" * 2049))
    assert over_limit.value.__cause__ is None
    assert over_limit.value.__context__ is None
    detached = SceneQueryError(SceneQueryErrorCode.ENTITY_OUT_OF_SCOPE, _HostileEnumText("bounded"))
    assert type(detached.message) is str
    assert not hasattr(detached.message, "native_handle")
    with pytest.raises(TypeError, match="not part of the @3 contract"):
        SceneQueryError("UNKNOWN", "bad")
    for invalid in ("bad\x00message", "bad\ud800message"):
        with pytest.raises(ValueError, match="portable Unicode"):
            SceneQueryError(SceneQueryErrorCode.SERVICE_REVOKED, invalid)


def test_scene_public_enums_detach_hostile_string_subclasses_before_lookup() -> None:
    delta = _scene_delta(
        run_id="run-1",
        generation=1,
        sim_tick=1,
        sim_time_s=0.1,
        sequence=1,
        captured_monotonic_ns=1,
        previous_world_revision=1,
        world_revision=2,
        kind=_HostileEnumText("structural"),  # type: ignore[arg-type]
        removed_entity_ids=("objects.old",),
    )
    error = SceneQueryError(_HostileEnumText("SERVICE_REVOKED"), "revoked")
    assert type(delta.kind) is SceneDeltaKind
    assert type(error.code) is str
    assert not hasattr(error.code, "native_handle")

    for factory in (
        lambda: replace(delta, kind=_HostileEnumText("invalid")),
        lambda: SceneQueryError(_HostileEnumText("INVALID"), "bad"),
    ):
        with pytest.raises((TypeError, ValueError)) as caught:
            factory()
        assert "TOKEN_SHOULD_NOT_ESCAPE" not in str(caught.value)
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None


def test_scene_enum_and_identifier_boundaries_ignore_forged_or_raising_instance_class() -> None:
    valid = _ClassTrapEnumText("structural")
    delta = _scene_delta(
        run_id="run-1",
        generation=1,
        sim_tick=1,
        sim_time_s=0.1,
        sequence=1,
        captured_monotonic_ns=1,
        previous_world_revision=1,
        world_revision=2,
        kind=valid,  # type: ignore[arg-type]
        removed_entity_ids=("objects.old",),
    )
    assert type(delta.kind) is SceneDeltaKind

    for forged_class in (None, str, SceneDeltaKind):
        kind = _HostileTypePretender(forged_class=forged_class)
        code = _HostileTypePretender(forged_class=forged_class)
        identifier = _HostileTypePretender(forged_class=forged_class)
        calls = (
            lambda kind=kind: replace(delta, kind=kind),
            lambda code=code: SceneQueryError(code, "bad"),
            lambda identifier=identifier: replace(_entity(), entity_id=identifier),
        )
        for hostile, factory in zip((kind, code, identifier), calls, strict=True):
            with pytest.raises((TypeError, ValueError)) as caught:
                factory()
            assert "TOKEN_SHOULD_NOT_ESCAPE" not in str(caught.value)
            assert caught.value.__cause__ is None
            assert caught.value.__context__ is None
            assert hostile.class_reads == 0


def test_scene_real_type_mro_inspection_failures_are_sanitized() -> None:
    delta = _scene_delta(
        run_id="run-1",
        generation=1,
        sim_tick=1,
        sim_time_s=0.1,
        sequence=1,
        captured_monotonic_ns=1,
        previous_world_revision=1,
        world_revision=2,
        kind=SceneDeltaKind.STRUCTURAL,
        removed_entity_ids=("objects.old",),
    )
    for factory in (
        lambda: replace(delta, kind=_MroInspectionTrap()),
        lambda: SceneQueryError(_MroInspectionTrap(), "bad"),
        lambda: replace(_articulation().joints[0], position_unit=_MroInspectionTrap()),
    ):
        with pytest.raises((TypeError, ValueError)) as caught:
            factory()
        assert "TOKEN_SHOULD_NOT_ESCAPE" not in str(caught.value)
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None
        assert not hasattr(caught.value, "native_handle")


def test_scene_metaclass_cannot_forge_a_successful_string_mro() -> None:
    trap = _ForgedMroTrap()
    delta = _scene_delta(
        run_id="run-1",
        generation=1,
        sim_tick=1,
        sim_time_s=0.1,
        sequence=1,
        captured_monotonic_ns=1,
        previous_world_revision=1,
        world_revision=2,
        kind=SceneDeltaKind.STRUCTURAL,
        removed_entity_ids=("objects.old",),
    )
    for factory in (
        lambda: replace(delta, kind=trap),
        lambda: SceneQueryError(trap, "bad"),
        lambda: replace(_articulation().joints[0], position_unit=trap),
    ):
        with pytest.raises((TypeError, ValueError)) as caught:
            factory()
        assert "TOKEN_SHOULD_NOT_ESCAPE" not in str(caught.value)
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None


def test_scene_envelope_and_revision_integers_have_one_signed_64_bit_upper_bound() -> None:
    too_large = 2**63
    state = _scene_state_snapshot(
        run_id="run-1",
        generation=1,
        sim_tick=1,
        sim_time_s=0.1,
        sequence=1,
        captured_monotonic_ns=1,
        world_revision=1,
        entity_states=(),
        link_states=(),
        articulation_states=(),
        attachments=(),
    )
    for field_name in (
        "generation",
        "sim_tick",
        "sequence",
        "captured_monotonic_ns",
        "world_revision",
    ):
        with pytest.raises(TypeError, match="bounded"):
            replace(state, **{field_name: too_large})
    catalog = _scene_catalog_snapshot(
        run_id="run-1",
        plan_digest="a" * 64,
        generation=1,
        catalog_revision=1,
        entities=(_entity(),),
        links=_links(),
        articulations=(_articulation(),),
    )
    for field_name in ("generation", "catalog_revision"):
        with pytest.raises(TypeError, match="bounded"):
            replace(catalog, **{field_name: too_large})
    delta = _scene_delta(
        run_id="run-1",
        generation=1,
        sim_tick=1,
        sim_time_s=0.1,
        sequence=1,
        captured_monotonic_ns=1,
        previous_world_revision=1,
        world_revision=2,
        kind=SceneDeltaKind.STRUCTURAL,
        removed_entity_ids=("objects.old",),
    )
    for field_name in (
        "generation",
        "sim_tick",
        "sequence",
        "captured_monotonic_ns",
        "previous_world_revision",
        "world_revision",
    ):
        with pytest.raises(TypeError, match="bounded"):
            replace(delta, **{field_name: too_large})
    with pytest.raises(TypeError, match="bounded"):
        SceneQueryError(SceneQueryErrorCode.STALE_GENERATION, "stale", generation=too_large)


def test_service_and_async_subscription_protocol_shapes_are_runtime_checkable() -> None:
    class Subscription:
        dropped = 0
        closed = False

        async def get_async(self, timeout=None):
            del timeout
            raise TimeoutError

        def close(self):
            self.closed = True

    class Service:
        service_id = SCENE_QUERY_SERVICE_ID

        def catalog(self, query=None):
            del query

        def state(self, query=None):
            del query

        def subscribe(self, query=None, capacity=16):
            del query, capacity
            return Subscription()

    assert isinstance(Subscription(), SceneDeltaSubscription)
    assert isinstance(Service(), SceneQueryService)
