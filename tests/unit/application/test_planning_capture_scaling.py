from __future__ import annotations

import asyncio
import gc
import math
import statistics
import time
from dataclasses import dataclass, replace

import pytest

from fastsim.api.frames import FrameCatalogSnapshot, FrameDescriptor, FrameKind, TransformStamped
from fastsim.api.geometry import (
    CollisionFilterMetadata,
    GeometryCatalogEntry,
    GeometryCatalogSnapshot,
    GeometryMotionClass,
    GeometryPurpose,
    GeometryQuery,
    GeometryRepresentation,
    GeometryTransform,
    GeometryTransformSnapshot,
    InlineBox,
)
from fastsim.api.scene import (
    ArticulationState,
    EntityDescriptor,
    EntityState,
    Pose,
    SceneCatalogSnapshot,
    SceneStateSnapshot,
    Twist,
)
from fastsim.api.services import (
    ControlAxisDescriptor,
    ControlCommandSpaceDescriptor,
    ControlControllerExecutionDescriptor,
    ControlTargetDescriptor,
)
from fastsim.application._planning_capture import (
    _ANGULAR_POSITION_TOLERANCE_RAD,
    _ANGULAR_VELOCITY_TOLERANCE_RAD_S,
    _LINEAR_POSITION_TOLERANCE_M,
    _LINEAR_VELOCITY_TOLERANCE_M_S,
    _planning_world_equivalent,
    _target_catalog_digest,
    _world_dependency,
)
from fastsim.application._planning_provider import _scoped_digest
from fastsim.plan import content_digest
from fastsim.plan.immutable import PortableValueError

_RUN_ID = "run-1"
_PLAN_DIGEST = "a" * 64
_CATALOG_DIGEST = "b" * 64
_LARGE_GEOMETRY_COUNT = 4_247
_OBSERVED_STATIONARY_JOINT_NOISE_RAD = 2.4e-6
_PORTABLE_LIMIT_TARGET_COUNT = 2_942


@dataclass(frozen=True, slots=True)
class _LargeComposite:
    provider_id: str
    world_id: str
    environment_index: int
    scene_catalog: SceneCatalogSnapshot
    scene_state: SceneStateSnapshot
    frame_catalog: FrameCatalogSnapshot
    frame_transforms: tuple[TransformStamped, ...]
    geometry_catalog: GeometryCatalogSnapshot
    geometry_transforms: GeometryTransformSnapshot


def _pose(frame_id: str, x: float = 0.0) -> Pose:
    return Pose(frame_id, (x, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))


def _z_rotation(frame_id: str, angle_rad: float, *, x: float = 0.0) -> Pose:
    half = angle_rad / 2.0
    return Pose(frame_id, (x, 0.0, 0.0), (0.0, 0.0, math.sin(half), math.cos(half)))


def _control_targets(count: int) -> tuple[ControlTargetDescriptor, ...]:
    controller_id = "joint.passthrough@1"
    execution = ControlControllerExecutionDescriptor(
        controller_id,
        ("controller_default", "hold", "zero"),
        False,
    )
    space = ControlCommandSpaceDescriptor(
        "joint.position@1",
        (controller_id,),
        (ControlAxisDescriptor("joint1", ("rad",)),),
        "forbidden",
        None,
        None,
        {},
    )
    return tuple(
        ControlTargetDescriptor(
            binding_role=f"robot{index:05d}",
            entity_id=f"robot{index:05d}",
            resource_group=f"arm{index:05d}",
            controller_ids=(controller_id,),
            controller_executions=(execution,),
            command_space_ids=(space.command_space_id,),
            command_spaces=(space,),
            max_command_rate_hz=240.0,
        )
        for index in range(count)
    )


def _median_process_seconds(operation, *, repeats: int = 3) -> float:
    operation()
    gc.collect()
    collection_was_enabled = gc.isenabled()
    gc.disable()
    try:
        samples = []
        for _ in range(repeats):
            started = time.process_time()
            operation()
            samples.append(time.process_time() - started)
    finally:
        if collection_was_enabled:
            gc.enable()
    return statistics.median(samples)


