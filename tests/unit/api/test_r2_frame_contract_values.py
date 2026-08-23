from __future__ import annotations

from dataclasses import FrozenInstanceError, replace

import pytest

from fastsim.api.frames import (
    FRAME_QUERY_SERVICE_ID,
    FRAME_QUERY_SERVICE_KEY,
    FrameCatalogSnapshot,
    FrameDelta,
    FrameDeltaSubscription,
    FrameDescriptor,
    FrameKind,
    FrameQuery,
    FrameQueryError,
    FrameQueryErrorCode,
    FrameQueryService,
    FrameTransform,
    TransformStamped,
)
from fastsim.api.scene import Pose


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


def _pose(frame_id: str) -> Pose:
    return Pose(frame_id=frame_id, xyz_m=(0.1, 0.2, 0.3), quat_xyzw=(0.0, 0.0, 0.0, 1.0))


def _identity_pose(frame_id: str, *, sign: float = 1.0) -> Pose:
    return Pose(frame_id=frame_id, xyz_m=(0.0, -0.0, 0.0), quat_xyzw=(0.0, 0.0, 0.0, sign))


def _frame_catalog_snapshot(*args, **kwargs) -> FrameCatalogSnapshot:
    positional = ("run_id", "plan_digest", "generation", "catalog_revision", "frames")
    values = dict(zip(positional, args, strict=False))
    values.update(kwargs)
    values.setdefault("content_sha256", "f" * 64)
    return FrameCatalogSnapshot(**values)


def _transform_stamped(*args, **kwargs) -> TransformStamped:
    positional = (
        "run_id",
        "generation",
        "sim_tick",
        "sim_time_s",
        "sequence",
        "captured_monotonic_ns",
        "transform_revision",
        "target_frame",
        "source_frame",
        "target_T_source",
    )
    values = dict(zip(positional, args, strict=False))
    values.update(kwargs)
    values.setdefault("world_revision", 1)
    values.setdefault("catalog_revision", 1)
    values.setdefault("catalog_content_sha256", "f" * 64)
    return TransformStamped(**values)


def _frame_delta(*args, **kwargs) -> FrameDelta:
    positional = (
        "run_id",
        "generation",
        "sim_tick",
        "sim_time_s",
        "sequence",
        "captured_monotonic_ns",
        "previous_transform_revision",
        "transform_revision",
    )
    values = dict(zip(positional, args, strict=False))
    values.update(kwargs)
    if values.get("sequence", 2) <= 1:
        values["sequence"] = 2
    values.setdefault("base_sequence", values["sequence"] - 1)
    values.setdefault("previous_world_revision", 1)
    values.setdefault("world_revision", 1 if values.get("resync_required") else 2)
    structural = bool(values.get("added_frames") or values.get("removed_frame_ids"))
    values.setdefault("previous_catalog_revision", 1)
    values.setdefault("catalog_revision", 2 if structural else 1)
    if values.get("resync_required"):
        values.setdefault("previous_catalog_content_sha256", None)
        values.setdefault("catalog_content_sha256", None)
    else:
        values.setdefault("previous_catalog_content_sha256", "f" * 64)
        values.setdefault("catalog_content_sha256", ("e" if structural else "f") * 64)
    return FrameDelta(**values)


def _world() -> FrameDescriptor:
    return FrameDescriptor(frame_id="world", kind=FrameKind.WORLD, parent_frame_id=None)


def _link() -> FrameDescriptor:
    return FrameDescriptor(
        frame_id="droid.panda_link0",
        kind=FrameKind.LINK,
        parent_frame_id="world",
        owner_entity_id="robots.droid",
        owner_link_id="robots.droid.panda_link0",
    )


def test_service_ids_and_frame_kinds_are_exact() -> None:
    assert FRAME_QUERY_SERVICE_KEY == "frame.query"
    assert FRAME_QUERY_SERVICE_ID == "fastsim.frame.query@3"
    assert tuple(FrameKind) == (
        FrameKind.WORLD,
        FrameKind.BASE,
        FrameKind.LINK,
        FrameKind.JOINT,
        FrameKind.EE,
        FrameKind.TOOL,
        FrameKind.SENSOR,
        FrameKind.REFERENCE,
    )


def test_frame_descriptor_has_explicit_parent_and_ownership_invariants() -> None:
    world = _world()
    link = _link()
    assert world.parent_frame_id is None
    assert link.owner_entity_id == "robots.droid"
    with pytest.raises(FrozenInstanceError):
        link.frame_id = "other"  # type: ignore[misc]
    with pytest.raises(ValueError, match="world frame"):
        replace(world, owner_entity_id="robots.droid")
    with pytest.raises(ValueError, match="requires an explicit parent"):
        replace(link, parent_frame_id=None)
    with pytest.raises(ValueError, match="both entity and link ownership"):
        replace(link, owner_link_id=None)
    with pytest.raises(ValueError, match="own parent"):
        replace(link, parent_frame_id=link.frame_id)


