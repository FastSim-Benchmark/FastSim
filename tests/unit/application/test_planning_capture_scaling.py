from __future__ import annotations

import asyncio
import gc
import math
import statistics
import threading
import time
from collections import deque
from dataclasses import dataclass, replace
from types import MappingProxyType, SimpleNamespace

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
    _LINEAR_POSITION_TOLERANCE_M,
    _planning_world_equivalent,
    _shared_physical_dependency,
    _target_catalog_digest,
    _world_dependency,
)
from fastsim.application._planning_provider import (
    ApplicationPlanningReadProvider,
    _dynamic_store_from_mapped,
    _MappedPlanningComposite,
    _MappedSubscription,
    _PatchedPlanningComposite,
    _PersistentRecordMap,
    _scoped_digest,
)
from fastsim.integrations.unirobosim._planning_raw import (
    _RawPlanningAttachmentPatch,
    _RawPlanningChangedUpdate,
    _RawPlanningStatePatch,
    _RawPlanningUpdateEnvelope,
)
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


def test_subthreshold_pose_joint_frame_and_geometry_noise_is_equivalent(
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
            (12.0, 0.0, 0.0),
            (0.0, 0.0, -8.0),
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
            -7.0,
            5.0,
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
        "revolute_position",
        "prismatic_position",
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


def test_velocity_only_solver_corrections_do_not_invalidate_static_planning_world(
    dynamic_composite: _LargeComposite,
) -> None:
    scene = dynamic_composite.scene_state
    alpha = replace(
        scene.entity_states[0],
        twist=Twist("world", (12.0, -13.0, 14.0), (-8.0, 9.0, -10.0)),
    )
    articulation = replace(
        scene.articulation_states[0],
        velocities=(-7.0, 5.0),
    )
    changed = replace(
        dynamic_composite,
        scene_state=replace(
            scene,
            entity_states=(alpha, *scene.entity_states[1:]),
            articulation_states=(articulation,),
        ),
    )

    assert _planning_world_equivalent(dynamic_composite, changed, profile="static")
    assert _planning_world_equivalent(dynamic_composite, changed, profile="collision-aware")
    assert _world_dependency(dynamic_composite, profile="collision-aware") != _world_dependency(
        changed,
        profile="collision-aware",
    )


def test_measured_physx_settling_envelope_does_not_make_capture_stale(
    dynamic_composite: _LargeComposite,
) -> None:
    """Regression for G2/scene005 idle settling observed during cuRobo solve."""

    scene = dynamic_composite.scene_state
    alpha = replace(
        scene.entity_states[0],
        pose=_pose("world", 0.0001328),
        # PhysX constraint velocity can disagree with integrated pose motion.
        twist=Twist("world", (0.00264, -0.01322, 0.0), (0.0, 0.0, 0.0)),
    )
    articulation = replace(
        scene.articulation_states[0],
        positions=(0.0009, 0.0001356),
        velocities=(-0.002, 0.001),
    )
    frames = (
        replace(dynamic_composite.frame_transforms[0], target_T_source=_pose("world", 0.0001328)),
        *dynamic_composite.frame_transforms[1:],
    )
    transforms = tuple(
        replace(item, world_pose=_pose("world", 0.0001328)) if index < 38 else item
        for index, item in enumerate(dynamic_composite.geometry_transforms.transforms)
    )
    changed = replace(
        dynamic_composite,
        scene_state=replace(
            scene,
            entity_states=(alpha, *scene.entity_states[1:]),
            articulation_states=(articulation,),
        ),
        frame_transforms=frames,
        geometry_transforms=replace(dynamic_composite.geometry_transforms, transforms=transforms),
    )

    assert _planning_world_equivalent(dynamic_composite, changed, profile="collision-aware")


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


def test_capture_dependency_is_hashed_once_per_publication_and_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.application.test_application_planning_provider_live import (
        _close_easy_vertical,
        _easy_vertical,
        _refresh_easy_planning,
    )

    import fastsim.application._planning_capture as capture_module

    original = capture_module._world_dependency
    calls = 0

    def counted(composite, *, profile: str):
        nonlocal calls
        calls += 1
        return original(composite, profile=profile)

    monkeypatch.setattr(capture_module, "_world_dependency", counted)

    async def scenario() -> None:
        vertical = _easy_vertical()
        captures = []
        try:
            _refresh_easy_planning(vertical)
            first = await vertical["client"].capture(
                "robot",
                "arm",
                geometry=True,
                timeout=0.5,
            )
            captures.append(first)
            second = await vertical["client"].capture(
                "robot",
                "arm",
                geometry=True,
                timeout=0.5,
            )
            captures.append(second)

            assert calls == 1
            assert second.view.planning.dependency is first.view.planning.dependency
            assert second.view.planning.publication is first.view.planning.publication

            static_first = await vertical["client"].capture(
                "robot",
                "arm",
                geometry=False,
                timeout=0.5,
            )
            captures.append(static_first)
            static_second = await vertical["client"].capture(
                "robot",
                "arm",
                geometry=False,
                timeout=0.5,
            )
            captures.append(static_second)

            assert calls == 2
            assert static_second.view.planning.dependency is static_first.view.planning.dependency
            assert static_second.view.planning.publication is static_first.view.planning.publication

            _refresh_easy_planning(vertical)
            next_publication = await vertical["client"].capture(
                "robot",
                "arm",
                geometry=True,
                timeout=0.5,
            )
            captures.append(next_publication)

            assert calls == 3
            assert next_publication.view.planning.dependency is not first.view.planning.dependency
            assert next_publication.view.planning.publication is not first.view.planning.publication
        finally:
            for capture in reversed(captures):
                await capture.close()
            await _close_easy_vertical(vertical)

    asyncio.run(scenario())


def test_revalidation_skips_world_comparison_for_same_composite_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.application.test_application_planning_provider_live import (
        _close_easy_vertical,
        _easy_vertical,
        _refresh_easy_planning,
    )

    import fastsim.application._planning_capture as capture_module

    calls = 0

    def counted(*args, **kwargs) -> bool:
        del args, kwargs
        nonlocal calls
        calls += 1
        return True

    monkeypatch.setattr(capture_module, "_planning_world_equivalent", counted)

    async def scenario() -> None:
        vertical = _easy_vertical()
        capture = None
        revalidation = None
        try:
            _refresh_easy_planning(vertical)
            capture = await vertical["client"].capture(
                "robot",
                "arm",
                geometry=True,
                timeout=0.5,
            )
            revalidation = await capture._lease.revalidate(timeout=0.5)

            assert calls == 0
            assert revalidation.validated_at.dependency is capture.view.planning.dependency
        finally:
            if revalidation is not None:
                await revalidation.close()
            if capture is not None:
                await capture.close()
            await _close_easy_vertical(vertical)

    asyncio.run(scenario())


def test_revalidation_compares_different_but_equivalent_composites(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.application.test_application_planning_provider_live import (
        _close_easy_vertical,
        _easy_vertical,
        _refresh_easy_planning,
    )

    import fastsim.application._planning_capture as capture_module

    original = capture_module._planning_world_equivalent
    calls = 0

    def counted(*args, **kwargs) -> bool:
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(capture_module, "_planning_world_equivalent", counted)

    async def scenario() -> None:
        vertical = _easy_vertical()
        capture = None
        revalidation = None
        try:
            _refresh_easy_planning(vertical)
            capture = await vertical["client"].capture(
                "robot",
                "arm",
                geometry=True,
                timeout=0.5,
            )
            captured_composite = capture._lease._composite
            _refresh_easy_planning(vertical)
            assert vertical["provider"].capture_composite() is not captured_composite

            revalidation = await capture._lease.revalidate(timeout=0.5)

            assert calls == 1
            assert revalidation.result.dependency == capture.view.planning.dependency
        finally:
            if revalidation is not None:
                await revalidation.close()
            if capture is not None:
                await capture.close()
            await _close_easy_vertical(vertical)

    asyncio.run(scenario())


def test_same_composite_revalidation_proof_is_cached_by_expected_motion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.application.test_application_planning_provider_live import (
        _close_easy_vertical,
        _easy_vertical,
        _refresh_easy_planning,
    )

    import fastsim.application._planning_capture as capture_module

    original = capture_module._canonical_digest
    calls = 0

    def counted(value: object) -> str:
        nonlocal calls
        calls += 1
        return original(value)

    monkeypatch.setattr(capture_module, "_canonical_digest", counted)

    async def scenario() -> None:
        vertical = _easy_vertical()
        capture = None
        revalidations = []
        try:
            _refresh_easy_planning(vertical)
            capture = await vertical["client"].capture(
                "robot",
                "arm",
                geometry=True,
                timeout=0.5,
            )
            calls_after_capture = calls

            first = await capture._lease.revalidate(timeout=0.5)
            revalidations.append(first)
            calls_after_first = calls
            second = await capture._lease.revalidate(timeout=0.5)
            revalidations.append(second)

            assert calls_after_first == calls_after_capture + 1
            assert calls == calls_after_first
            assert first.validated_at is capture.view.planning
            assert second.validated_at is capture.view.planning
            assert second.result.revalidation_digest == first.result.revalidation_digest

            motion_first = await capture._lease.revalidate(
                expected_motion_entities=("robots.arm",),
                timeout=0.5,
            )
            revalidations.append(motion_first)
            calls_after_motion = calls
            motion_second = await capture._lease.revalidate(
                expected_motion_entities=("robots.arm",),
                timeout=0.5,
            )
            revalidations.append(motion_second)

            assert calls_after_motion == calls_after_first + 1
            assert calls == calls_after_motion
            assert motion_second.result.revalidation_digest == motion_first.result.revalidation_digest
            assert motion_first.result.revalidation_digest != first.result.revalidation_digest
        finally:
            for revalidation in reversed(revalidations):
                await revalidation.close()
            if capture is not None:
                await capture.close()
            await _close_easy_vertical(vertical)

    asyncio.run(scenario())


def _changed_consumer_base(large: _LargeComposite) -> _MappedPlanningComposite:
    frame_world_poses = MappingProxyType(
        {
            "frame.alpha": _pose("world"),
            "frame.beta": _pose("world"),
            "world": _pose("world"),
        }
    )
    return _MappedPlanningComposite(
        large.provider_id,
        large.world_id,
        large.environment_index,
        large.scene_catalog,
        large.scene_state,
        large.frame_catalog,
        large.frame_transforms,
        large.geometry_catalog,
        large.geometry_transforms,
        "world",
        frame_world_poses,
        _CATALOG_DIGEST,
        MappingProxyType(
            {
                "objects.alpha": "objects.alpha",
                "objects.beta": "objects.beta",
            }
        ),
        frozenset(("objects.alpha", "objects.beta")),
        MappingProxyType({item.geometry_id: item for item in large.geometry_catalog.entries}),
        MappingProxyType({item.geometry_id: item for item in large.geometry_transforms.transforms}),
        (),
    )


def _changed_consumer_shell(base: _MappedPlanningComposite) -> ApplicationPlanningReadProvider:
    provider = object.__new__(ApplicationPlanningReadProvider)
    provider._plan = SimpleNamespace(digest=_PLAN_DIGEST)
    provider._planning_frame_intents = MappingProxyType({})
    provider._raw = SimpleNamespace(generation=1, run_id=_RUN_ID, plan_digest=_PLAN_DIGEST)
    provider._capture_update = None
    provider._batch_lock = threading.Lock()
    provider._condition = threading.Condition()
    provider._current = base
    provider._dynamic = _dynamic_store_from_mapped(base)
    provider._history = deque((base,), maxlen=128)
    provider._failure = None
    provider._subscriptions = set()
    provider._resources = set()
    provider._closed = False
    provider._geometry_batch_cache = {}
    provider._geometry_batch_cache_handle_count = 0
    provider._geometry_batch_contents = set()
    provider._geometry_batch_selections = {}
    provider._geometry_query_entities = {}
    provider._validated_resource_bindings = set()
    return provider


def _changed_envelope(*, sequence: int = 2, world_revision: int = 2, transform_revision: int = 2):
    return _RawPlanningUpdateEnvelope(
        _RUN_ID,
        _PLAN_DIGEST,
        "provider.test",
        "world.test",
        0,
        1,
        sequence - 1,
        (sequence - 1) / 60.0,
        1,
        sequence,
        1,
        world_revision,
        1,
        1,
        _CATALOG_DIGEST,
        _CATALOG_DIGEST,
        1,
        1,
        1,
        transform_revision,
        1,
        1,
    )


def _changed_geometry_update(base: _MappedPlanningComposite, count: int):
    raw_transforms = tuple(
        SimpleNamespace(
            geometry_id=item.geometry_id,
            world_pose=SimpleNamespace(
                frame_id="world",
                position_m=(float(index + 1), 0.0, 0.0),
                orientation_xyzw=(0.0, 0.0, 0.0, 1.0),
            ),
        )
        for index, item in enumerate(base.geometry_transforms.transforms[:count])
    )
    state_patch = _RawPlanningStatePatch(geometry_transforms=raw_transforms)
    return _RawPlanningChangedUpdate(
        _changed_envelope(),
        "state_patch",
        state_patch=state_patch,
        native_change_only=True,
    )


@pytest.mark.parametrize("changed_count", (1, 10, 100, _LARGE_GEOMETRY_COUNT))
def test_changed_only_4247_maps_and_publishes_exactly_k_records(
    large_composite: _LargeComposite,
    monkeypatch: pytest.MonkeyPatch,
    changed_count: int,
) -> None:
    import fastsim.application._planning_provider as provider_module

    base = _changed_consumer_base(large_composite)
    provider = _changed_consumer_shell(base)
    base_dynamic = provider._dynamic
    assert base_dynamic is not None
    update = _changed_geometry_update(base, changed_count)
    pose_calls = 0
    materialize_calls = 0
    original_pose = provider_module._map_pose
    original_materialize = provider_module._PersistentRecordVector.materialize

    def counted_pose(*args, **kwargs):
        nonlocal pose_calls
        pose_calls += 1
        return original_pose(*args, **kwargs)

    def counted_materialize(*args, **kwargs):
        nonlocal materialize_calls
        materialize_calls += 1
        return original_materialize(*args, **kwargs)

    monkeypatch.setattr(provider_module, "_map_pose", counted_pose)
    monkeypatch.setattr(provider_module._PersistentRecordVector, "materialize", counted_materialize)

    mapped = provider._consume_changed_update(update, base)

    assert type(mapped) is _PatchedPlanningComposite
    assert pose_calls == changed_count
    assert materialize_calls == 0
    assert mapped.change_set.geometry_delta is not None
    assert mapped.physical_revision_token is not base.physical_revision_token
    assert len(mapped.change_set.geometry_delta.transforms) == changed_count
    assert mapped._dynamic.geometry_transforms.records.root is not base_dynamic.geometry_transforms.records.root
    if changed_count < _LARGE_GEOMETRY_COUNT:
        assert (
            mapped._dynamic.geometry_transforms.records.root[-1]
            is base_dynamic.geometry_transforms.records.root[-1]
        )

    full = mapped.geometry_transforms
    assert len(full.transforms) == _LARGE_GEOMETRY_COUNT
    assert materialize_calls == 1
    assert mapped.geometry_transforms is full
    assert materialize_calls == 1
    for index, transform in enumerate(full.transforms):
        expected_x = float(index + 1) if index < changed_count else 0.0
        assert transform.world_pose.xyz_m == (expected_x, 0.0, 0.0)


def test_changed_only_unchanged_tick_shares_records_without_pose_or_flatten(
    large_composite: _LargeComposite,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fastsim.application._planning_provider as provider_module

    base = _changed_consumer_base(large_composite)
    provider = _changed_consumer_shell(base)
    baseline_dependency = _shared_physical_dependency(
        base.physical_revision_token,
        base,
        "collision-aware",
    )
    base_dynamic = provider._dynamic
    assert base_dynamic is not None
    pose_calls = 0
    materialize_calls = 0
    original_pose = provider_module._map_pose
    original_materialize = provider_module._PersistentRecordVector.materialize

    def counted_pose(*args, **kwargs):
        nonlocal pose_calls
        pose_calls += 1
        return original_pose(*args, **kwargs)

    def counted_materialize(*args, **kwargs):
        nonlocal materialize_calls
        materialize_calls += 1
        return original_materialize(*args, **kwargs)

    monkeypatch.setattr(provider_module, "_map_pose", counted_pose)
    monkeypatch.setattr(provider_module._PersistentRecordVector, "materialize", counted_materialize)
    update = _RawPlanningChangedUpdate(
        _changed_envelope(),
        "unchanged",
        native_change_only=True,
    )

    mapped = provider._consume_changed_update(update, base)

    assert type(mapped) is _PatchedPlanningComposite
    assert pose_calls == 0
    assert materialize_calls == 0
    assert mapped._dynamic is base_dynamic
    assert mapped.physical_revision_token is base.physical_revision_token
    assert mapped.change_set == provider_module._MappedChangeSet(None, None, None)
    assert mapped.sequence == 2
    assert mapped.transform_revision == 2
    assert _planning_world_equivalent(base, mapped, profile="collision-aware")
    assert (
        _shared_physical_dependency(
            mapped.physical_revision_token,
            mapped,
            "collision-aware",
        )
        is baseline_dependency
    )
    assert materialize_calls == 0


def test_changed_only_k_dependency_is_shared_and_updates_only_affected_scope(
    large_composite: _LargeComposite,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fastsim.application._planning_capture as capture_module
    import fastsim.application._planning_provider as provider_module

    base = _changed_consumer_base(large_composite)
    provider = _changed_consumer_shell(base)
    baseline = _shared_physical_dependency(
        base.physical_revision_token,
        base,
        "collision-aware",
    )
    mapped = provider._consume_changed_update(_changed_geometry_update(base, 1), base)
    assert type(mapped) is _PatchedPlanningComposite

    materialize_calls = 0
    incremental_calls = 0
    original_materialize = provider_module._PersistentRecordVector.materialize
    original_incremental = capture_module._incremental_physical_dependency

    def counted_materialize(*args, **kwargs):
        nonlocal materialize_calls
        materialize_calls += 1
        return original_materialize(*args, **kwargs)

    def counted_incremental(*args, **kwargs):
        nonlocal incremental_calls
        incremental_calls += 1
        time.sleep(0.01)
        return original_incremental(*args, **kwargs)

    def reject_full_dependency(*_args, **_kwargs):
        raise AssertionError("K-only dependency must not rebuild the N-record world")

    monkeypatch.setattr(provider_module._PersistentRecordVector, "materialize", counted_materialize)
    monkeypatch.setattr(capture_module, "_incremental_physical_dependency", counted_incremental)
    monkeypatch.setattr(capture_module, "_world_dependency", reject_full_dependency)

    results = []
    failures = []

    def build() -> None:
        try:
            results.append(
                _shared_physical_dependency(
                    mapped.physical_revision_token,
                    mapped,
                    "collision-aware",
                )
            )
        except BaseException as error:
            failures.append(error)

    threads = (threading.Thread(target=build), threading.Thread(target=build))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(1.0)

    assert not failures
    assert len(results) == 2
    assert results[0] is results[1]
    assert incremental_calls == 1
    assert materialize_calls == 0
    assert results[0].dependency.scene_revision == baseline.dependency.scene_revision
    assert results[0].dependency.collision_revision != baseline.dependency.collision_revision
    before_scopes = dict(baseline.dependency.scoped_revisions)
    after_scopes = dict(results[0].dependency.scoped_revisions)
    assert after_scopes["entity:objects.alpha"] != before_scopes["entity:objects.alpha"]
    assert after_scopes["entity:objects.beta"] == before_scopes["entity:objects.beta"]


def test_changed_only_same_sequence_peek_returns_same_composite(large_composite: _LargeComposite) -> None:
    base = _changed_consumer_base(large_composite)
    provider = _changed_consumer_shell(base)
    update = _RawPlanningChangedUpdate(
        _changed_envelope(sequence=1, world_revision=1, transform_revision=1),
        "unchanged",
        native_change_only=True,
    )

    assert provider._consume_changed_update(update, base) is base


def test_changed_only_geometry_subscription_delivers_k_without_full_diff(
    large_composite: _LargeComposite,
) -> None:
    base = _changed_consumer_base(large_composite)
    provider = _changed_consumer_shell(base)

    def reject_full_diff(*_args):
        raise AssertionError("changed-only subscription must not invoke the full N-record diff")

    subscription = _MappedSubscription(
        service="geometry",
        capacity=4,
        initial=base,
        make_delta=reject_full_diff,
        discard=lambda _subscription: None,
        use_direct_change=True,
    )
    provider._subscriptions.add(subscription)

    mapped = provider._consume_changed_update(_changed_geometry_update(base, 10), base)
    delta = subscription._get(0.1)

    assert type(mapped) is _PatchedPlanningComposite
    assert delta is mapped.change_set.geometry_delta
    assert len(delta.transforms) == 10
    assert mapped._geometry_transforms_cache is None


def test_changed_only_continuity_and_unknown_id_fail_atomically(
    large_composite: _LargeComposite,
) -> None:
    base = _changed_consumer_base(large_composite)
    provider = _changed_consumer_shell(base)
    base_dynamic = provider._dynamic
    original = _changed_geometry_update(base, 1)
    broken_continuity = replace(
        original,
        envelope=replace(original.envelope, base_sequence=7),
    )

    with pytest.raises(RuntimeError, match="continuity"):
        provider._consume_changed_update(broken_continuity, base)
    assert provider._current is base
    assert provider._dynamic is base_dynamic

    unknown = _changed_geometry_update(base, 1)
    unknown.state_patch.geometry_transforms[0].geometry_id = "geometry.unknown"
    with pytest.raises(RuntimeError, match="unknown static identity"):
        provider._consume_changed_update(unknown, base)
    assert provider._current is base
    assert provider._dynamic is base_dynamic


def test_changed_only_attachment_add_remove_matches_exact_full_state(
    large_composite: _LargeComposite,
) -> None:
    base = _changed_consumer_base(large_composite)
    provider = _changed_consumer_shell(base)
    geometry_id = next(
        item.geometry_id for item in base.geometry_catalog.entries if item.entity_id == "objects.beta"
    )
    raw_attachment = SimpleNamespace(
        attachment_id="attachment.alpha-beta",
        parent_entity_id="objects.alpha",
        child_entity_id="objects.beta",
        parent_frame_id="frame.alpha",
        child_frame_id="frame.beta",
        parent_T_child=SimpleNamespace(
            position_m=(0.0, 0.0, 0.0),
            orientation_xyzw=(0.0, 0.0, 0.0, 1.0),
        ),
        geometry_ids=(geometry_id,),
        parent_link_id=None,
        child_link_id=None,
    )
    add = _RawPlanningChangedUpdate(
        replace(_changed_envelope(transform_revision=1), attachment_revision=2),
        "attachment_patch",
        attachment_patch=_RawPlanningAttachmentPatch(upserted=(raw_attachment,)),
        native_change_only=True,
    )

    added = provider._consume_changed_update(add, base)

    assert type(added) is _PatchedPlanningComposite
    assert added._scene_state_cache is None
    assert added._geometry_transforms_cache is None
    assert added.change_set.scene_delta is not None
    assert added.change_set.geometry_delta is not None
    assert tuple(item.attachment_id for item in added.scene_state.attachments) == (
        "attachment.alpha-beta",
    )
    assert tuple(item.attachment_id for item in added.geometry_transforms.attachments) == (
        "attachment.alpha-beta",
    )

    remove_envelope = replace(
        add.envelope,
        sim_tick=2,
        sim_time_s=2.0 / 60.0,
        base_sequence=2,
        sequence=3,
        previous_world_revision=2,
        world_revision=3,
        previous_attachment_revision=2,
        attachment_revision=3,
    )
    remove = _RawPlanningChangedUpdate(
        remove_envelope,
        "attachment_patch",
        attachment_patch=_RawPlanningAttachmentPatch(removed_ids=("attachment.alpha-beta",)),
        native_change_only=True,
    )

    removed = provider._consume_changed_update(remove, added)

    assert type(removed) is _PatchedPlanningComposite
    assert removed.scene_state.attachments == ()
    assert removed.geometry_transforms.attachments == ()


def test_changed_only_mixed_attachment_and_state_is_atomic_without_full_diff(
    large_composite: _LargeComposite,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fastsim.application._planning_provider as provider_module

    base = _changed_consumer_base(large_composite)
    provider = _changed_consumer_shell(base)
    baseline_dependency = _shared_physical_dependency(
        base.physical_revision_token,
        base,
        "collision-aware",
    )
    geometry_id = next(
        item.geometry_id for item in base.geometry_catalog.entries if item.entity_id == "objects.beta"
    )
    raw_attachment = SimpleNamespace(
        attachment_id="attachment.alpha-beta",
        parent_entity_id="objects.alpha",
        child_entity_id="objects.beta",
        parent_frame_id="frame.alpha",
        child_frame_id="frame.beta",
        parent_T_child=SimpleNamespace(
            position_m=(0.0, 0.0, 0.0),
            orientation_xyzw=(0.0, 0.0, 0.0, 1.0),
        ),
        geometry_ids=(geometry_id,),
        parent_link_id=None,
        child_link_id=None,
    )
    raw_entity = SimpleNamespace(
        entity_id="objects.alpha",
        pose=SimpleNamespace(
            frame_id="world",
            position_m=(0.5, 0.0, 0.0),
            orientation_xyzw=(0.0, 0.0, 0.0, 1.0),
        ),
        twist=SimpleNamespace(
            frame_id="world",
            linear_m_s=(0.0, 0.0, 0.0),
            angular_rad_s=(0.0, 0.0, 0.0),
        ),
    )
    raw_transform = SimpleNamespace(
        geometry_id=geometry_id,
        world_pose=SimpleNamespace(
            frame_id="world",
            position_m=(0.75, 0.0, 0.0),
            orientation_xyzw=(0.0, 0.0, 0.0, 1.0),
        ),
    )
    update = _RawPlanningChangedUpdate(
        replace(_changed_envelope(), attachment_revision=2),
        "attachment_patch",
        state_patch=_RawPlanningStatePatch(
            entities=(raw_entity,),
            geometry_transforms=(raw_transform,),
        ),
        attachment_patch=_RawPlanningAttachmentPatch(upserted=(raw_attachment,)),
        native_change_only=True,
    )
    materialize_calls = 0
    original_materialize = provider_module._PersistentRecordVector.materialize

    def counted_materialize(*args, **kwargs):
        nonlocal materialize_calls
        materialize_calls += 1
        return original_materialize(*args, **kwargs)

    monkeypatch.setattr(provider_module._PersistentRecordVector, "materialize", counted_materialize)

    def reject_full_diff(*_args):
        raise AssertionError("mixed changed-only delivery must not diff the full publication")

    scene_subscription = _MappedSubscription(
        service="scene",
        capacity=4,
        initial=base,
        make_delta=reject_full_diff,
        discard=lambda _subscription: None,
        use_direct_change=True,
    )
    geometry_subscription = _MappedSubscription(
        service="geometry",
        capacity=4,
        initial=base,
        make_delta=reject_full_diff,
        discard=lambda _subscription: None,
        use_direct_change=True,
    )
    provider._subscriptions.update((scene_subscription, geometry_subscription))

    mapped = provider._consume_changed_update(update, base)

    assert type(mapped) is _PatchedPlanningComposite
    assert mapped.change_set.resync_services == frozenset(("geometry", "scene"))
    assert materialize_calls == 0
    scene_delta = scene_subscription._get(0.1)
    geometry_delta = geometry_subscription._get(0.1)
    assert scene_delta.resync_required is True
    assert geometry_delta.resync_required is True
    assert scene_subscription.closed is True
    assert geometry_subscription.closed is True
    assert materialize_calls == 0
    mixed_dependency = _shared_physical_dependency(
        mapped.physical_revision_token,
        mapped,
        "collision-aware",
    )
    assert mixed_dependency.dependency.scene_revision != baseline_dependency.dependency.scene_revision
    assert (
        mixed_dependency.dependency.collision_revision
        != baseline_dependency.dependency.collision_revision
    )
    assert materialize_calls == 0

    alpha_state = next(item for item in mapped.scene_state.entity_states if item.entity_id == "objects.alpha")
    changed_geometry = next(
        item for item in mapped.geometry_transforms.transforms if item.geometry_id == geometry_id
    )
    assert alpha_state.pose.xyz_m == (0.5, 0.0, 0.0)
    assert changed_geometry.world_pose.xyz_m == (0.75, 0.0, 0.0)
    assert tuple(item.attachment_id for item in mapped.scene_state.attachments) == (
        "attachment.alpha-beta",
    )
    assert tuple(item.attachment_id for item in mapped.geometry_transforms.attachments) == (
        "attachment.alpha-beta",
    )


@pytest.mark.parametrize("attachment_count", (0, 100, 10_000))
def test_persistent_attachment_map_updates_one_record_without_mutating_base(
    attachment_count: int,
) -> None:
    records = tuple(
        SimpleNamespace(attachment_id=f"attachment.{index:05d}", value=index)
        for index in range(attachment_count)
    )
    base = _PersistentRecordMap.from_records(records, "attachment_id")
    changed_index = attachment_count // 2 if attachment_count else 0
    changed = SimpleNamespace(
        attachment_id=f"attachment.{changed_index:05d}",
        value=-1,
    )

    updated = base.patch((changed,), ())

    assert updated.size == (attachment_count or 1)
    assert updated.get(changed.attachment_id) is changed
    if attachment_count:
        assert base.get(changed.attachment_id) is records[changed_index]
    else:
        assert base.get(changed.attachment_id) is None