def _geometry_entries(
    *,
    entity_id: str,
    frame_id: str,
    prefix: str,
    count: int,
) -> tuple[GeometryCatalogEntry, ...]:
    collision_filter = CollisionFilterMetadata("objects", ("objects",))
    inline = InlineBox((0.1, 0.1, 0.1))
    local_pose = _pose(frame_id)
    return tuple(
        GeometryCatalogEntry(
            geometry_id=f"geometry.{prefix}.{index:05d}",
            entity_id=entity_id,
            link_id=None,
            purpose=GeometryPurpose.COLLISION,
            representation=GeometryRepresentation.BOX,
            local_pose=local_pose,
            scale_xyz=(1.0, 1.0, 1.0),
            motion_class=GeometryMotionClass.STATIC,
            collision_filter=collision_filter,
            provenance_sha256="c" * 64,
            inline=inline,
        )
        for index in range(count)
    )


@pytest.fixture(scope="module")
def large_composite() -> _LargeComposite:
    alpha_count = (_LARGE_GEOMETRY_COUNT + 1) // 2
    beta_count = _LARGE_GEOMETRY_COUNT - alpha_count
    alpha_entries = _geometry_entries(
        entity_id="objects.alpha",
        frame_id="frame.alpha",
        prefix="alpha",
        count=alpha_count,
    )
    beta_entries = _geometry_entries(
        entity_id="objects.beta",
        frame_id="frame.beta",
        prefix="beta",
        count=beta_count,
    )
    entries = (*alpha_entries, *beta_entries)
    entities = (
        EntityDescriptor(
            entity_id="objects.alpha",
            authored_name="alpha",
            kind="rigid",
            enabled=True,
            component_identity="object://test/alpha",
            component_version="1.0.0",
            frame_ids=("frame.alpha",),
            geometry_ids=tuple(entry.geometry_id for entry in alpha_entries),
        ),
        EntityDescriptor(
            entity_id="objects.beta",
            authored_name="beta",
            kind="rigid",
            enabled=True,
            component_identity="object://test/beta",
            component_version="1.0.0",
            frame_ids=("frame.beta",),
            geometry_ids=tuple(entry.geometry_id for entry in beta_entries),
        ),
    )
    scene_catalog = SceneCatalogSnapshot(
        _RUN_ID,
        _PLAN_DIGEST,
        1,
        1,
        _CATALOG_DIGEST,
        entities,
        (),
        (),
    )
    scene_state = SceneStateSnapshot(
        _RUN_ID,
        1,
        0,
        0.0,
        1,
        1,
        1,
        1,
        _CATALOG_DIGEST,
        1,
        (
            EntityState("objects.alpha", _pose("world"), Twist("world", (0.0,) * 3, (0.0,) * 3)),
            EntityState("objects.beta", _pose("world"), Twist("world", (0.0,) * 3, (0.0,) * 3)),
        ),
        (),
        (),
        (),
    )
    frame_catalog = FrameCatalogSnapshot(
        _RUN_ID,
        _PLAN_DIGEST,
        1,
        1,
        _CATALOG_DIGEST,
        (
            FrameDescriptor("frame.alpha", FrameKind.BASE, "world", owner_entity_id="objects.alpha"),
            FrameDescriptor("frame.beta", FrameKind.BASE, "world", owner_entity_id="objects.beta"),
            FrameDescriptor("world", FrameKind.WORLD, None),
        ),
    )
    geometry_catalog = GeometryCatalogSnapshot(
        _RUN_ID,
        _PLAN_DIGEST,
        1,
        1,
        1,
        1,
        _CATALOG_DIGEST,
        entries,
    )
    geometry_transforms = GeometryTransformSnapshot(
        _RUN_ID,
        1,
        0,
        0.0,
        1,
        1,
        1,
        1,
        1,
        _CATALOG_DIGEST,
        1,
        1,
        "world",
        tuple(GeometryTransform(entry.geometry_id, _pose("world")) for entry in entries),
        (),
    )
    return _LargeComposite(
        provider_id="provider.test",
        world_id="world.test",
        environment_index=0,
        scene_catalog=scene_catalog,
        scene_state=scene_state,
        frame_catalog=frame_catalog,
        frame_transforms=(),
        geometry_catalog=geometry_catalog,
        geometry_transforms=geometry_transforms,
    )