def test_generic_reference_frames_support_world_and_entity_ownership_without_action_semantics() -> None:
    world_reference = FrameDescriptor(
        frame_id="reference.map_origin",
        kind=FrameKind.REFERENCE,
        parent_frame_id="world",
        name="map-origin",
    )
    entity_base = FrameDescriptor(
        frame_id="fixture.base",
        kind=FrameKind.BASE,
        parent_frame_id="world",
        owner_entity_id="objects.fixture",
    )
    entity_reference = FrameDescriptor(
        frame_id="fixture.inspection",
        kind=FrameKind.REFERENCE,
        parent_frame_id=entity_base.frame_id,
        owner_entity_id="objects.fixture",
        name="inspection-origin",
    )
    catalog = _frame_catalog_snapshot(
        run_id="run-1",
        plan_digest="a" * 64,
        generation=1,
        catalog_revision=1,
        frames=tuple(
            sorted((_world(), world_reference, entity_base, entity_reference), key=lambda item: item.frame_id)
        ),
    )
    assert catalog.frames[0].kind is FrameKind.BASE
    assert catalog.frames[2].owner_entity_id is None
    assert catalog.frames[3].kind is FrameKind.WORLD

    with pytest.raises(ValueError, match="stable physical name"):
        replace(world_reference, name=None)
    with pytest.raises(ValueError, match="link owner also requires its entity owner"):
        replace(world_reference, owner_link_id="objects.fixture.link")
    duplicate_world_key = replace(world_reference, frame_id="reference.map_origin_alias")
    with pytest.raises(ValueError, match="physical frame names must be unique"):
        replace(
            catalog,
            frames=tuple(sorted((*catalog.frames, duplicate_world_key), key=lambda item: item.frame_id)),
        )


def test_named_end_effector_frame_keeps_a_stable_physical_name() -> None:
    end_effector = FrameDescriptor(
        frame_id="droid.ee",
        kind=FrameKind.EE,
        parent_frame_id="droid.gripper_link",
        owner_entity_id="robots.droid",
        owner_link_id="robots.droid.gripper",
        name="gripper_center",
    )
    assert end_effector.kind is FrameKind.EE
    assert end_effector.name == "gripper_center"
    assert not hasattr(end_effector, "semantic_key")


def test_frame_catalog_is_immutable_and_requires_deterministic_id_order() -> None:
    catalog = _frame_catalog_snapshot(
        run_id="run-1",
        plan_digest="a" * 64,
        generation=1,
        catalog_revision=2,
        frames=(_link(), _world()),
    )
    assert tuple(frame.frame_id for frame in catalog.frames) == ("droid.panda_link0", "world")
    with pytest.raises(ValueError, match="deterministic"):
        replace(catalog, frames=tuple(reversed(catalog.frames)))
    with pytest.raises(ValueError, match="unique"):
        replace(catalog, frames=(_world(), _world()))


def test_frame_catalog_and_delta_have_at_most_one_world_and_disjoint_changes() -> None:
    worlds = (
        FrameDescriptor("world.a", FrameKind.WORLD, None),
        FrameDescriptor("world.b", FrameKind.WORLD, None),
    )
    with pytest.raises(ValueError, match="at most one world frame"):
        _frame_catalog_snapshot("run-1", "a" * 64, 1, 1, worlds)
    with pytest.raises(ValueError, match="at most one world frame"):
        _frame_delta("run-1", 1, 1, 0.1, 1, 1, 1, 2, added_frames=worlds)
    with pytest.raises(ValueError, match="must be disjoint"):
        _frame_delta(
            "run-1",
            1,
            1,
            0.1,
            1,
            1,
            1,
            2,
            added_frames=(worlds[0],),
            removed_frame_ids=(worlds[0].frame_id,),
        )


