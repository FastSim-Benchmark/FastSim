from __future__ import annotations

import gc
import statistics
import time
from collections.abc import Callable
from dataclasses import dataclass

from fastsim.api.frames import FrameCatalogSnapshot, FrameDescriptor, FrameKind
from fastsim.api.geometry import (
    CollisionFilterMetadata,
    GeometryCatalogEntry,
    GeometryCatalogSnapshot,
    GeometryMotionClass,
    GeometryPurpose,
    GeometryRepresentation,
    GeometryTransform,
    GeometryTransformSnapshot,
    InlineBox,
    validate_geometry_projection,
)
from fastsim.api.scene import (
    SIMULATOR_EFFECTIVE_COMPONENT_IDENTITY,
    SIMULATOR_EFFECTIVE_COMPONENT_VERSION,
    SIMULATOR_EFFECTIVE_ENTITY_ID,
    SIMULATOR_EFFECTIVE_ENTITY_KIND,
    EntityDescriptor,
    EntityState,
    LinkDescriptor,
    Pose,
    SceneCatalogSnapshot,
    SceneStateSnapshot,
    Twist,
)

_RUN_ID = "run-scaling"
_PLAN_DIGEST = "a" * 64
_CATALOG_DIGEST = "b" * 64
_SMALL_GEOMETRY_COUNT = 4_247
_LARGE_GEOMETRY_COUNT = 40_000
_SMALL_LINK_COUNT = 512
_LARGE_LINK_COUNT = 4_096


@dataclass(frozen=True, slots=True)
class _Projection:
    scene_catalog: SceneCatalogSnapshot
    scene_state: SceneStateSnapshot
    frame_catalog: FrameCatalogSnapshot
    geometry_catalog: GeometryCatalogSnapshot
    geometry_transforms: GeometryTransformSnapshot


def _pose(frame_id: str) -> Pose:
    return Pose(frame_id, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))


def _system_projection(geometry_count: int) -> _Projection:
    base_frame_id = "frame.simulator_effective"
    geometry_ids = tuple(f"geometry.system.{index:05d}" for index in range(geometry_count))
    entity = EntityDescriptor(
        entity_id=SIMULATOR_EFFECTIVE_ENTITY_ID,
        authored_name="__simulator_effective__",
        kind=SIMULATOR_EFFECTIVE_ENTITY_KIND,
        enabled=True,
        component_identity=SIMULATOR_EFFECTIVE_COMPONENT_IDENTITY,
        component_version=SIMULATOR_EFFECTIVE_COMPONENT_VERSION,
        frame_ids=(base_frame_id,),
        geometry_ids=geometry_ids,
    )
    scene_catalog = SceneCatalogSnapshot(
        _RUN_ID,
        _PLAN_DIGEST,
        1,
        1,
        _CATALOG_DIGEST,
        (entity,),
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
            EntityState(
                SIMULATOR_EFFECTIVE_ENTITY_ID,
                _pose("world"),
                Twist("world", (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)),
            ),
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
            FrameDescriptor(
                base_frame_id,
                FrameKind.BASE,
                "world",
                owner_entity_id=SIMULATOR_EFFECTIVE_ENTITY_ID,
            ),
            FrameDescriptor("world", FrameKind.WORLD, None),
        ),
    )
    local_pose = _pose(base_frame_id)
    collision_filter = CollisionFilterMetadata("environment", ("environment",))
    inline = InlineBox((0.1, 0.1, 0.1))
    entries = tuple(
        GeometryCatalogEntry(
            geometry_id=geometry_id,
            entity_id=SIMULATOR_EFFECTIVE_ENTITY_ID,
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
        for geometry_id in geometry_ids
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
        tuple(GeometryTransform(geometry_id, _pose("world")) for geometry_id in geometry_ids),
        (),
    )
    return _Projection(scene_catalog, scene_state, frame_catalog, geometry_catalog, geometry_transforms)


def _validate(projection: _Projection) -> None:
    validate_geometry_projection(
        projection.scene_catalog,
        projection.scene_state,
        projection.frame_catalog,
        projection.geometry_catalog,
        projection.geometry_transforms,
    )


def _catalog_inputs(link_count: int) -> tuple[EntityDescriptor, tuple[LinkDescriptor, ...]]:
    link_ids = tuple(f"link.{index:05d}" for index in range(link_count))
    frame_ids = tuple(f"frame.{index:05d}" for index in range(link_count))
    geometry_ids = tuple(f"geometry.{index:05d}" for index in range(link_count))
    entity = EntityDescriptor(
        "robot",
        "robot",
        "articulation",
        True,
        "robot://test/scaling",
        "1.0.0",
        link_ids,
        frame_ids,
        geometry_ids,
    )
    links = tuple(
        LinkDescriptor(
            link_ids[index],
            "robot",
            link_ids[index],
            frame_ids[index],
            None,
            (geometry_ids[index],),
        )
        for index in range(link_count)
    )
    return entity, links


def _construct_catalog(inputs: tuple[EntityDescriptor, tuple[LinkDescriptor, ...]]) -> None:
    entity, links = inputs
    SceneCatalogSnapshot(
        _RUN_ID,
        _PLAN_DIGEST,
        1,
        1,
        _CATALOG_DIGEST,
        (entity,),
        links,
        (),
    )


def _median_process_seconds(operation: Callable[[], None], *, repeats: int) -> float:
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


def test_geometry_projection_validation_scales_linearly_to_40000_records() -> None:
    small = _system_projection(_SMALL_GEOMETRY_COUNT)
    small_seconds = _median_process_seconds(lambda projection=small: _validate(projection), repeats=3)
    del small
    gc.collect()

    large = _system_projection(_LARGE_GEOMETRY_COUNT)
    large_seconds = _median_process_seconds(lambda: _validate(large), repeats=3)

    record_ratio = _LARGE_GEOMETRY_COUNT / _SMALL_GEOMETRY_COUNT
    observed_ratio = large_seconds / small_seconds
    assert observed_ratio <= record_ratio * 2.0, (
        f"geometry projection validation grew {observed_ratio:.2f}x for a {record_ratio:.2f}x input increase "
        f"({small_seconds:.6f}s -> {large_seconds:.6f}s)"
    )


def test_scene_catalog_owner_validation_scales_linearly_with_links() -> None:
    small = _catalog_inputs(_SMALL_LINK_COUNT)
    small_seconds = _median_process_seconds(lambda inputs=small: _construct_catalog(inputs), repeats=5)
    del small
    gc.collect()

    large = _catalog_inputs(_LARGE_LINK_COUNT)
    large_seconds = _median_process_seconds(lambda: _construct_catalog(large), repeats=5)

    record_ratio = _LARGE_LINK_COUNT / _SMALL_LINK_COUNT
    observed_ratio = large_seconds / small_seconds
    assert observed_ratio <= record_ratio * 2.0, (
        f"scene catalog validation grew {observed_ratio:.2f}x for a {record_ratio:.2f}x input increase "
        f"({small_seconds:.6f}s -> {large_seconds:.6f}s)"
    )