@pytest.fixture(scope="module")
def dynamic_composite(large_composite: _LargeComposite) -> _LargeComposite:
    scene_state = replace(
        large_composite.scene_state,
        articulation_states=(
            ArticulationState(
                "objects.alpha",
                ("joint.alpha.revolute", "joint.alpha.prismatic"),
                (0.0, 0.0),
                (0.0, 0.0),
                ("rad", "m"),
                ("rad/s", "m/s"),
            ),
        ),
    )
    frame_transforms = (
        TransformStamped(
            _RUN_ID,
            1,
            0,
            0.0,
            1,
            1,
            1,
            1,
            _CATALOG_DIGEST,
            1,
            "world",
            "frame.alpha",
            _pose("world"),
        ),
        TransformStamped(
            _RUN_ID,
            1,
            0,
            0.0,
            1,
            1,
            1,
            1,
            _CATALOG_DIGEST,
            1,
            "world",
            "frame.beta",
            _pose("world"),
        ),
    )
    return replace(
        large_composite,
        scene_state=scene_state,
        frame_transforms=frame_transforms,
    )


def test_collision_dependency_is_deterministic_above_the_portable_graph_budget(
    large_composite: _LargeComposite,
) -> None:
    first_scopes, first = _world_dependency(large_composite, profile="collision-aware")
    second_scopes, second = _world_dependency(large_composite, profile="collision-aware")

    assert len(large_composite.geometry_catalog.entries) == _LARGE_GEOMETRY_COUNT
    assert first_scopes == ("entity:objects.alpha", "entity:objects.beta")
    assert second_scopes == first_scopes
    assert second == first


def test_dynamic_tick_and_revision_only_changes_are_equivalent(
    dynamic_composite: _LargeComposite,
) -> None:
    changed_scene = replace(
        dynamic_composite.scene_state,
        sim_tick=7,
        sim_time_s=7.0 / 60.0,
        sequence=7,
        captured_monotonic_ns=7,
        world_revision=7,
        attachment_revision=7,
    )
    changed_frames = tuple(
        replace(
            transform,
            sim_tick=7,
            sim_time_s=7.0 / 60.0,
            sequence=7,
            captured_monotonic_ns=7,
            world_revision=7,
            transform_revision=7,
        )
        for transform in dynamic_composite.frame_transforms
    )
    changed_geometry = replace(
        dynamic_composite.geometry_transforms,
        sim_tick=7,
        sim_time_s=7.0 / 60.0,
        sequence=7,
        captured_monotonic_ns=7,
        world_revision=7,
        transform_revision=7,
        attachment_revision=7,
    )
    changed = replace(
        dynamic_composite,
        scene_state=changed_scene,
        frame_transforms=changed_frames,
        geometry_transforms=changed_geometry,
    )

    assert _planning_world_equivalent(dynamic_composite, changed, profile="collision-aware")
    assert _world_dependency(dynamic_composite, profile="collision-aware") == _world_dependency(
        changed,
        profile="collision-aware",
    )