def test_frame_catalog_and_structural_delta_reject_bounded_parent_cycles() -> None:
    count = 256
    cyclic = tuple(
        FrameDescriptor(
            frame_id=f"frames.f{index:03d}",
            kind=FrameKind.REFERENCE,
            parent_frame_id=f"frames.f{(index + 1) % count:03d}",
            owner_entity_id="objects.fixture",
            name=f"reference-{index:03d}",
        )
        for index in range(count)
    )
    with pytest.raises(ValueError, match="frame catalog must not contain a parent cycle"):
        _frame_catalog_snapshot(
            run_id="run-1",
            plan_digest="a" * 64,
            generation=1,
            catalog_revision=1,
            frames=(*cyclic, _world()),
        )
    valid_partial = tuple(
        replace(frame, parent_frame_id=("world" if index == count - 1 else frame.parent_frame_id))
        for index, frame in enumerate(cyclic)
    )
    snapshot = _frame_catalog_snapshot(
        run_id="run-1",
        plan_digest="a" * 64,
        generation=1,
        catalog_revision=1,
        frames=(*valid_partial, _world()),
    )
    assert len(snapshot.frames) == count + 1
    with pytest.raises(ValueError, match="structural delta must not contain a parent cycle"):
        _frame_delta(
            run_id="run-1",
            generation=1,
            sim_tick=1,
            sim_time_s=0.1,
            sequence=1,
            captured_monotonic_ns=1,
            previous_transform_revision=1,
            transform_revision=2,
            added_frames=cyclic,
        )


def test_lookup_result_defines_target_T_source_and_committed_envelope() -> None:
    stamped = _transform_stamped(
        run_id="run-1",
        generation=2,
        sim_tick=40,
        sim_time_s=0.8,
        sequence=8,
        captured_monotonic_ns=100,
        transform_revision=5,
        target_frame="world",
        source_frame="droid.gripper_center",
        target_T_source=_pose("world"),
    )
    assert stamped.target_T_source.frame_id == stamped.target_frame
    assert stamped.target_T_source.xyz_m == (0.1, 0.2, 0.3)
    with pytest.raises(ValueError, match="expressed in target_frame"):
        replace(stamped, target_T_source=_pose("droid.gripper_center"))
    with pytest.raises(TypeError, match="positive exact integer"):
        replace(stamped, generation=0)
    with pytest.raises(ValueError, match="finite non-negative"):
        replace(stamped, sim_time_s=float("inf"))
    with pytest.raises(ValueError, match="portable Unicode"):
        replace(stamped, run_id="bad\x00run")
    with pytest.raises(ValueError, match="portable Unicode"):
        replace(stamped, run_id="bad\ud800run")


def test_self_transform_requires_canonical_identity_for_value_and_stamped_lookup() -> None:
    positive = FrameTransform("world", "world", _identity_pose("world"))
    negative = FrameTransform("world", "world", _identity_pose("world", sign=-1.0))
    assert positive == negative
    assert negative.target_T_source.quat_xyzw == (0.0, 0.0, 0.0, 1.0)
    with pytest.raises(ValueError, match="canonical identity"):
        FrameTransform("world", "world", _pose("world"))
    with pytest.raises(ValueError, match="canonical identity"):
        FrameTransform(
            "world",
            "world",
            Pose(
                frame_id="world",
                xyz_m=(0.0, 0.0, 0.0),
                quat_xyzw=(0.0, 0.0, 2**-0.5, 2**-0.5),
            ),
        )
    with pytest.raises(ValueError, match="canonical identity"):
        _transform_stamped(
            run_id="run-1",
            generation=1,
            sim_tick=1,
            sim_time_s=0.1,
            sequence=1,
            captured_monotonic_ns=1,
            transform_revision=1,
            target_frame="world",
            source_frame="world",
            target_T_source=_pose("world"),
        )


def test_frame_delta_is_ordered_and_overflow_resync_is_terminal() -> None:
    transform = FrameTransform(
        target_frame="world",
        source_frame="droid.gripper_center",
        target_T_source=_pose("world"),
    )
    delta = _frame_delta(
        run_id="run-1",
        generation=1,
        sim_tick=2,
        sim_time_s=0.04,
        sequence=2,
        captured_monotonic_ns=20,
        previous_transform_revision=1,
        transform_revision=2,
        transforms=(transform,),
    )
    assert delta.transforms == (transform,)
    with pytest.raises(ValueError, match="must agree"):
        replace(delta, transform_revision=1)
    with pytest.raises(ValueError, match="cannot contain"):
        replace(delta, resync_required=True)
    resync = replace(
        delta,
        transforms=(),
        previous_catalog_content_sha256=None,
        catalog_content_sha256=None,
        resync_required=True,
    )
    assert resync.resync_required
    assert replace(resync, base_sequence=resync.sequence).base_sequence == resync.sequence
    assert replace(resync, base_sequence=resync.sequence + 7).base_sequence > resync.sequence
    with pytest.raises(ValueError, match="advance beyond base_sequence"):
        replace(delta, base_sequence=delta.sequence)
    with pytest.raises(ValueError, match="must contain"):
        replace(resync, resync_required=False)