def test_subthreshold_pose_twist_joint_frame_and_geometry_noise_is_equivalent(
    dynamic_composite: _LargeComposite,
) -> None:
    alpha = dynamic_composite.scene_state.entity_states[0]
    noisy_alpha = replace(
        alpha,
        pose=_z_rotation(
            "world",
            _ANGULAR_POSITION_TOLERANCE_RAD * 0.5,
            x=_LINEAR_POSITION_TOLERANCE_M * 0.5,
        ),
        twist=Twist(
            "world",
            (_LINEAR_VELOCITY_TOLERANCE_M_S * 0.5, 0.0, 0.0),
            (0.0, 0.0, _ANGULAR_VELOCITY_TOLERANCE_RAD_S * 0.5),
        ),
    )
    articulation = dynamic_composite.scene_state.articulation_states[0]
    noisy_articulation = replace(
        articulation,
        positions=(
            _ANGULAR_POSITION_TOLERANCE_RAD * 0.5,
            _LINEAR_POSITION_TOLERANCE_M * 0.5,
        ),
        velocities=(
            _ANGULAR_VELOCITY_TOLERANCE_RAD_S * 0.5,
            _LINEAR_VELOCITY_TOLERANCE_M_S * 0.5,
        ),
    )
    noisy_scene = replace(
        dynamic_composite.scene_state,
        entity_states=(noisy_alpha, *dynamic_composite.scene_state.entity_states[1:]),
        articulation_states=(noisy_articulation,),
    )
    noisy_frames = (
        replace(
            dynamic_composite.frame_transforms[0],
            target_T_source=_z_rotation(
                "world",
                _ANGULAR_POSITION_TOLERANCE_RAD * 0.5,
                x=_LINEAR_POSITION_TOLERANCE_M * 0.5,
            ),
        ),
        *dynamic_composite.frame_transforms[1:],
    )
    geometry = dynamic_composite.geometry_transforms.transforms[0]
    noisy_geometry = replace(
        dynamic_composite.geometry_transforms,
        transforms=(
            replace(
                geometry,
                world_pose=_z_rotation(
                    "world",
                    _ANGULAR_POSITION_TOLERANCE_RAD * 0.5,
                    x=_LINEAR_POSITION_TOLERANCE_M * 0.5,
                ),
            ),
            *dynamic_composite.geometry_transforms.transforms[1:],
        ),
    )
    changed = replace(
        dynamic_composite,
        scene_state=noisy_scene,
        frame_transforms=noisy_frames,
        geometry_transforms=noisy_geometry,
    )

    assert _planning_world_equivalent(dynamic_composite, changed, profile="collision-aware")
    # The exact dependency remains useful as an audit identity; tolerance is
    # applied structurally during revalidation rather than by quantizing it.
    assert _world_dependency(dynamic_composite, profile="collision-aware") != _world_dependency(
        changed,
        profile="collision-aware",
    )


@pytest.mark.parametrize(
    "change",
    (
        "entity_translation",
        "entity_rotation",
        "linear_twist",
        "angular_twist",
        "revolute_position",
        "prismatic_position",
        "revolute_velocity",
        "prismatic_velocity",
        "frame_rotation",
        "geometry_translation",
    ),
)
def test_above_threshold_physical_motion_is_not_equivalent(
    dynamic_composite: _LargeComposite,
    change: str,
) -> None:
    scene = dynamic_composite.scene_state
    frames = dynamic_composite.frame_transforms
    geometry = dynamic_composite.geometry_transforms
    alpha = scene.entity_states[0]
    articulation = scene.articulation_states[0]
    factor = 1.01

    if change == "entity_translation":
        alpha = replace(alpha, pose=_pose("world", _LINEAR_POSITION_TOLERANCE_M * factor))
    elif change == "entity_rotation":
        alpha = replace(alpha, pose=_z_rotation("world", _ANGULAR_POSITION_TOLERANCE_RAD * factor))
    elif change == "linear_twist":
        alpha = replace(
            alpha,
            twist=Twist("world", (_LINEAR_VELOCITY_TOLERANCE_M_S * factor, 0.0, 0.0), (0.0,) * 3),
        )
    elif change == "angular_twist":
        alpha = replace(
            alpha,
            twist=Twist("world", (0.0,) * 3, (0.0, 0.0, _ANGULAR_VELOCITY_TOLERANCE_RAD_S * factor)),
        )
    elif change == "revolute_position":
        articulation = replace(
            articulation,
            positions=(_ANGULAR_POSITION_TOLERANCE_RAD * factor, 0.0),
        )
    elif change == "prismatic_position":
        articulation = replace(
            articulation,
            positions=(0.0, _LINEAR_POSITION_TOLERANCE_M * factor),
        )
    elif change == "revolute_velocity":
        articulation = replace(
            articulation,
            velocities=(_ANGULAR_VELOCITY_TOLERANCE_RAD_S * factor, 0.0),
        )
    elif change == "prismatic_velocity":
        articulation = replace(
            articulation,
            velocities=(0.0, _LINEAR_VELOCITY_TOLERANCE_M_S * factor),
        )
    elif change == "frame_rotation":
        frames = (
            replace(
                frames[0],
                target_T_source=_z_rotation("world", _ANGULAR_POSITION_TOLERANCE_RAD * factor),
            ),
            *frames[1:],
        )
    else:
        first_geometry = geometry.transforms[0]
        geometry = replace(
            geometry,
            transforms=(
                replace(
                    first_geometry,
                    world_pose=_pose("world", _LINEAR_POSITION_TOLERANCE_M * factor),
                ),
                *geometry.transforms[1:],
            ),
        )

    changed = replace(
        dynamic_composite,
        scene_state=replace(
            scene,
            entity_states=(alpha, *scene.entity_states[1:]),
            articulation_states=(articulation,),
        ),
        frame_transforms=frames,
        geometry_transforms=geometry,
    )

    assert not _planning_world_equivalent(dynamic_composite, changed, profile="collision-aware")