def test_frame_delta_rejects_removed_parent_and_transform_endpoint_references() -> None:
    base = {
        "run_id": "run-1",
        "generation": 1,
        "sim_tick": 1,
        "sim_time_s": 0.1,
        "sequence": 1,
        "captured_monotonic_ns": 1,
        "previous_transform_revision": 1,
        "transform_revision": 2,
    }
    with pytest.raises(ValueError, match="removed parent frame"):
        _frame_delta(
            **base,
            added_frames=(FrameDescriptor("frames.child", FrameKind.BASE, "frames.parent", "objects.a"),),
            removed_frame_ids=("frames.parent",),
        )
    transform = FrameTransform("frames.a", "frames.b", Pose("frames.a", (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)))
    for removed_frame in (transform.target_frame, transform.source_frame):
        with pytest.raises(ValueError, match="transform cannot reference a removed frame"):
            _frame_delta(**base, removed_frame_ids=(removed_frame,), transforms=(transform,))


def test_frame_query_is_bounded_and_deterministic() -> None:
    query = FrameQuery(
        frame_ids=("droid.base", "droid.ee"),
        entity_ids=("robots.droid",),
        kinds=(FrameKind.EE, FrameKind.LINK),
    )
    assert query.kinds == (FrameKind.EE, FrameKind.LINK)
    with pytest.raises(ValueError, match="deterministic"):
        FrameQuery(frame_ids=("world", "droid.base"))
    with pytest.raises(ValueError, match="unsupported"):
        FrameQuery(kinds=("camera",))  # type: ignore[arg-type]


def test_frame_errors_preserve_stable_fail_closed_code_and_scope() -> None:
    error = FrameQueryError(
        FrameQueryErrorCode.FRAME_DISCONNECTED,
        "x" * 4096,
        run_id="run-1",
        generation=1,
    )
    assert error.code == "FRAME_DISCONNECTED"
    assert error.service_id == FRAME_QUERY_SERVICE_ID
    assert len(error.message) == 4096
    with pytest.raises((TypeError, ValueError), match="bounded") as over_limit:
        FrameQueryError(FrameQueryErrorCode.FRAME_DISCONNECTED, _HostileEnumText("é" * 2049))
    assert over_limit.value.__cause__ is None
    assert over_limit.value.__context__ is None
    detached = FrameQueryError(FrameQueryErrorCode.FRAME_DISCONNECTED, _HostileEnumText("bounded"))
    assert type(detached.message) is str
    assert not hasattr(detached.message, "native_handle")
    missing_entity = FrameQueryError(FrameQueryErrorCode.ENTITY_NOT_FOUND, "missing")
    assert missing_entity.code == "ENTITY_NOT_FOUND"
    with pytest.raises(TypeError, match="not part of the @3 contract"):
        FrameQueryError("UNKNOWN", "bad")
    for invalid in ("bad\x00message", "bad\ud800message"):
        with pytest.raises(ValueError, match="portable Unicode"):
            FrameQueryError(FrameQueryErrorCode.SERVICE_REVOKED, invalid)


def test_frame_public_enums_detach_hostile_string_subclasses_before_lookup() -> None:
    world = FrameDescriptor("world", _HostileEnumText("world"), None)  # type: ignore[arg-type]
    query = FrameQuery(kinds=(_HostileEnumText("world"),))  # type: ignore[arg-type]
    error = FrameQueryError(_HostileEnumText("SERVICE_REVOKED"), "revoked")
    assert type(world.kind) is FrameKind
    assert type(query.kinds[0]) is FrameKind
    assert type(error.code) is str
    assert not hasattr(error.code, "native_handle")

    for factory in (
        lambda: FrameDescriptor("world", _HostileEnumText("invalid"), None),
        lambda: FrameQuery(kinds=(_HostileEnumText("invalid"),)),
        lambda: FrameQueryError(_HostileEnumText("INVALID"), "bad"),
    ):
        with pytest.raises((TypeError, ValueError)) as caught:
            factory()
        assert "TOKEN_SHOULD_NOT_ESCAPE" not in str(caught.value)
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None