@pytest.mark.parametrize("catalog", ("scene", "frame", "geometry"))
def test_static_catalog_identity_changes_are_not_equivalent(
    dynamic_composite: _LargeComposite,
    catalog: str,
) -> None:
    changed = dynamic_composite
    if catalog == "scene":
        changed = replace(
            dynamic_composite,
            scene_catalog=replace(dynamic_composite.scene_catalog, content_sha256="d" * 64),
        )
    elif catalog == "frame":
        changed = replace(
            dynamic_composite,
            frame_catalog=replace(dynamic_composite.frame_catalog, content_sha256="d" * 64),
        )
    else:
        changed = replace(
            dynamic_composite,
            geometry_catalog=replace(dynamic_composite.geometry_catalog, content_sha256="d" * 64),
        )

    assert not _planning_world_equivalent(dynamic_composite, changed, profile="collision-aware")


def test_live_revalidation_accepts_subthreshold_noise_and_uses_validated_dependency() -> None:
    from tests.unit.application.test_application_planning_provider_live import (
        _at_runtime_snapshot,
        _close_easy_vertical,
        _easy_vertical,
        _multi_entity_publication,
        _refresh_easy_planning,
        _wait_until,
    )

    async def scenario() -> None:
        vertical = _easy_vertical()
        capture = None
        revalidation = None
        try:
            _refresh_easy_planning(vertical)
            capture = await vertical["client"].capture(
                "robot",
                "arm",
                ee="ee",
                geometry=True,
                timeout=0.5,
            )
            changed = _at_runtime_snapshot(
                _multi_entity_publication(
                    plan_digest=vertical["plan"].digest,
                    sequence=vertical["raw"].snapshot().sequence + 1,
                    moving_x=_OBSERVED_STATIONARY_JOINT_NOISE_RAD,
                ),
                vertical["runtime"].snapshot,
            )
            vertical["raw"].publish(changed)
            _wait_until(
                lambda: vertical["provider"].capture_composite().scene_state.sequence == changed.sequence,
                timeout=1.0,
            )

            revalidation = await capture._lease.revalidate(
                expected_motion_entities=("robots.arm",),
                timeout=0.5,
            )

            assert capture.view.planning.dependency != revalidation.validated_at.dependency
            assert revalidation.result.dependency == revalidation.validated_at.dependency
        finally:
            if revalidation is not None:
                await revalidation.close()
            if capture is not None:
                await capture.close()
            await _close_easy_vertical(vertical)

    asyncio.run(scenario())


def test_transform_change_updates_global_and_only_its_entity_scope(
    large_composite: _LargeComposite,
) -> None:
    scopes, baseline = _world_dependency(large_composite, profile="collision-aware")
    target_geometry_id = large_composite.geometry_catalog.entries[0].geometry_id
    changed_transforms = tuple(
        replace(transform, world_pose=_pose("world", 0.125))
        if transform.geometry_id == target_geometry_id
        else transform
        for transform in large_composite.geometry_transforms.transforms
    )
    changed_snapshot = replace(
        large_composite.geometry_transforms,
        sim_tick=1,
        sim_time_s=1.0 / 60.0,
        sequence=2,
        captured_monotonic_ns=2,
        world_revision=2,
        transform_revision=2,
        transforms=changed_transforms,
    )
    changed_composite = replace(large_composite, geometry_transforms=changed_snapshot)

    changed_scopes, changed = _world_dependency(changed_composite, profile="collision-aware")
    baseline_by_scope = dict(baseline.scoped_revisions)
    changed_by_scope = dict(changed.scoped_revisions)

    assert changed_scopes == scopes
    assert changed.collision_revision != baseline.collision_revision
    assert changed_by_scope["entity:objects.alpha"] != baseline_by_scope["entity:objects.alpha"]
    assert changed_by_scope["entity:objects.beta"] == baseline_by_scope["entity:objects.beta"]