def test_frame_enum_and_identifier_boundaries_ignore_forged_or_raising_instance_class() -> None:
    valid = _ClassTrapEnumText("world")
    world = FrameDescriptor("world", valid, None)  # type: ignore[arg-type]
    query = FrameQuery(kinds=(valid,))  # type: ignore[arg-type]
    assert type(world.kind) is FrameKind
    assert type(query.kinds[0]) is FrameKind

    for forged_class in (None, str, FrameKind):
        descriptor_kind = _HostileTypePretender(forged_class=forged_class)
        query_kind = _HostileTypePretender(forged_class=forged_class)
        code = _HostileTypePretender(forged_class=forged_class)
        identifier = _HostileTypePretender(forged_class=forged_class)
        calls = (
            lambda descriptor_kind=descriptor_kind: FrameDescriptor("world", descriptor_kind, None),
            lambda query_kind=query_kind: FrameQuery(kinds=(query_kind,)),
            lambda code=code: FrameQueryError(code, "bad"),
            lambda identifier=identifier: FrameDescriptor(identifier, FrameKind.WORLD, None),
        )
        for hostile, factory in zip((descriptor_kind, query_kind, code, identifier), calls, strict=True):
            with pytest.raises((TypeError, ValueError)) as caught:
                factory()
            assert "TOKEN_SHOULD_NOT_ESCAPE" not in str(caught.value)
            assert caught.value.__cause__ is None
            assert caught.value.__context__ is None
            assert hostile.class_reads == 0


def test_frame_real_type_mro_inspection_failures_are_sanitized() -> None:
    for factory in (
        lambda: FrameDescriptor("world", _MroInspectionTrap(), None),
        lambda: FrameQuery(kinds=(_MroInspectionTrap(),)),
        lambda: FrameQueryError(_MroInspectionTrap(), "bad"),
    ):
        with pytest.raises((TypeError, ValueError)) as caught:
            factory()
        assert "TOKEN_SHOULD_NOT_ESCAPE" not in str(caught.value)
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None
        assert not hasattr(caught.value, "native_handle")


def test_frame_metaclass_cannot_forge_a_successful_string_mro() -> None:
    trap = _ForgedMroTrap()
    for factory in (
        lambda: FrameDescriptor("world", trap, None),
        lambda: FrameQuery(kinds=(trap,)),
        lambda: FrameQueryError(trap, "bad"),
    ):
        with pytest.raises((TypeError, ValueError)) as caught:
            factory()
        assert "TOKEN_SHOULD_NOT_ESCAPE" not in str(caught.value)
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None


def test_frame_envelope_and_revision_integers_have_one_signed_64_bit_upper_bound() -> None:
    too_large = 2**63
    stamped = _transform_stamped(
        run_id="run-1",
        generation=1,
        sim_tick=1,
        sim_time_s=0.1,
        sequence=1,
        captured_monotonic_ns=1,
        transform_revision=1,
        target_frame="world",
        source_frame="droid.base",
        target_T_source=_pose("world"),
    )
    for field_name in (
        "generation",
        "sim_tick",
        "sequence",
        "captured_monotonic_ns",
        "transform_revision",
    ):
        with pytest.raises(TypeError, match="bounded"):
            replace(stamped, **{field_name: too_large})
    catalog = _frame_catalog_snapshot(
        run_id="run-1",
        plan_digest="a" * 64,
        generation=1,
        catalog_revision=1,
        frames=(_link(), _world()),
    )
    for field_name in ("generation", "catalog_revision"):
        with pytest.raises(TypeError, match="bounded"):
            replace(catalog, **{field_name: too_large})
    delta = _frame_delta(
        run_id="run-1",
        generation=1,
        sim_tick=1,
        sim_time_s=0.1,
        sequence=1,
        captured_monotonic_ns=1,
        previous_transform_revision=1,
        transform_revision=2,
        transforms=(
            FrameTransform(
                target_frame="world",
                source_frame="droid.base",
                target_T_source=_pose("world"),
            ),
        ),
    )
    for field_name in (
        "generation",
        "sim_tick",
        "sequence",
        "captured_monotonic_ns",
        "previous_transform_revision",
        "transform_revision",
    ):
        with pytest.raises(TypeError, match="bounded"):
            replace(delta, **{field_name: too_large})
    with pytest.raises(TypeError, match="bounded"):
        FrameQueryError(FrameQueryErrorCode.STALE_GENERATION, "stale", generation=too_large)


def test_frame_service_and_async_subscription_protocol_shapes_are_runtime_checkable() -> None:
    class Subscription:
        dropped = 0
        closed = False

        async def get_async(self, timeout=None):
            del timeout
            raise TimeoutError

        def close(self):
            self.closed = True

    class Service:
        service_id = FRAME_QUERY_SERVICE_ID

        def catalog(self, query=None):
            del query

        def lookup(self, target_frame, source_frame, *, generation=None):
            del target_frame, source_frame, generation

        def subscribe(self, query=None, capacity=16):
            del query, capacity
            return Subscription()

    assert isinstance(Subscription(), FrameDeltaSubscription)
    assert isinstance(Service(), FrameQueryService)