def test_generic_portable_digest_node_limit_remains_enforced() -> None:
    with pytest.raises(PortableValueError) as caught:
        content_digest(tuple(range(100_000)))

    assert caught.value.code == "PORTABLE_VALUE_NODE_LIMIT_EXCEEDED"
    assert caught.value.message == "portable values may contain at most 100000 nodes"


def test_target_catalog_digest_streams_above_the_generic_portable_node_limit() -> None:
    targets = _control_targets(_PORTABLE_LIMIT_TARGET_COUNT)

    with pytest.raises(PortableValueError) as caught:
        content_digest({"schema": "fastsim-control-target-catalog/1", "targets": targets})

    assert caught.value.code == "PORTABLE_VALUE_NODE_LIMIT_EXCEEDED"
    first = _target_catalog_digest(targets)
    assert _target_catalog_digest(targets) == first
    changed = (*targets[:-1], replace(targets[-1], max_command_rate_hz=120.0))
    assert _target_catalog_digest(changed) != first


def test_scoped_geometry_digest_supports_the_public_100000_entry_limit() -> None:
    geometry_ids = tuple(f"geometry.{index:06d}" for index in range(100_000))
    query = GeometryQuery()

    first = _scoped_digest("geometry", _CATALOG_DIGEST, query, geometry_ids)

    assert _scoped_digest("geometry", _CATALOG_DIGEST, query, geometry_ids) == first
    changed_ids = (*geometry_ids[:-1], "geometry.changed")
    assert _scoped_digest("geometry", _CATALOG_DIGEST, query, changed_ids) != first
    changed_query = GeometryQuery(purposes=(GeometryPurpose.COLLISION,))
    assert _scoped_digest("geometry", _CATALOG_DIGEST, changed_query, geometry_ids) != first


def test_scoped_geometry_digest_scales_linearly_from_4247_to_40000_ids() -> None:
    query = GeometryQuery()
    small_ids = tuple(f"geometry.{index:05d}" for index in range(4_247))
    large_ids = tuple(f"geometry.{index:05d}" for index in range(40_000))
    small_seconds = _median_process_seconds(lambda: _scoped_digest("geometry", _CATALOG_DIGEST, query, small_ids))
    large_seconds = _median_process_seconds(lambda: _scoped_digest("geometry", _CATALOG_DIGEST, query, large_ids))

    input_ratio = len(large_ids) / len(small_ids)
    observed_ratio = large_seconds / small_seconds
    assert observed_ratio <= input_ratio * 2.0, (
        f"scoped digest grew {observed_ratio:.2f}x for a {input_ratio:.2f}x input increase "
        f"({small_seconds:.6f}s -> {large_seconds:.6f}s)"
    )


def test_target_catalog_digest_is_cached_across_capture_and_revalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.application.test_application_planning_provider_live import (
        _close_easy_vertical,
        _easy_vertical,
        _refresh_easy_planning,
    )

    import fastsim.application._planning_capture as capture_module

    original = capture_module._target_catalog_digest
    calls = 0

    def counted(targets: tuple[ControlTargetDescriptor, ...]) -> str:
        nonlocal calls
        calls += 1
        return original(targets)

    monkeypatch.setattr(capture_module, "_target_catalog_digest", counted)

    async def scenario() -> None:
        vertical = _easy_vertical()
        capture = None
        revalidation = None
        try:
            calls_after_grant_construction = calls
            assert calls_after_grant_construction > 0
            _refresh_easy_planning(vertical)
            capture = await vertical["client"].capture(
                "robot",
                "arm",
                ee="ee",
                geometry=True,
                timeout=0.5,
            )
            revalidation = await capture._lease.revalidate(
                expected_motion_entities=("robots.arm",),
                timeout=0.5,
            )

            assert calls == calls_after_grant_construction
            assert revalidation.result.target_catalog_digest == original(capture.view.planning.targets)
        finally:
            if revalidation is not None:
                await revalidation.close()
            if capture is not None:
                await capture.close()
            await _close_easy_vertical(vertical)

    asyncio.run(scenario())
