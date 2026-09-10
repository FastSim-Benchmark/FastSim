from __future__ import annotations

import asyncio
import gc
import hashlib
import struct
import threading
import time
import weakref
from collections import deque
from dataclasses import replace

import pytest
from tests.unit.application.test_service_broker import (
    _chunk as _broker_chunk,
)
from tests.unit.application.test_service_broker import (
    _plan as _broker_plan,
)
from tests.unit.application.test_service_broker import (
    _plugin as _broker_plugin,
)
from tests.unit.application.test_service_broker import (
    _roots,
)

import fastsim.application._planning_provider as planning_provider_module
from fastsim.api.frames import FrameKind, FrameQuery, FrameQueryError, FrameQueryErrorCode
from fastsim.api.geometry import (
    GEOMETRY_RESOURCE_BATCH_READ_LIMIT_BYTES,
    GEOMETRY_RESOURCE_READ_LIMIT_BYTES,
    GeometryAxisConvention,
    GeometryContentProfile,
    GeometryDeltaKind,
    GeometryDType,
    GeometryLocatorScheme,
    GeometryQuery,
    GeometryRepresentation,
    GeometryResourceLeaseDescriptor,
    GeometryResourceReadRequest,
    GeometryResourceReadResult,
    GeometryStorageKind,
    MeshResourceSchema,
    SceneGeometryError,
    SceneGeometryErrorCode,
    ScopedResourceLocator,
    SignedGeometryAxis,
)
from fastsim.api.planning import PlanningSubmissionHandle
from fastsim.api.scene import (
    SIMULATOR_EFFECTIVE_ENTITY_ID,
    SceneDelta,
    SceneDeltaKind,
    SceneQuery,
    SceneQueryError,
    SceneQueryErrorCode,
)
from fastsim.application._planning_capture import _world_dependency
from fastsim.application._planning_provider import (
    _MappedSubscription,
    _ProviderStreamGeometryResource,
    create_planning_read_provider,
)
from fastsim.application.services import ServiceBroker
from fastsim.control import (
    CommandSpaceId,
    CommandSpaceRegistry,
    ControlAuthorityDriver,
    ControlChunkExecutor,
    ControlChunkExecutorOptions,
    ControlEventKind,
    ControllerDescriptor,
    ControllerId,
    ControllerRegistry,
    ControlProvenance,
    ControlService,
    PassthroughController,
    ResourceCapability,
    TerminalPolicy,
    default_passthrough_registry,
)
from fastsim.control._planning_submission import (
    consume_planning_submission,
    planning_submission_record_count,
    register_planning_submission,
    revoke_planning_submission,
)
from fastsim.control.errors import ControlValidationError
from fastsim.integrations.unirobosim._planning_raw import (
    _RawPlanningChangedUpdate,
    _RawPlanningResource,
    _RawPlanningResourceBatch,
    _RawPlanningResourceError,
    _RawPlanningResourceRequest,
    _RawPlanningResourceSpan,
    _RawPlanningSnapshot,
    _RawPlanningStatePatch,
    _RawPlanningSubscriptionClosedError,
    _RawPlanningUnavailableError,
    _RawPlanningUpdate,
    _RawPlanningUpdateEnvelope,
)
from fastsim.plan import content_digest, freeze
from fastsim.plugins import PluginBinding, PluginRuntimeContext
from fastsim.plugins.easy import (
    CaptureTarget,
    JointPath,
    PluginClient,
    PluginClientError,
    PluginControlStatus,
)
from fastsim.runtime import BackendTick, RuntimeKernel, RuntimeService

_RUN_ID = "run-1"
_PROVIDER_ID = "provider.test"
_WORLD_ID = "world.test"
_MESH_BYTES = struct.pack("<9f3I", 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0, 1, 2)

# These integration tests validate planning/control semantics rather than a sub-second
# latency SLA. Capture acquisition crosses asyncio.to_thread, so leave a bounded margin
# for suite-wide executor contention while retaining an independent outer watchdog.
_LIVE_CAPTURE_TIMEOUT_S = 2.0
_LIVE_CAPTURE_WATCHDOG_S = 3.0
_LIVE_SCENARIO_WATCHDOG_S = 8.0


def _with_entities(plan):
    entities = freeze(
        {
            "articulations.fridge": {
                "component": {"identity": "articulation://test/fridge", "version": "1.0.0"},
                "kind": "articulation",
                "semantics": {
                    "groups": {},
                    "joints": ["door_hinge"],
                    "links": ["body", "door"],
                    "planning_frames": {
                        "schema": "fastsim-planning-frames/2",
                        "entries": {
                            "handle": {
                                "kind": "reference",
                                "owner_link": "door",
                                "source": {"kind": "native_named", "name": "handle"},
                            }
                        },
                    },
                },
            },
            "objects.box": {
                "component": {"identity": "object://test/box", "version": "1.0.0"},
                "kind": "object",
                "semantics": {"groups": {}},
            },
            "robots.arm": {
                "component": {"identity": "robot://test/arm", "version": "1.0.0"},
                "kind": "robot",
                "semantics": {
                    "groups": {"arm": {}},
                    "joints": ["arm_joint"],
                    "links": ["base", "hand"],
                    "planning_frames": {
                        "schema": "fastsim-planning-frames/2",
                        "entries": {
                            "ee": {
                                "kind": "ee",
                                "owner_link": "hand",
                                "source": {"kind": "native_named", "name": "ee"},
                            }
                        },
                    },
                },
            },
        }
    )
    provisional = replace(plan, entities=entities)
    return replace(
        provisional,
        digest=content_digest(provisional.to_dict(include_digest=False, portable=True)),
    )


def _planning_plan(*, plugins=None, precedence=None):
    if plugins is None:
        plugins = {
            "reader": _broker_plugin(
                "plugin://example/planning-reader",
                services=["frame.query", "scene.geometry", "scene.query"],
            )
        }
    return _with_entities(_broker_plan(plugins, precedence=precedence))


def _pose(api, frame_id: str, x: float = 0.0):
    return api.PlanningPose(frame_id, (x, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))


def _multi_entity_publication(
    *,
    plan_digest: str,
    generation: int = 1,
    sequence: int = 1,
    moving_x: float = 0.0,
    attached: bool = True,
    isolated_collision: bool = False,
) -> _RawPlanningSnapshot:
    import unirobosim.api as api

    layout = api.PlanningGeometryResourceLayout(
        api.PlanningGeometryRepresentation.TRIANGLE_MESH,
        api.PlanningGeometryContentProfile.MESH_TRIANGLES_RAW_LE_V1,
        vertex_dtype=api.PlanningGeometryDType.FLOAT32,
        vertex_shape=(3, 3),
        index_dtype=api.PlanningGeometryDType.UINT32,
        index_shape=(1, 3),
    )
    entities = (
        api.PlanningEntityDescriptor(
            "articulations.fridge",
            "/articulations/fridge",
            api.PlanningEntityKind.ARTICULATION,
            True,
            "frame.fridge",
            ("link.fridge.body", "link.fridge.door"),
            (
                "frame.fridge",
                "frame.fridge.body",
                "frame.fridge.door",
                "frame.fridge.handle",
                "frame.fridge.hinge",
            ),
            ("geometry.fridge.door",),
            ("joint.fridge.hinge",),
        ),
        api.PlanningEntityDescriptor(
            "objects.box",
            "/objects/box",
            api.PlanningEntityKind.RIGID_OBJECT,
            True,
            "frame.box",
            (),
            ("frame.box",),
            ("geometry.box.mesh",),
        ),
        api.PlanningEntityDescriptor(
            "robots.arm",
            "/robots/arm",
            api.PlanningEntityKind.ROBOT,
            True,
            "frame.arm",
            ("link.arm.base", "link.arm.hand"),
            (
                "frame.arm",
                "frame.arm.base",
                "frame.arm.ee",
                "frame.arm.hand",
                "frame.arm.joint",
            ),
            ("geometry.arm.hand",),
            ("joint.arm",),
        ),
        api.PlanningEntityDescriptor(
            api.PLANNING_SYSTEM_ENTITY_ID,
            api.PLANNING_SYSTEM_ENTITY_PATH,
            api.PlanningEntityKind.OTHER,
            True,
            "frame.system",
            (),
            ("frame.system",),
            ("geometry.ground",),
        ),
    )
    links = (
        api.PlanningLinkDescriptor("link.arm.base", "robots.arm", "base", "frame.arm.base"),
        api.PlanningLinkDescriptor(
            "link.arm.hand",
            "robots.arm",
            "hand",
            "frame.arm.hand",
            "link.arm.base",
            ("geometry.arm.hand",),
        ),
        api.PlanningLinkDescriptor("link.fridge.body", "articulations.fridge", "body", "frame.fridge.body"),
        api.PlanningLinkDescriptor(
            "link.fridge.door",
            "articulations.fridge",
            "door",
            "frame.fridge.door",
            "link.fridge.body",
            ("geometry.fridge.door",),
        ),
    )
    joints = (
        api.PlanningJointDescriptor(
            "joint.arm",
            "robots.arm",
            "arm_joint",
            "link.arm.base",
            "link.arm.hand",
            api.PlanningJointType.REVOLUTE,
            "frame.arm.joint",
            (0.0, 0.0, 1.0),
            "rad",
            -2.0,
            2.0,
            2.0,
            20.0,
        ),
        api.PlanningJointDescriptor(
            "joint.fridge.hinge",
            "articulations.fridge",
            "door_hinge",
            "link.fridge.body",
            "link.fridge.door",
            api.PlanningJointType.REVOLUTE,
            "frame.fridge.hinge",
            (0.0, 0.0, 1.0),
            "rad",
            0.0,
            2.0,
            1.0,
            10.0,
        ),
    )
    frames = (
        api.PlanningFrameDescriptor("frame.arm", api.PlanningFrameKind.ENTITY, "frame.world", "robots.arm", None),
        api.PlanningFrameDescriptor(
            "frame.arm.base",
            api.PlanningFrameKind.LINK,
            "frame.arm",
            "robots.arm",
            "link.arm.base",
        ),
        api.PlanningFrameDescriptor(
            "frame.arm.ee",
            api.PlanningFrameKind.NAMED,
            "frame.arm.hand",
            "robots.arm",
            "link.arm.hand",
            "ee",
        ),
        api.PlanningFrameDescriptor(
            "frame.arm.hand",
            api.PlanningFrameKind.LINK,
            "frame.arm.joint",
            "robots.arm",
            "link.arm.hand",
        ),
        api.PlanningFrameDescriptor(
            "frame.arm.joint",
            api.PlanningFrameKind.JOINT,
            "frame.arm.base",
            "robots.arm",
            "link.arm.hand",
        ),
        api.PlanningFrameDescriptor("frame.box", api.PlanningFrameKind.ENTITY, "frame.world", "objects.box", None),
        api.PlanningFrameDescriptor(
            "frame.fridge",
            api.PlanningFrameKind.ENTITY,
            "frame.world",
            "articulations.fridge",
            None,
        ),
        api.PlanningFrameDescriptor(
            "frame.fridge.body",
            api.PlanningFrameKind.LINK,
            "frame.fridge",
            "articulations.fridge",
            "link.fridge.body",
        ),
        api.PlanningFrameDescriptor(
            "frame.fridge.door",
            api.PlanningFrameKind.LINK,
            "frame.fridge.hinge",
            "articulations.fridge",
            "link.fridge.door",
        ),
        api.PlanningFrameDescriptor(
            "frame.fridge.handle",
            api.PlanningFrameKind.NAMED,
            "frame.fridge.door",
            "articulations.fridge",
            "link.fridge.door",
            "handle",
        ),
        api.PlanningFrameDescriptor(
            "frame.fridge.hinge",
            api.PlanningFrameKind.JOINT,
            "frame.fridge.body",
            "articulations.fridge",
            "link.fridge.door",
        ),
        api.PlanningFrameDescriptor(
            "frame.system",
            api.PlanningFrameKind.ENTITY,
            "frame.world",
            api.PLANNING_SYSTEM_ENTITY_ID,
            None,
        ),
        api.PlanningFrameDescriptor("frame.world", api.PlanningFrameKind.WORLD, None, None, None),
    )
    robot_filter = (1, 9) if isolated_collision else (1, 2**32 - 1)
    box_filter = (2, 2) if isolated_collision else (1, 2**32 - 1)
    fridge_filter = (4, 4) if isolated_collision else (1, 2**32 - 1)
    ground_filter = (8, 1) if isolated_collision else (1, 2**32 - 1)
    geometries = (
        api.PlanningGeometryDescriptor(
            "geometry.arm.hand",
            "robots.arm",
            "link.arm.hand",
            "frame.arm.hand",
            api.PlanningGeometryPurpose.COLLISION,
            api.PlanningGeometryRepresentation.BOX,
            api.PlanningGeometryLocalPose(),
            (1.0, 1.0, 1.0),
            api.PlanningGeometryMotionClass.DYNAMIC,
            *robot_filter,
            "a" * 64,
            api.PlanningPrimitiveGeometry(api.PlanningGeometryRepresentation.BOX, (0.2, 0.2, 0.2)),
        ),
        api.PlanningGeometryDescriptor(
            "geometry.box.mesh",
            "objects.box",
            None,
            "frame.box",
            api.PlanningGeometryPurpose.COLLISION,
            api.PlanningGeometryRepresentation.TRIANGLE_MESH,
            api.PlanningGeometryLocalPose(),
            (1.0, 1.0, 1.0),
            api.PlanningGeometryMotionClass.DYNAMIC,
            *box_filter,
            "b" * 64,
            resource_id="resource.box.mesh",
            sha256=hashlib.sha256(_MESH_BYTES).hexdigest(),
            content_profile=api.PlanningGeometryContentProfile.MESH_TRIANGLES_RAW_LE_V1,
            resource_layout=layout,
        ),
        api.PlanningGeometryDescriptor(
            "geometry.fridge.door",
            "articulations.fridge",
            "link.fridge.door",
            "frame.fridge.door",
            api.PlanningGeometryPurpose.COLLISION,
            api.PlanningGeometryRepresentation.BOX,
            api.PlanningGeometryLocalPose(),
            (1.0, 1.0, 1.0),
            api.PlanningGeometryMotionClass.KINEMATIC,
            *fridge_filter,
            "c" * 64,
            api.PlanningPrimitiveGeometry(api.PlanningGeometryRepresentation.BOX, (1.0, 0.1, 2.0)),
        ),
        api.PlanningGeometryDescriptor(
            "geometry.ground",
            api.PLANNING_SYSTEM_ENTITY_ID,
            None,
            "frame.system",
            api.PlanningGeometryPurpose.COLLISION,
            api.PlanningGeometryRepresentation.HALFSPACE,
            api.PlanningGeometryLocalPose(),
            (1.0, 1.0, 1.0),
            api.PlanningGeometryMotionClass.STATIC,
            *ground_filter,
            "d" * 64,
            api.PlanningHalfspaceGeometry(),
        ),
    )
    catalog = api.PlanningSceneCatalog.build(
        _PROVIDER_ID,
        _WORLD_ID,
        generation,
        0,
        1,
        1,
        tuple(sorted(entities, key=lambda item: item.entity_id)),
        tuple(sorted(links, key=lambda item: item.link_id)),
        tuple(sorted(joints, key=lambda item: item.joint_id)),
        tuple(sorted(frames, key=lambda item: item.frame_id)),
        tuple(sorted(geometries, key=lambda item: item.geometry_id)),
    )

    def world(x: float = 0.0):
        return _pose(api, "frame.world", x)

    moving_frames = {"frame.arm.ee", "frame.arm.hand", "frame.box"}
    frame_states = tuple(
        api.PlanningFrameState(frame.frame_id, world(moving_x if frame.frame_id in moving_frames else 0.0))
        for frame in catalog.frames
    )
    state = api.PlanningSceneState(
        _PROVIDER_ID,
        _WORLD_ID,
        generation,
        0,
        api.Tick(sequence - 1, float(sequence - 1) / 60.0),
        sequence,
        sequence,
        1,
        1,
        catalog.content_sha256,
        sequence,
        1,
        "frame.world",
        (
            api.PlanningEntityState("articulations.fridge", world(), api.PlanningTwist("frame.world")),
            api.PlanningEntityState("objects.box", world(moving_x), api.PlanningTwist("frame.world")),
            api.PlanningEntityState("robots.arm", world(), api.PlanningTwist("frame.world")),
            api.PlanningEntityState(api.PLANNING_SYSTEM_ENTITY_ID, world(), api.PlanningTwist("frame.world")),
        ),
        (
            api.PlanningLinkState("link.arm.base", world(), api.PlanningTwist("frame.world")),
            api.PlanningLinkState("link.arm.hand", world(moving_x), api.PlanningTwist("frame.world")),
            api.PlanningLinkState("link.fridge.body", world(), api.PlanningTwist("frame.world")),
            api.PlanningLinkState("link.fridge.door", world(), api.PlanningTwist("frame.world")),
        ),
        frame_states,
        (
            api.PlanningArticulationState("articulations.fridge", ("joint.fridge.hinge",), (0.0,), (0.0,), ("rad",)),
            api.PlanningArticulationState("robots.arm", ("joint.arm",), (moving_x,), (0.0,), ("rad",)),
        ),
        (
            api.PlanningGeometryTransform("geometry.arm.hand", world(moving_x)),
            api.PlanningGeometryTransform("geometry.box.mesh", world(moving_x)),
            api.PlanningGeometryTransform("geometry.fridge.door", world()),
            api.PlanningGeometryTransform("geometry.ground", world()),
        ),
        (
            ()
            if not attached
            else (
                api.PlanningAttachment(
                    "attachment.hand-box",
                    "robots.arm",
                    "objects.box",
                    "frame.arm.hand",
                    "frame.box",
                    _pose(api, "frame.arm.hand"),
                    ("geometry.box.mesh",),
                    "link.arm.hand",
                    None,
                ),
            )
        ),
    )
    state.validate_against(catalog)
    return _RawPlanningSnapshot(
        _RUN_ID,
        plan_digest,
        _PROVIDER_ID,
        _WORLD_ID,
        0,
        generation,
        sequence - 1,
        float(sequence - 1) / 60.0,
        sequence,
        1,
        catalog.content_sha256,
        sequence,
        1,
        sequence,
        1,
        catalog,
        state,
    )


def _attachment_removed(publication: _RawPlanningSnapshot) -> _RawPlanningSnapshot:
    import unirobosim.api as api

    state = replace(
        publication.state,
        tick=api.Tick(1, 1.0 / 60.0),
        sequence=2,
        world_revision=2,
        attachment_revision=2,
        attachments=(),
    )
    state.validate_against(publication.catalog)
    return replace(
        publication,
        sim_tick=1,
        sim_time_s=1.0 / 60.0,
        sequence=2,
        world_revision=2,
        attachment_revision=2,
        state=state,
    )


def _box_removed(publication: _RawPlanningSnapshot) -> _RawPlanningSnapshot:
    import unirobosim.api as api

    source_catalog = publication.catalog
    catalog = api.PlanningSceneCatalog.build(
        source_catalog.provider_id,
        source_catalog.world_id,
        source_catalog.generation,
        source_catalog.environment_index,
        2,
        2,
        tuple(item for item in source_catalog.entities if item.entity_id != "objects.box"),
        source_catalog.links,
        source_catalog.joints,
        tuple(item for item in source_catalog.frames if item.frame_id != "frame.box"),
        tuple(item for item in source_catalog.geometries if item.geometry_id != "geometry.box.mesh"),
    )
    source_state = publication.state
    state = replace(
        source_state,
        tick=api.Tick(1, 1.0 / 60.0),
        sequence=2,
        world_revision=2,
        catalog_revision=2,
        geometry_revision=2,
        catalog_content_sha256=catalog.content_sha256,
        entities=tuple(item for item in source_state.entities if item.entity_id != "objects.box"),
        frames=tuple(item for item in source_state.frames if item.frame_id != "frame.box"),
        geometry_transforms=tuple(
            item for item in source_state.geometry_transforms if item.geometry_id != "geometry.box.mesh"
        ),
    )
    state.validate_against(catalog)
    return replace(
        publication,
        sim_tick=1,
        sim_time_s=1.0 / 60.0,
        sequence=2,
        catalog_revision=2,
        catalog_content_sha256=catalog.content_sha256,
        world_revision=2,
        geometry_revision=2,
        catalog=catalog,
        state=state,
    )


def _with_second_mesh_resource(publication: _RawPlanningSnapshot) -> _RawPlanningSnapshot:
    """Turn the arm collision primitive into a second streamed mesh resource."""

    import unirobosim.api as api

    source_catalog = publication.catalog
    mesh = next(item for item in source_catalog.geometries if item.geometry_id == "geometry.box.mesh")
    geometries = tuple(
        replace(
            item,
            representation=api.PlanningGeometryRepresentation.TRIANGLE_MESH,
            inline=None,
            resource_id="resource.arm.hand",
            sha256=hashlib.sha256(_MESH_BYTES).hexdigest(),
            content_profile=api.PlanningGeometryContentProfile.MESH_TRIANGLES_RAW_LE_V1,
            resource_layout=mesh.resource_layout,
        )
        if item.geometry_id == "geometry.arm.hand"
        else item
        for item in source_catalog.geometries
    )
    catalog = api.PlanningSceneCatalog.build(
        source_catalog.provider_id,
        source_catalog.world_id,
        source_catalog.generation,
        source_catalog.environment_index,
        source_catalog.catalog_revision,
        source_catalog.geometry_revision,
        source_catalog.entities,
        source_catalog.links,
        source_catalog.joints,
        source_catalog.frames,
        geometries,
    )
    state = replace(
        publication.state,
        catalog_content_sha256=catalog.content_sha256,
    )
    state.validate_against(catalog)
    return replace(
        publication,
        catalog_content_sha256=catalog.content_sha256,
        catalog=catalog,
        state=state,
    )


def _at_runtime_snapshot(
    publication: _RawPlanningSnapshot,
    runtime_snapshot,
) -> _RawPlanningSnapshot:
    """Retimestamp one raw publication to the Runtime's committed pause boundary."""

    import unirobosim.api as api

    sequence = publication.sequence + 1
    state = replace(
        publication.state,
        tick=api.Tick(runtime_snapshot.tick, runtime_snapshot.sim_time_seconds),
        sequence=sequence,
    )
    state.validate_against(publication.catalog)
    return replace(
        publication,
        sim_tick=runtime_snapshot.tick,
        sim_time_s=runtime_snapshot.sim_time_seconds,
        sequence=sequence,
        state=state,
    )


class _LiveRawSubscription:
    def __init__(self, publication: _RawPlanningSnapshot, capacity: int) -> None:
        self._capacity = capacity
        self._condition = threading.Condition()
        self._closed = False
        initial = _RawPlanningUpdate(
            publication,
            publication.generation,
            publication.sequence,
            False,
            False,
            "publication",
        )
        self._items = deque((initial,))

    def next(self, timeout: float | None = None) -> _RawPlanningUpdate:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._condition:
            while not self._items:
                if self._closed:
                    raise _RawPlanningSubscriptionClosedError("raw planning subscription is closed")
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0.0:
                    raise TimeoutError("raw planning subscription wait timed out")
                self._condition.wait(remaining)
            return self._items.popleft()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._items.clear()
            self._condition.notify_all()

    def offer(self, publication: _RawPlanningSnapshot) -> None:
        with self._condition:
            if self._closed:
                return
            if len(self._items) >= self._capacity:
                self._items.clear()
                self._items.append(
                    _RawPlanningUpdate(None, publication.generation, publication.sequence, True, True, "overflow")
                )
                self._closed = True
            else:
                self._items.append(
                    _RawPlanningUpdate(
                        publication,
                        publication.generation,
                        publication.sequence,
                        False,
                        False,
                        "publication",
                    )
                )
            self._condition.notify_all()

    def resync(self, publication: _RawPlanningSnapshot) -> None:
        with self._condition:
            if self._closed:
                return
            self._items.clear()
            self._items.append(_RawPlanningUpdate(None, publication.generation - 1, 1, True, True, "reset"))
            self._closed = True
            self._condition.notify_all()


class _LiveRawRoot:
    def __init__(self, publication: _RawPlanningSnapshot) -> None:
        self.run_id = publication.run_id
        self.plan_digest = publication.plan_digest
        self.generation = publication.generation
        self.closed = False
        self._publication = publication
        self._lock = threading.Lock()
        self.subscriptions: list[_LiveRawSubscription] = []
        self.capture_calls = 0
        self.batch_open_calls = 0
        self.batch_close_calls = 0
        self.open_calls = 0
        self.batch_read_calls = 0
        self.opened: dict[str, _RawPlanningResource] = {}
        self.read_spans: list[tuple[int, int]] = []
        self.closed_tokens: list[str] = []
        self.corrupt_reads = False
        self.read_entered: threading.Event | None = None
        self.read_release: threading.Event | None = None

    def snapshot(self, *, generation: int | None = None) -> _RawPlanningSnapshot:
        with self._lock:
            publication = self._publication
        if publication is None or (generation is not None and publication.generation != generation):
            raise _RawPlanningUnavailableError("raw planning snapshot is unavailable")
        return publication

    def capture(
        self,
        *,
        generation: int | None = None,
        timeout: float | None = None,
    ) -> _RawPlanningSnapshot:
        del timeout
        with self._lock:
            self.capture_calls += 1
        return self.snapshot(generation=generation)

    def subscribe(self, *, capacity: int) -> _LiveRawSubscription:
        with self._lock:
            publication = self._publication
            if publication is None:
                raise _RawPlanningUnavailableError("raw planning snapshot is unavailable")
            subscription = _LiveRawSubscription(publication, capacity)
            self.subscriptions.append(subscription)
            return subscription

    def publish(self, publication: _RawPlanningSnapshot) -> None:
        with self._lock:
            self._publication = publication
            self.generation = publication.generation
            subscriptions = tuple(self.subscriptions)
        for subscription in subscriptions:
            subscription.offer(publication)

    def reset_to(self, publication: _RawPlanningSnapshot) -> None:
        with self._lock:
            self._publication = publication
            self.generation = publication.generation
            subscriptions = tuple(self.subscriptions)
            self.opened.clear()
        for subscription in subscriptions:
            subscription.resync(publication)

    def open_resource(
        self,
        geometry_id,
        representation,
        *,
        generation,
        catalog_revision,
        sha256,
        timeout=None,
    ) -> _RawPlanningResource:
        del timeout
        import unirobosim.api as api

        self.open_calls += 1
        publication = self.snapshot(generation=generation)
        geometry = next(item for item in publication.catalog.geometries if item.geometry_id == geometry_id)
        assert catalog_revision == publication.catalog_revision
        assert representation is geometry.representation
        assert sha256 == geometry.sha256
        token = f"native-private-token-{len(self.opened) + 1}"
        descriptor = api.PlanningGeometryResourceDescriptor(
            _PROVIDER_ID,
            _WORLD_ID,
            generation,
            0,
            publication.catalog_revision,
            publication.geometry_revision,
            publication.catalog_content_sha256,
            token,
            geometry.resource_id,
            geometry.geometry_id,
            geometry.representation,
            api.PlanningGeometryStorageKind.IMMUTABLE_MEMORY,
            "native-private-locator",
            geometry.content_profile,
            "m",
            api.PlanningGeometryAxisConvention.RIGHT_HANDED_Z_UP,
            geometry.resource_layout,
            len(_MESH_BYTES),
            geometry.sha256,
        )
        resource = _RawPlanningResource(
            token,
            generation,
            publication.catalog_revision,
            publication.catalog_content_sha256,
            publication.geometry_revision,
            geometry_id,
            representation,
            sha256,
            descriptor,
        )
        self.opened[token] = resource
        return resource

    def read_resource(self, resource, offset=0, length=None, *, generation, timeout=None) -> bytes:
        del timeout
        token = resource.token if type(resource) is _RawPlanningResource else resource
        retained = self.opened.get(token)
        if retained is None or retained.generation != generation:
            raise _RawPlanningResourceError("stale_generation", "private raw details")
        if self.read_entered is not None:
            self.read_entered.set()
        if self.read_release is not None and not self.read_release.wait(2.0):
            raise AssertionError("test resource read was not released")
        if length is None:
            length = min(len(_MESH_BYTES) - offset, GEOMETRY_RESOURCE_READ_LIMIT_BYTES)
        self.read_spans.append((offset, length))
        payload = _MESH_BYTES[offset : offset + length]
        if self.corrupt_reads and payload:
            payload = bytes((payload[0] ^ 1,)) + payload[1:]
        return payload

    def read_resources(self, spans, *, generation, timeout=None) -> tuple[bytes, ...]:
        self.batch_read_calls += 1
        assert type(spans) is tuple
        assert all(type(span) is _RawPlanningResourceSpan for span in spans)
        unique: dict[tuple[str, int, int | None], bytes] = {}
        ordered: list[bytes] = []
        for span in spans:
            token = span.resource.token if type(span.resource) is _RawPlanningResource else span.resource
            key = (token, span.offset, span.length)
            payload = unique.get(key)
            if payload is None:
                payload = self.read_resource(
                    span.resource,
                    span.offset,
                    span.length,
                    generation=generation,
                    timeout=timeout,
                )
                unique[key] = payload
            ordered.append(payload)
        return tuple(ordered)

    def open_resources(
        self,
        requests: tuple[_RawPlanningResourceRequest, ...],
        *,
        generation: int,
        catalog_revision: int,
        timeout=None,
    ) -> _RawPlanningResourceBatch:
        self.batch_open_calls += 1
        opened: list[_RawPlanningResource] = []
        try:
            for request in requests:
                opened.append(
                    self.open_resource(
                        request.geometry_id,
                        request.representation,
                        generation=generation,
                        catalog_revision=catalog_revision,
                        sha256=request.sha256,
                        timeout=timeout,
                    )
                )
        except BaseException:
            if opened:
                self.close_resources(tuple(opened), generation=generation, timeout=timeout)
            raise
        publication = self.snapshot(generation=generation)
        return _RawPlanningResourceBatch(
            generation,
            catalog_revision,
            publication.catalog_content_sha256,
            publication.geometry_revision,
            tuple(opened),
        )

    def close_resource(self, resource, *, generation, timeout=None) -> None:
        del timeout
        token = resource.token if type(resource) is _RawPlanningResource else resource
        retained = self.opened.get(token)
        if retained is not None and retained.generation != generation:
            raise _RawPlanningResourceError("stale_generation", "private raw details")
        self.opened.pop(token, None)
        self.closed_tokens.append(token)

    def close_resources(self, resources, *, generation, timeout=None) -> None:
        if not resources:
            return
        self.batch_close_calls += 1
        for resource in resources:
            self.close_resource(resource, generation=generation, timeout=timeout)


def _wait_until(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("condition did not become true before timeout")


def test_multi_entity_mapping_query_closure_and_same_publication_stamp() -> None:
    plan = _planning_plan()
    raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
    provider = create_planning_read_provider(plan, raw)
    try:
        scene = provider.scene_catalog()
        state = provider.scene_state()
        frames = provider.frame_catalog()
        geometry = provider.geometry_catalog()
        transforms = provider.geometry_transforms()

        assert tuple(item.entity_id for item in scene.entities) == (
            "articulations.fridge",
            SIMULATOR_EFFECTIVE_ENTITY_ID,
            "objects.box",
            "robots.arm",
        )
        assert tuple(item.entity_id for item in scene.articulations) == (
            "articulations.fridge",
            "robots.arm",
        )
        assert next(item for item in scene.entities if item.entity_id == "articulations.fridge").kind == "articulation"
        handle = next(item for item in frames.frames if item.frame_id == "frame.fridge.handle")
        assert handle.kind is FrameKind.REFERENCE
        ee = next(item for item in frames.frames if item.frame_id == "frame.arm.ee")
        assert ee.kind is FrameKind.EE
        assert tuple(item.attachment_id for item in state.attachments) == ("attachment.hand-box",)
        assert tuple(item.attachment_id for item in transforms.attachments) == ("attachment.hand-box",)
        assert {item.representation for item in geometry.entries} >= {
            GeometryRepresentation.HALFSPACE,
            GeometryRepresentation.TRIANGLE_MESH,
        }

        stamp = (
            state.generation,
            state.sim_tick,
            state.sim_time_s,
            state.sequence,
            state.world_revision,
            state.catalog_revision,
            state.attachment_revision,
            state.captured_monotonic_ns,
        )
        assert stamp == (
            transforms.generation,
            transforms.sim_tick,
            transforms.sim_time_s,
            transforms.sequence,
            transforms.world_revision,
            transforms.catalog_revision,
            transforms.attachment_revision,
            transforms.captured_monotonic_ns,
        )
        ee = provider.frame_lookup("frame.world", "frame.arm.ee")
        assert ee.captured_monotonic_ns == state.captured_monotonic_ns
        assert ee.sequence == state.sequence

        door_catalog = provider.scene_catalog(SceneQuery(link_ids=("link.fridge.door",)))
        assert tuple(item.entity_id for item in door_catalog.entities) == ("articulations.fridge",)
        assert tuple(item.link_id for item in door_catalog.links) == (
            "link.fridge.body",
            "link.fridge.door",
        )
        frame_scope = provider.frame_catalog(FrameQuery(frame_ids=("frame.fridge.handle",)))
        assert tuple(item.frame_id for item in frame_scope.frames) == (
            "frame.fridge",
            "frame.fridge.body",
            "frame.fridge.door",
            "frame.fridge.handle",
            "frame.fridge.hinge",
            "frame.world",
        )
        box_geometry = provider.geometry_catalog(GeometryQuery(entity_ids=("objects.box",)))
        assert tuple(item.geometry_id for item in box_geometry.entries) == ("geometry.box.mesh",)
        with pytest.raises(SceneQueryError) as unknown_scene:
            provider.scene_catalog(SceneQuery(entity_ids=("objects.missing",)))
        assert unknown_scene.value.code == SceneQueryErrorCode.ENTITY_NOT_FOUND.value
        with pytest.raises(FrameQueryError) as unknown_frame:
            provider.frame_catalog(FrameQuery(frame_ids=("frame.missing",)))
        assert unknown_frame.value.code == FrameQueryErrorCode.FRAME_NOT_FOUND.value
    finally:
        provider.close()


def test_dynamic_publication_reuses_static_catalogs_and_geometry_index() -> None:
    plan = _planning_plan()
    raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
    provider = create_planning_read_provider(plan, raw)
    try:
        first = provider.capture_composite()
        raw.publish(
            _multi_entity_publication(
                plan_digest=plan.digest,
                sequence=2,
                moving_x=0.1,
            )
        )
        second = provider.capture_composite()

        assert second.scene_state.sequence == 2
        assert second.scene_catalog is first.scene_catalog
        assert second.frame_catalog is first.frame_catalog
        assert second.geometry_catalog is first.geometry_catalog
        assert second.raw_entity_ids is first.raw_entity_ids
        assert second.geometry_by_id is first.geometry_by_id
        assert second.geometry_transforms is not first.geometry_transforms
        assert second.geometry_transform_by_id is not first.geometry_transform_by_id
    finally:
        provider.close()


def test_point_resource_resolve_uses_index_and_never_builds_scoped_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        plan = _planning_plan()
        raw = _LiveRawRoot(
            _multi_entity_publication(
                plan_digest=plan.digest,
                attached=False,
                isolated_collision=True,
            )
        )
        provider = create_planning_read_provider(plan, raw)
        try:
            binding_validations = 0
            original_validation = planning_provider_module.validate_geometry_resource_binding

            def count_binding_validation(*args, **kwargs):
                nonlocal binding_validations
                binding_validations += 1
                return original_validation(*args, **kwargs)

            monkeypatch.setattr(
                planning_provider_module,
                "_filter_geometry",
                lambda *args, **kwargs: (_ for _ in ()).throw(
                    AssertionError((args, kwargs))
                ),
            )
            monkeypatch.setattr(
                planning_provider_module,
                "validate_geometry_resource_binding",
                count_binding_validation,
            )
            query = GeometryQuery(entity_ids=("objects.box",))
            resource = await provider.resolve_geometry("geometry.box.mesh", query=query)
            assert raw.read_spans == []
            resource.close()
            replacement = await provider.resolve_geometry("geometry.box.mesh", query=query)
            assert raw.read_spans == []
            assert binding_validations == 1
            replacement.close()
        finally:
            provider.close()

    asyncio.run(scenario())


def test_live_scene_frame_geometry_deltas_and_public_overflow_resync() -> None:
    async def scenario() -> None:
        plan = _planning_plan()
        raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
        provider = create_planning_read_provider(plan, raw)
        try:
            scene_stream = provider.subscribe_scene(capacity=4)
            frame_stream = provider.subscribe_frames(capacity=4)
            geometry_stream = provider.subscribe_geometry(capacity=4)
            raw.publish(
                _multi_entity_publication(
                    plan_digest=plan.digest,
                    sequence=2,
                    moving_x=0.1,
                )
            )
            scene_delta, frame_delta, geometry_delta = await asyncio.gather(
                scene_stream.get_async(2.0),
                frame_stream.get_async(2.0),
                geometry_stream.get_async(2.0),
            )
            assert scene_delta.kind is SceneDeltaKind.STATE
            assert scene_delta.sequence == frame_delta.sequence == geometry_delta.sequence == 2
            assert scene_delta.sim_tick == frame_delta.sim_tick == geometry_delta.sim_tick == 1
            assert frame_delta.transforms
            assert geometry_delta.transforms
            assert not any(item.resync_required for item in (scene_delta, frame_delta, geometry_delta))

            overflow = provider.subscribe_scene(capacity=1)
            raw.publish(
                _multi_entity_publication(
                    plan_digest=plan.digest,
                    sequence=3,
                    moving_x=0.2,
                )
            )
            raw.publish(
                _multi_entity_publication(
                    plan_digest=plan.digest,
                    sequence=4,
                    moving_x=0.3,
                )
            )
            marker = await overflow.get_async(2.0)
            assert marker.kind is SceneDeltaKind.RESYNC
            assert marker.resync_required is True
            assert overflow.closed is True
            assert overflow.dropped == 2
        finally:
            provider.close()

    asyncio.run(scenario())


def test_mapper_raw_interest_exists_only_for_live_public_streams() -> None:
    plan = _planning_plan()
    raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
    provider = create_planning_read_provider(plan, raw)
    try:
        assert raw.subscriptions == []
        assert provider.capture_composite().scene_state.sequence == 1
        assert raw.capture_calls == 1
        assert raw.subscriptions == []

        stream = provider.subscribe_scene(capacity=4)
        assert raw.capture_calls == 2
        assert len(raw.subscriptions) == 1
        assert raw.subscriptions[0]._closed is False

        stream.close()
        assert raw.subscriptions[0]._closed is True
        raw.publish(
            _multi_entity_publication(
                plan_digest=plan.digest,
                sequence=2,
                moving_x=0.1,
            )
        )
        assert provider.capture_composite().scene_state.sequence == 2
        assert raw.capture_calls == 3
        assert len(raw.subscriptions) == 1
    finally:
        provider.close()


@pytest.mark.parametrize("change", ("attachment", "structural"))
def test_live_attachment_and_structural_changes_map_to_continuous_public_deltas(change: str) -> None:
    async def scenario() -> None:
        plan = _planning_plan()
        initial = _multi_entity_publication(
            plan_digest=plan.digest,
            attached=change == "attachment",
        )
        raw = _LiveRawRoot(initial)
        provider = create_planning_read_provider(plan, raw)
        try:
            scene_stream = provider.subscribe_scene(capacity=4)
            frame_stream = provider.subscribe_frames(capacity=4)
            geometry_stream = provider.subscribe_geometry(capacity=4)
            raw.publish(_attachment_removed(initial) if change == "attachment" else _box_removed(initial))
            scene_delta, geometry_delta = await asyncio.gather(
                scene_stream.get_async(2.0),
                geometry_stream.get_async(2.0),
            )
            if change == "attachment":
                assert scene_delta.kind is SceneDeltaKind.ATTACHMENT
                assert scene_delta.removed_attachment_ids == ("attachment.hand-box",)
                assert geometry_delta.kind is GeometryDeltaKind.STRUCTURAL
                assert geometry_delta.removed_attachment_ids == ("attachment.hand-box",)
                frame_stream.close()
            else:
                frame_delta = await frame_stream.get_async(2.0)
                assert scene_delta.kind is SceneDeltaKind.STRUCTURAL
                assert scene_delta.removed_entity_ids == ("objects.box",)
                assert frame_delta.removed_frame_ids == ("frame.box",)
                assert geometry_delta.kind is GeometryDeltaKind.STRUCTURAL
                assert geometry_delta.removed_geometry_ids == ("geometry.box.mesh",)
            assert not scene_delta.resync_required
            assert not geometry_delta.resync_required
        finally:
            provider.close()

    asyncio.run(scenario())


def test_concurrent_readers_see_one_complete_immutable_publication() -> None:
    plan = _planning_plan()
    raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
    provider = create_planning_read_provider(plan, raw)
    barrier = threading.Barrier(9)
    results: list[tuple[int, int, int, int]] = []
    failures: list[BaseException] = []

    def reader() -> None:
        try:
            barrier.wait()
            scene = provider.scene_state()
            geometry = provider.geometry_transforms()
            frame = provider.frame_lookup("frame.world", "frame.arm.ee")
            results.append(
                (
                    scene.sequence,
                    geometry.sequence,
                    frame.sequence,
                    len(scene.entity_states) + len(geometry.transforms),
                )
            )
        except BaseException as error:
            failures.append(error)

    threads = tuple(threading.Thread(target=reader) for _ in range(8))
    try:
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join(2.0)
        assert not failures
        assert len(results) == 8
        assert set(results) == {(1, 1, 1, 8)}
    finally:
        provider.close()


def test_provider_stream_resource_uses_attested_digest_and_reads_on_demand() -> None:
    async def scenario() -> None:
        plan = _planning_plan()
        raw = _LiveRawRoot(
            _multi_entity_publication(
                plan_digest=plan.digest,
                attached=False,
                isolated_collision=True,
            )
        )
        provider = create_planning_read_provider(plan, raw)
        try:
            assert raw.opened == {}
            resource = await provider.resolve_geometry("geometry.box.mesh")
            descriptor = resource.descriptor
            assert descriptor.storage_kind is GeometryStorageKind.PROVIDER_STREAM
            assert descriptor.geometry_id == "geometry.box.mesh"
            assert descriptor.sha256 == hashlib.sha256(_MESH_BYTES).hexdigest()
            assert "native-private" not in descriptor.lease_token
            assert "native-private" not in descriptor.locator.opaque_id
            assert raw.read_spans == []
            assert resource.read(0, 0) == b""
            assert resource.read(len(_MESH_BYTES), 0) == b""
            assert resource.read() == _MESH_BYTES
            assert raw.read_spans == [
                (0, 0),
                (len(_MESH_BYTES), 0),
                (0, len(_MESH_BYTES)),
            ]
            with pytest.raises(ValueError):
                resource.read(0, GEOMETRY_RESOURCE_READ_LIMIT_BYTES + 1)
            resource.close()
            assert resource.closed is True
            with pytest.raises(SceneGeometryError) as revoked:
                resource.read(0, 0)
            assert revoked.value.code == SceneGeometryErrorCode.RESOURCE_LEASE_REVOKED.value
        finally:
            provider.close()

    asyncio.run(scenario())


def test_resource_batch_reuses_descriptors_and_native_handles_until_revision_change() -> None:
    async def scenario() -> None:
        plan = _planning_plan()
        initial = _multi_entity_publication(
            plan_digest=plan.digest,
            attached=False,
            isolated_collision=True,
        )
        raw = _LiveRawRoot(initial)
        provider = create_planning_read_provider(plan, raw)
        try:
            first = await provider.resolve_geometry_many()
            first_descriptors = first.descriptors
            assert tuple(item.geometry_id for item in first_descriptors) == ("geometry.box.mesh",)
            assert raw.open_calls == 1
            assert raw.batch_open_calls == 1
            assert raw.read_spans == []

            second = await provider.resolve_geometry_many()
            assert second.descriptors is first_descriptors
            assert raw.open_calls == 1
            assert raw.batch_open_calls == 1
            assert raw.read_spans == []

            first.close()
            assert first.closed is True
            assert second.closed is False
            assert len(raw.opened) == 1
            assert second.read("geometry.box.mesh") == _MESH_BYTES
            assert raw.read_spans == [(0, len(_MESH_BYTES))]

            raw.publish(_box_removed(initial))
            assert provider.geometry_catalog().catalog_revision == 2
            assert second.closed is True
            with pytest.raises(SceneGeometryError) as revoked:
                _ = second.descriptors
            assert revoked.value.code == SceneGeometryErrorCode.RESOURCE_LEASE_REVOKED.value
            assert raw.opened == {}
            assert raw.batch_close_calls == 1
        finally:
            provider.close()

    asyncio.run(scenario())


def test_resource_batch_read_many_is_one_bounded_ordered_raw_operation() -> None:
    async def scenario() -> None:
        plan = _planning_plan()
        raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
        provider = create_planning_read_provider(plan, raw)
        batch = None
        try:
            batch = await provider.resolve_geometry_many()
            duplicate = GeometryResourceReadRequest("geometry.box.mesh", 0, 4)
            tail = GeometryResourceReadRequest("geometry.box.mesh", 4, 4)
            requests = (duplicate, duplicate, tail)

            results = batch.read_many(requests)

            assert all(type(result) is GeometryResourceReadResult for result in results)
            assert tuple(result.request for result in results) == requests
            assert tuple(result.data for result in results) == (
                _MESH_BYTES[:4],
                _MESH_BYTES[:4],
                _MESH_BYTES[4:8],
            )
            assert raw.batch_read_calls == 1
            assert raw.read_spans == [(0, 4), (4, 4)]

            repeated = batch.read_many(requests)
            assert repeated is results
            assert raw.batch_read_calls == 1

            with pytest.raises(ValueError, match="max_total_bytes"):
                batch.read_many(requests, max_total_bytes=11)
            with pytest.raises(TypeError, match="non-empty"):
                batch.read_many(())
            with pytest.raises(SceneGeometryError) as missing:
                batch.read_many((GeometryResourceReadRequest("geometry.missing", 0, 1),))
            assert missing.value.code == SceneGeometryErrorCode.GEOMETRY_NOT_FOUND.value
            assert raw.batch_read_calls == 1
            assert GEOMETRY_RESOURCE_BATCH_READ_LIMIT_BYTES == GEOMETRY_RESOURCE_READ_LIMIT_BYTES
            batch.close()
            with pytest.raises(SceneGeometryError) as revoked:
                batch.read_many((duplicate,))
            assert revoked.value.code == SceneGeometryErrorCode.RESOURCE_LEASE_REVOKED.value
        finally:
            if batch is not None:
                batch.close()
            provider.close()

    asyncio.run(scenario())


def test_resource_batch_read_many_rejects_partial_raw_results_atomically() -> None:
    class PartialReadRoot(_LiveRawRoot):
        def read_resources(self, spans, *, generation, timeout=None):
            payloads = super().read_resources(
                spans,
                generation=generation,
                timeout=timeout,
            )
            return payloads[:-1]

    async def scenario() -> None:
        plan = _planning_plan()
        raw = PartialReadRoot(_multi_entity_publication(plan_digest=plan.digest))
        provider = create_planning_read_provider(plan, raw)
        batch = None
        try:
            batch = await provider.resolve_geometry_many()
            requests = (
                GeometryResourceReadRequest("geometry.box.mesh", 0, 4),
                GeometryResourceReadRequest("geometry.box.mesh", 4, 4),
            )

            with pytest.raises(SceneGeometryError) as invalid:
                batch.read_many(requests)

            assert invalid.value.code == SceneGeometryErrorCode.GEOMETRY_HASH_MISMATCH.value
            assert raw.batch_read_calls == 1
            assert batch.closed is False
        finally:
            if batch is not None:
                batch.close()
            provider.close()

    asyncio.run(scenario())


def test_resource_batch_reuses_compiled_raw_spans_when_result_is_not_cached(monkeypatch) -> None:
    class SpanIdentityRoot(_LiveRawRoot):
        def __init__(self, publication):
            super().__init__(publication)
            self.raw_span_tuples = []

        def read_resources(self, spans, *, generation, timeout=None):
            self.raw_span_tuples.append(spans)
            return super().read_resources(spans, generation=generation, timeout=timeout)

    async def scenario() -> None:
        plan = _planning_plan()
        raw = SpanIdentityRoot(_multi_entity_publication(plan_digest=plan.digest))
        provider = create_planning_read_provider(plan, raw)
        batch = None
        try:
            monkeypatch.setattr(
                planning_provider_module,
                "_GEOMETRY_BATCH_RESULT_CACHE_LIMIT_BYTES",
                1,
            )
            batch = await provider.resolve_geometry_many(("geometry.box.mesh",))
            requests = (GeometryResourceReadRequest("geometry.box.mesh", 0, 4),)
            first = batch.read_many(requests)
            second = batch.read_many(requests)

            assert first == second
            assert first is not second
            assert raw.batch_read_calls == 2
            assert raw.raw_span_tuples[0] is raw.raw_span_tuples[1]
        finally:
            if batch is not None:
                batch.close()
            provider.close()

    asyncio.run(scenario())


def test_canonical_resource_batch_caches_result_above_one_mib(monkeypatch) -> None:
    async def scenario() -> None:
        plan = _planning_plan()
        raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
        provider = create_planning_read_provider(plan, raw)
        batch = None
        try:
            # Query/subset batches keep the small default budget.  The one
            # canonical all-catalog batch has an independent public-limit
            # budget because it is unique per static catalog revision.
            monkeypatch.setattr(
                planning_provider_module,
                "_GEOMETRY_BATCH_RESULT_CACHE_LIMIT_BYTES",
                1,
            )
            batch = await provider.resolve_geometry_many()
            request = GeometryResourceReadRequest("geometry.box.mesh")
            count = 1024 * 1024 // len(_MESH_BYTES) + 1
            requests = (request,) * count
            assert count * len(_MESH_BYTES) > 1024 * 1024

            first = batch.read_many(requests)
            second = batch.read_many(requests)

            assert second is first
            assert len(second) == count
            assert raw.batch_read_calls == 1
        finally:
            if batch is not None:
                batch.close()
            provider.close()

    asyncio.run(scenario())


def test_resource_batch_explicit_subset_is_cached_and_rejects_duplicate_ids() -> None:
    async def scenario() -> None:
        plan = _planning_plan()
        raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
        provider = create_planning_read_provider(plan, raw)
        try:
            requested = ("geometry.box.mesh",)
            first = await provider.resolve_geometry_many(requested)
            assert raw.open_calls == 1
            assert raw.batch_open_calls == 1
            first.close()
            assert len(raw.opened) == 1

            second = await provider.resolve_geometry_many(requested)
            assert raw.open_calls == 1
            assert raw.batch_open_calls == 1
            second.close()
            assert len(raw.opened) == 1

            with pytest.raises(ValueError, match="unique"):
                await provider.resolve_geometry_many(requested + requested)
            assert raw.open_calls == 1
            assert raw.batch_open_calls == 1
            with pytest.raises(SceneGeometryError) as missing:
                await provider.resolve_geometry_many(("geometry.missing",))
            assert missing.value.code == SceneGeometryErrorCode.GEOMETRY_NOT_FOUND.value
            assert raw.open_calls == 1
            assert raw.batch_open_calls == 1
        finally:
            provider.close()
        assert raw.opened == {}

    asyncio.run(scenario())


def test_resource_batch_cold_failure_closes_every_previously_opened_handle() -> None:
    class FailSecondOpen(_LiveRawRoot):
        def open_resource(self, *args, **kwargs):
            if self.open_calls == 1:
                self.open_calls += 1
                raise _RawPlanningResourceError("representation_unavailable", "private raw details")
            return super().open_resource(*args, **kwargs)

    async def scenario() -> None:
        plan = _planning_plan()
        publication = _with_second_mesh_resource(
            _multi_entity_publication(plan_digest=plan.digest)
        )
        raw = FailSecondOpen(publication)
        provider = create_planning_read_provider(plan, raw)
        try:
            with pytest.raises(SceneGeometryError):
                await provider.resolve_geometry_many()
            assert raw.open_calls == 2
            assert raw.batch_open_calls == 1
            assert raw.opened == {}
            assert raw.batch_close_calls == 1
            assert len(raw.closed_tokens) == 1
            assert raw.read_spans == []
        finally:
            provider.close()

    asyncio.run(scenario())


def test_resource_batch_rejects_invalid_raw_batch_and_closes_it_atomically() -> None:
    class InvalidBatchRoot(_LiveRawRoot):
        def open_resources(self, *args, **kwargs):
            batch = super().open_resources(*args, **kwargs)
            return replace(batch, catalog_content_sha256="0" * 64)

    async def scenario() -> None:
        plan = _planning_plan()
        raw = InvalidBatchRoot(_multi_entity_publication(plan_digest=plan.digest))
        provider = create_planning_read_provider(plan, raw)
        try:
            with pytest.raises(SceneGeometryError) as invalid:
                await provider.resolve_geometry_many()
            assert invalid.value.code == SceneGeometryErrorCode.REPRESENTATION_UNAVAILABLE.value
            assert raw.batch_open_calls == 1
            assert raw.open_calls == 1
            assert raw.batch_close_calls == 1
            assert raw.opened == {}
        finally:
            provider.close()

    asyncio.run(scenario())


def test_resource_batch_reset_revokes_old_alias_and_reprime_opens_new_generation() -> None:
    async def scenario() -> None:
        plan = _planning_plan()
        raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
        provider = create_planning_read_provider(plan, raw)
        try:
            old = await provider.resolve_geometry_many()
            raw.reset_to(
                _multi_entity_publication(
                    plan_digest=plan.digest,
                    generation=2,
                    sequence=1,
                )
            )
            provider.synchronize_generation(2, 2.0)
            assert old.closed is True
            with pytest.raises(SceneGeometryError) as revoked:
                old.read("geometry.box.mesh", 0, 0)
            assert revoked.value.code == SceneGeometryErrorCode.RESOURCE_LEASE_REVOKED.value

            replacement = await provider.resolve_geometry_many()
            assert replacement.descriptors[0].generation == 2
            assert replacement.read("geometry.box.mesh", 0, 0) == b""
        finally:
            provider.close()

    asyncio.run(scenario())


def test_resource_resolution_survives_dynamic_publication_with_same_catalog() -> None:
    async def scenario() -> None:
        plan = _planning_plan()
        raw = _LiveRawRoot(
            _multi_entity_publication(
                plan_digest=plan.digest,
                attached=False,
                isolated_collision=True,
            )
        )
        raw.read_entered = threading.Event()
        raw.read_release = threading.Event()
        provider = create_planning_read_provider(plan, raw)
        task: asyncio.Task[bytes] | None = None
        try:
            resource = await provider.resolve_geometry("geometry.box.mesh")
            assert raw.read_spans == []
            task = asyncio.create_task(asyncio.to_thread(resource.read))
            assert await asyncio.to_thread(raw.read_entered.wait, 2.0)
            raw.publish(
                _multi_entity_publication(
                    plan_digest=plan.digest,
                    sequence=2,
                    moving_x=0.1,
                    attached=False,
                    isolated_collision=True,
                )
            )
            _wait_until(lambda: provider.scene_state().sequence == 2)
            raw.read_release.set()
            payload = await asyncio.wait_for(task, 2.0)
            assert resource.descriptor.geometry_id == "geometry.box.mesh"
            assert payload == _MESH_BYTES
            resource.close()
        finally:
            raw.read_release.set()
            if task is not None and not task.done():
                task.cancel()
            provider.close()

    asyncio.run(scenario())


def test_resource_read_keeps_its_immutable_revision_during_catalog_change() -> None:
    async def scenario() -> None:
        plan = _planning_plan()
        initial = _multi_entity_publication(
            plan_digest=plan.digest,
            attached=False,
            isolated_collision=True,
        )
        raw = _LiveRawRoot(initial)
        raw.read_entered = threading.Event()
        raw.read_release = threading.Event()
        provider = create_planning_read_provider(plan, raw)
        task: asyncio.Task[bytes] | None = None
        try:
            resource = await provider.resolve_geometry("geometry.box.mesh")
            assert resource.descriptor.catalog_revision == 1
            task = asyncio.create_task(asyncio.to_thread(resource.read))
            assert await asyncio.to_thread(raw.read_entered.wait, 2.0)
            raw.publish(_box_removed(initial))
            _wait_until(lambda: provider.geometry_catalog().catalog_revision == 2)
            raw.read_release.set()
            assert await asyncio.wait_for(task, 2.0) == _MESH_BYTES
            assert resource.descriptor.catalog_revision == 1
            resource.close()
            assert raw.opened == {}
        finally:
            raw.read_release.set()
            if task is not None and not task.done():
                task.cancel()
            provider.close()

    asyncio.run(scenario())


def test_reset_terminates_streams_and_resource_leases_then_reprime_succeeds() -> None:
    async def scenario() -> None:
        plan = _planning_plan()
        raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
        provider = create_planning_read_provider(plan, raw)
        try:
            stream = provider.subscribe_scene(capacity=4)
            resource = await provider.resolve_geometry("geometry.box.mesh")
            raw.reset_to(
                _multi_entity_publication(
                    plan_digest=plan.digest,
                    generation=2,
                    sequence=1,
                )
            )
            marker = await stream.get_async(2.0)
            assert marker.resync_required is True
            provider.synchronize_generation(2, 2.0)
            assert provider.scene_state().generation == 2
            assert resource.closed is True
            with pytest.raises(SceneGeometryError) as revoked:
                _ = resource.descriptor
            assert revoked.value.code == SceneGeometryErrorCode.RESOURCE_LEASE_REVOKED.value
        finally:
            provider.close()

    asyncio.run(scenario())


def test_idle_mapper_reset_reprime_needs_no_raw_subscription() -> None:
    async def scenario() -> None:
        plan = _planning_plan()
        raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
        provider = create_planning_read_provider(plan, raw)
        try:
            resource = await provider.resolve_geometry("geometry.box.mesh")
            assert raw.subscriptions == []
            raw.reset_to(
                _multi_entity_publication(
                    plan_digest=plan.digest,
                    generation=2,
                    sequence=1,
                )
            )

            provider.synchronize_generation(2, 2.0)

            assert provider.scene_state().generation == 2
            assert raw.subscriptions == []
            assert resource.closed is True
            with pytest.raises(SceneGeometryError) as revoked:
                _ = resource.descriptor
            assert revoked.value.code == SceneGeometryErrorCode.RESOURCE_LEASE_REVOKED.value
        finally:
            provider.close()

    asyncio.run(scenario())


def test_broker_generation_sync_invalidates_old_grant_children_and_reuses_grant() -> None:
    async def scenario() -> None:
        plan = _planning_plan(
            plugins={
                "box": _broker_plugin(
                    "plugin://example/reset-reader",
                    bindings={"target": "objects.box"},
                    services=["scene.geometry", "scene.query"],
                )
            }
        )
        raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
        provider = create_planning_read_provider(plan, raw)
        _, runtime, control, _ = _roots(plan)
        runtime.prepare()
        broker = ServiceBroker(plan, runtime, control, planning_reads=provider)
        try:
            services = broker.grant(PluginBinding.from_plan(plan, "box"))
            scene = services.require("scene.query")
            geometry = services.require("scene.geometry")
            stream = scene.subscribe(capacity=4)
            resource = await geometry.resolve("geometry.box.mesh")
            batch = await geometry.resolve_many()
            assert tuple(item.geometry_id for item in batch.descriptors) == (
                "geometry.box.mesh",
            )
            raw.reset_to(
                _multi_entity_publication(
                    plan_digest=plan.digest,
                    generation=2,
                    sequence=1,
                )
            )
            broker.synchronize_planning_generation(2, 2.0)
            assert stream.closed is True
            assert resource.closed is True
            assert batch.closed is True
            assert scene.state().generation == 2
            replacement = await geometry.resolve("geometry.box.mesh")
            assert replacement.descriptor.generation == 2
            replacement_batch = await geometry.resolve_many()
            assert replacement_batch.descriptors[0].generation == 2
        finally:
            await broker.close("reset test cleanup")
            runtime.close()
            control.close()

    asyncio.run(scenario())


def test_provider_stream_resource_enforces_64_mib_and_multichunk_boundaries() -> None:
    total = GEOMETRY_RESOURCE_READ_LIMIT_BYTES + 8
    assert total % 12 == 0
    vertex_rows = total // 12 - 1
    digest = hashlib.sha256()
    digest.update(b"x" * GEOMETRY_RESOURCE_READ_LIMIT_BYTES)
    digest.update(b"x" * 8)
    descriptor = GeometryResourceLeaseDescriptor(
        _RUN_ID,
        "1" * 64,
        1,
        1,
        1,
        "2" * 64,
        "public-lease-token",
        "resource.large",
        "geometry.large",
        GeometryRepresentation.TRIANGLE_MESH,
        GeometryStorageKind.PROVIDER_STREAM,
        ScopedResourceLocator(GeometryLocatorScheme.PROVIDER_STREAM, "public-opaque-resource"),
        GeometryContentProfile.MESH_RAW_LE_V1,
        "m",
        GeometryAxisConvention(SignedGeometryAxis.POSITIVE_Z, SignedGeometryAxis.POSITIVE_X),
        MeshResourceSchema(
            GeometryDType.FLOAT32,
            (vertex_rows, 3),
            GeometryDType.UINT32,
            (1, 3),
        ),
        total,
        digest.hexdigest(),
    )
    raw_resource = _RawPlanningResource(
        "native-large-token",
        1,
        1,
        "9" * 64,
        1,
        "geometry.large",
        object(),
        descriptor.sha256,
        object(),
    )

    class PatternRaw:
        def __init__(self) -> None:
            self.spans: list[tuple[int, int]] = []
            self.closed = 0
            self.fail_integrity = False
            self.private_sidecars: list[weakref.ReferenceType[object]] = []

        class Sidecar:
            pass

        def read_resource(self, resource, offset=0, length=None, *, generation, timeout=None):
            del resource, generation, timeout
            if self.fail_integrity:
                sidecar = self.Sidecar()
                self.private_sidecars.append(weakref.ref(sidecar))
                nested = RuntimeError("NATIVE_SECRET_/private/vendor/mesh.usd", sidecar)
                error = _RawPlanningResourceError("integrity", "NATIVE_SECRET_/private/vendor/mesh.usd")
                error.sidecar = sidecar
                error.__cause__ = nested
                raise error
            assert type(length) is int
            self.spans.append((offset, length))
            return b"x" * length

        def close_resource(self, resource, *, generation, timeout=None):
            del resource, generation, timeout
            self.closed += 1

    raw = PatternRaw()
    resource = _ProviderStreamGeometryResource(
        descriptor=descriptor,
        raw=raw,
        resource=raw_resource,
        discard=lambda resource: None,
    )
    assert resource.read(0, 0) == b""
    first = resource.read(0, GEOMETRY_RESOURCE_READ_LIMIT_BYTES)
    second = resource.read(GEOMETRY_RESOURCE_READ_LIMIT_BYTES, 8)
    assert len(first) == GEOMETRY_RESOURCE_READ_LIMIT_BYTES
    assert second == b"x" * 8
    assert raw.spans == [
        (0, 0),
        (0, GEOMETRY_RESOURCE_READ_LIMIT_BYTES),
        (GEOMETRY_RESOURCE_READ_LIMIT_BYTES, 8),
    ]

    def capture_resource_failure(candidate):
        captured = None
        try:
            candidate.read(0, 1)
        except SceneGeometryError as error:
            captured = error
        candidate = None
        assert captured is not None
        return captured

    raw.fail_integrity = True
    captured = capture_resource_failure(resource)
    assert resource.closed is True
    resource = None
    gc.collect()
    assert captured is not None
    assert captured.code == SceneGeometryErrorCode.GEOMETRY_HASH_MISMATCH.value
    assert captured.message == "geometry resource read failed integrity validation"
    assert captured.__cause__ is None
    assert captured.__context__ is None
    assert "NATIVE_SECRET" not in repr(captured.args)
    assert "/private/" not in repr(captured.args)
    assert all(reference() is None for reference in raw.private_sidecars)
    traceback = captured.__traceback__
    while traceback is not None:
        values = tuple(traceback.tb_frame.f_locals.values())
        assert not any(isinstance(value, _RawPlanningResourceError) for value in values)
        assert not any(value is raw for value in values)
        traceback = traceback.tb_next
    assert raw.closed == 1


def test_broker_scopes_plugins_and_revokes_subscriptions_and_leases_independently() -> None:
    async def scenario() -> None:
        services = ["scene.geometry", "scene.query"]
        plan = _planning_plan(
            plugins={
                "box_a": _broker_plugin(
                    "plugin://example/box-a",
                    bindings={"target": "objects.box"},
                    services=services,
                ),
                "box_b": _broker_plugin(
                    "plugin://example/box-b",
                    bindings={"target": "objects.box"},
                    services=services,
                ),
                "robot": _broker_plugin(
                    "plugin://example/robot-reader",
                    bindings={"robot": "robots.arm"},
                    services=services,
                ),
            }
        )
        raw = _LiveRawRoot(
            _multi_entity_publication(
                plan_digest=plan.digest,
                attached=False,
                isolated_collision=True,
            )
        )
        provider = create_planning_read_provider(plan, raw)
        _, runtime, control, _ = _roots(plan)
        runtime.prepare()
        broker = ServiceBroker(plan, runtime, control, planning_reads=provider)
        try:
            box_a = broker.grant(PluginBinding.from_plan(plan, "box_a"))
            box_b = broker.grant(PluginBinding.from_plan(plan, "box_b"))
            robot = broker.grant(PluginBinding.from_plan(plan, "robot"))
            robot_scene = robot.require("scene.query")
            assert tuple(item.entity_id for item in robot_scene.catalog().entities) == (
                SIMULATOR_EFFECTIVE_ENTITY_ID,
                "robots.arm",
            )
            assert tuple(item.geometry_id for item in robot.require("scene.geometry").catalog().entries) == (
                "geometry.arm.hand",
                "geometry.ground",
            )
            with pytest.raises(SceneQueryError) as denied:
                robot_scene.catalog(SceneQuery(entity_ids=("objects.box",)))
            assert denied.value.code == SceneQueryErrorCode.ENTITY_OUT_OF_SCOPE.value

            stream_a = box_a.require("scene.query").subscribe(capacity=4)
            stream_b = box_b.require("scene.query").subscribe(capacity=4)
            resource_a = await box_a.require("scene.geometry").resolve("geometry.box.mesh")
            resource_b = await box_b.require("scene.geometry").resolve("geometry.box.mesh")
            await broker.revoke("box_a", "isolation test")
            assert stream_a.closed is True
            assert resource_a.closed is True
            assert stream_b.closed is False
            assert resource_b.read(0, 4) == _MESH_BYTES[:4]
            assert box_b.require("scene.query").state().generation == 1
            with pytest.raises(SceneGeometryError) as denied_geometry:
                await robot.require("scene.geometry").resolve("geometry.box.mesh")
            assert denied_geometry.value.code == SceneGeometryErrorCode.ENTITY_OUT_OF_SCOPE.value
        finally:
            await broker.close("isolation cleanup")
            runtime.close()
            control.close()
        assert provider.closed is True
        assert raw.closed is False

    asyncio.run(scenario())


def test_peer_revoke_and_publication_preserve_surviving_scope_for_100_cycles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        services = ["scene.geometry", "scene.query"]
        plan = _planning_plan(
            plugins={
                "box_a": _broker_plugin(
                    "plugin://example/box-a",
                    bindings={"target": "objects.box"},
                    services=services,
                ),
                "box_b": _broker_plugin(
                    "plugin://example/box-b",
                    bindings={"target": "objects.box"},
                    services=services,
                ),
            }
        )
        for cycle in range(100):
            raw = _LiveRawRoot(
                _multi_entity_publication(
                    plan_digest=plan.digest,
                    attached=False,
                    isolated_collision=True,
                )
            )
            provider = create_planning_read_provider(plan, raw)
            _, runtime, control, _ = _roots(plan)
            runtime.prepare()
            broker = ServiceBroker(plan, runtime, control, planning_reads=provider)
            publisher: threading.Thread | None = None
            try:
                box_a = broker.grant(PluginBinding.from_plan(plan, "box_a"))
                box_b = broker.grant(PluginBinding.from_plan(plan, "box_b"))
                scene_a = box_a.require("scene.query")
                scene_b = box_b.require("scene.query")
                geometry_a = box_a.require("scene.geometry")
                geometry_b = box_b.require("scene.geometry")
                stream_a = scene_a.subscribe(capacity=4)
                stream_b = scene_b.subscribe(capacity=4)
                original_close = type(stream_a).close
                resource_a, resource_b = await asyncio.gather(
                    geometry_a.resolve("geometry.box.mesh"),
                    geometry_b.resolve("geometry.box.mesh"),
                )

                raw.publish(
                    _multi_entity_publication(
                        plan_digest=plan.digest,
                        sequence=2,
                        moving_x=0.1,
                        attached=False,
                        isolated_collision=True,
                    )
                )
                first_a, first_b = await asyncio.gather(
                    stream_a.get_async(2.0),
                    stream_b.get_async(2.0),
                )
                assert first_a.sequence == first_b.sequence == 2

                close_entered = threading.Event()
                publication_finished = threading.Event()
                publication_failures: list[BaseException] = []

                def close_during_race(
                    subscription: _MappedSubscription[SceneDelta],
                    target: object = stream_a,
                    entered: threading.Event = close_entered,
                    finished: threading.Event = publication_finished,
                    cycle_index: int = cycle,
                ) -> None:
                    if subscription is target:
                        entered.set()
                        assert finished.wait(2.0), f"publication did not overlap revoke in cycle {cycle_index}"
                    original_close(subscription)

                def publish_survivor_update(
                    entered: threading.Event = close_entered,
                    finished: threading.Event = publication_finished,
                    failures: list[BaseException] = publication_failures,
                    raw_root: _LiveRawRoot = raw,
                    cycle_index: int = cycle,
                ) -> None:
                    try:
                        if not entered.wait(2.0):
                            raise AssertionError(f"scope-A close did not start in cycle {cycle_index}")
                        raw_root.publish(
                            _multi_entity_publication(
                                plan_digest=plan.digest,
                                sequence=3,
                                moving_x=0.2,
                                attached=False,
                                isolated_collision=True,
                            )
                        )
                    except BaseException as error:
                        failures.append(error)
                    finally:
                        finished.set()

                surviving_update = asyncio.create_task(stream_b.get_async(2.0))
                with monkeypatch.context() as race_patch:
                    race_patch.setattr(type(stream_a), "close", close_during_race)
                    publisher = threading.Thread(
                        target=publish_survivor_update,
                        name=f"planning-race-publisher:{cycle}",
                    )
                    publisher.start()
                    await broker.revoke("box_a", "scope-A terminal revoke")
                    publisher.join(timeout=2.0)
                    assert not publisher.is_alive()
                    assert publication_failures == []
                second_b = await surviving_update

                assert second_b.sequence == 3
                assert second_b.resync_required is False
                assert stream_a.closed is True
                assert resource_a.closed is True
                assert stream_b.closed is False
                assert resource_b.closed is False
                assert resource_b.read(0, 4) == _MESH_BYTES[:4]
                assert scene_b.state().sequence == 3
            finally:
                if publisher is not None:
                    publisher.join(timeout=2.0)
                await broker.close("race-cycle cleanup")
                runtime.close()
                control.close()
            assert provider.closed is True
            assert raw.opened == {}
            assert all(subscription._closed for subscription in raw.subscriptions)

    asyncio.run(scenario())


def test_bound_robot_scope_includes_attachment_and_interacting_collision_closure() -> None:
    async def scenario() -> None:
        plan = _planning_plan(
            plugins={
                "robot": _broker_plugin(
                    "plugin://example/collision-closure-reader",
                    bindings={"robot": "robots.arm"},
                    services=["scene.geometry", "scene.query"],
                )
            }
        )
        raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
        provider = create_planning_read_provider(plan, raw)
        _, runtime, control, _ = _roots(plan)
        runtime.prepare()
        broker = ServiceBroker(plan, runtime, control, planning_reads=provider)
        try:
            services = broker.grant(PluginBinding.from_plan(plan, "robot"))
            assert {item.entity_id for item in services.require("scene.query").catalog().entities} == {
                "articulations.fridge",
                SIMULATOR_EFFECTIVE_ENTITY_ID,
                "objects.box",
                "robots.arm",
            }
            assert {item.geometry_id for item in services.require("scene.geometry").catalog().entries} == {
                "geometry.arm.hand",
                "geometry.box.mesh",
                "geometry.fridge.door",
                "geometry.ground",
            }
        finally:
            await broker.close("collision closure cleanup")
            runtime.close()
            control.close()

    asyncio.run(scenario())


class _EasyVerticalBackend:
    def __init__(self) -> None:
        self.tick = 0
        self.closed = False

    def prepare(self, plan, *, seed):
        del plan, seed
        return BackendTick(0, 0.0)

    def reset(self, *, seed):
        del seed
        self.tick = 0
        return BackendTick(0, 0.0)

    def step(self):
        self.tick += 1
        return BackendTick(self.tick, self.tick / 100.0)

    def read_observation(self, entity_id, provider_key):
        raise AssertionError((entity_id, provider_key))

    def close(self) -> None:
        self.closed = True


class _EasyVerticalCapabilities:
    def resolve(self, resource):
        key = (resource.entity_id.value, resource.group.value)
        axes = {
            ("articulations.fridge", "door"): ("joint.fridge.hinge",),
            ("robots.arm", "arm"): ("joint.arm",),
            ("robots.arm", "gripper"): ("joint.arm",),
        }[key]
        return ResourceCapability(
            resource,
            frozenset({"joint.position@1"}),
            frozenset({"joint.passthrough@1"}),
            100.0,
            axis_units={"joint.position@1": {axis: frozenset({"rad"}) for axis in axes}},
            ordered_axes={"joint.position@1": axes},
        )


class _EasyVerticalDependency:
    def __init__(self, provider) -> None:
        self.provider = provider

    def current(self, *, generation, scopes):
        expected_scopes, dependency = _world_dependency(
            self.provider.capture_composite(),
            profile="collision-aware",
        )
        assert generation == dependency.generation
        requested = tuple(scopes)
        assert set(requested).issubset(expected_scopes)
        return type(dependency)(
            dependency.generation,
            dependency.scene_revision,
            dependency.collision_revision,
            tuple(item for item in dependency.scoped_revisions if item[0] in requested),
        )


class _EasyVerticalActuation:
    def __init__(self) -> None:
        self.frames = []
        self.terminals = []
        self.converged = False
        self.convergence_checks = 0

    def apply_control(self, frame) -> None:
        self.frames.append(frame)

    def apply_terminal(self, resources, policy) -> None:
        self.terminals.append((resources, policy))

    def controller_converged(self, controller, resource) -> bool:
        del controller, resource
        self.convergence_checks += 1
        return self.converged


def _converging_passthrough_registry() -> ControllerRegistry:
    spaces = CommandSpaceRegistry.with_builtins()
    registry = ControllerRegistry(
        spaces,
        (
            PassthroughController(
                ControllerDescriptor(
                    controller_id=ControllerId("joint.passthrough@1"),
                    command_spaces=frozenset(
                        {
                            CommandSpaceId("joint.position@1"),
                            CommandSpaceId("joint.trajectory_point@1"),
                        }
                    ),
                    terminal_policies=frozenset({TerminalPolicy.HOLD, TerminalPolicy.ZERO}),
                    supports_convergence=True,
                )
            ),
        ),
    )
    registry.seal()
    return registry


def _easy_vertical(
    *,
    supports_convergence: bool = False,
    controller_done_max_settle_ticks: int = 120,
):
    plugin = _broker_plugin(
        "plugin://example/rulebased",
        role="control_producer",
        bindings={
            "appliance": "articulations.fridge",
            "robot": "robots.arm",
        },
        control={"appliance": ["door"], "robot": ["arm", "gripper"]},
        services=["control", "control.targets", "planning.capture"],
    )
    plan = _planning_plan(
        plugins={"rulebased": plugin},
        precedence=["rulebased"],
    )
    raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
    provider = create_planning_read_provider(plan, raw)
    backend = _EasyVerticalBackend()
    actuation = _EasyVerticalActuation()
    holder: dict[str, RuntimeKernel] = {}
    executor = ControlChunkExecutor(
        _RUN_ID,
        controller_registry=(
            _converging_passthrough_registry() if supports_convergence else default_passthrough_registry()
        ),
        dependency_provider=_EasyVerticalDependency(provider),
        plan_digest=plan.digest,
        capability_provider=_EasyVerticalCapabilities(),
        authority_submitter=lambda command, **kwargs: holder["kernel"].submit_authority(command, **kwargs),
        options=ControlChunkExecutorOptions(
            controller_done_max_settle_ticks=controller_done_max_settle_ticks,
        ),
    )
    kernel = RuntimeKernel(
        plan,
        backend,
        run_id=_RUN_ID,
        authority_participants=(ControlAuthorityDriver(executor, actuation).participant_spec(),),
    )
    holder["kernel"] = kernel
    runtime = RuntimeService(kernel)
    control = ControlService(executor)
    control.start(timeout=1.0)
    runtime.prepare(timeout=1.0)
    runtime.start(timeout=1.0)
    runtime.pause(timeout=1.0)
    paused = runtime.snapshot
    raw.publish(_at_runtime_snapshot(raw.snapshot(), paused))
    _wait_until(
        lambda: provider.capture_composite().scene_state.sequence == 2,
        timeout=1.0,
    )
    broker = ServiceBroker(plan, runtime, control, planning_reads=provider)
    binding = PluginBinding.from_plan(plan, "rulebased")
    services = broker.grant(binding)
    client = PluginClient(PluginRuntimeContext(_RUN_ID, plan.digest, binding, services))
    return {
        "actuation": actuation,
        "backend": backend,
        "broker": broker,
        "client": client,
        "control": control,
        "executor": executor,
        "plan": plan,
        "provider": provider,
        "raw": raw,
        "runtime": runtime,
    }


async def _close_easy_vertical(vertical) -> None:
    await asyncio.wait_for(vertical["client"].close(), 1.0)
    await asyncio.wait_for(
        vertical["broker"].close("easy vertical cleanup"),
        1.0,
    )
    vertical["runtime"].close(timeout=1.0)
    vertical["control"].close(timeout=1.0)


async def _wait_for_queued(executor, count: int = 1) -> None:
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if executor.queued_chunk_count == count:
            return
        await asyncio.sleep(0.001)
    raise AssertionError("control chunk was not queued before the deadline")


async def _wait_async(predicate, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.001)
    raise AssertionError("async condition did not become true before the deadline")


def _refresh_easy_planning(vertical) -> None:
    publication = _at_runtime_snapshot(
        vertical["raw"].snapshot(),
        vertical["runtime"].snapshot,
    )
    vertical["raw"].publish(publication)
    _wait_until(
        lambda: vertical["provider"].capture_composite().scene_state.sequence == publication.sequence,
        timeout=1.0,
    )


def test_collision_aware_grant_can_downgrade_one_capture_to_static() -> None:
    async def scenario() -> None:
        vertical = _easy_vertical()
        client = vertical["client"]
        collision_capture = None
        collision_peer = None
        static_capture = None
        revalidation = None
        try:
            _refresh_easy_planning(vertical)
            collision_capture = await asyncio.wait_for(
                client.capture(
                    "robot",
                    "arm",
                    ee="ee",
                    geometry=None,
                    timeout=0.5,
                ),
                1.0,
            )
            collision_view = collision_capture.view.planning
            assert collision_view.profile == "collision-aware"
            assert collision_view.geometry_catalog is not None
            assert collision_view.geometry_transforms is not None
            assert collision_view.geometry_resources
            assert collision_view.dependency_scope_universe
            collision_batch = await collision_capture.resolve_many(timeout=0.5)
            assert tuple(item.geometry_id for item in collision_batch.descriptors) == (
                "geometry.box.mesh",
            )
            assert collision_batch.read("geometry.box.mesh", 0, 0) == b""
            collision_peer = await asyncio.wait_for(
                client.capture(
                    "robot",
                    "arm",
                    ee="ee",
                    geometry=True,
                    timeout=0.5,
                ),
                1.0,
            )
            assert (
                collision_peer.view.planning.geometry_resources
                is collision_view.geometry_resources
            )
            await collision_peer.close()
            collision_peer = None
            await collision_capture.close()
            collision_capture = None

            static_capture = await asyncio.wait_for(
                client.capture(
                    "robot",
                    "arm",
                    ee="ee",
                    geometry=False,
                    timeout=0.5,
                ),
                1.0,
            )
            static_view = static_capture.view.planning
            target = static_capture.view.single
            assert static_view.profile == "static"
            assert static_view.geometry_catalog is None
            assert static_view.geometry_transforms is None
            assert static_view.geometry_resources == ()
            static_batch = await static_capture.resolve_many(timeout=0.5)
            assert static_batch.descriptors == ()
            assert static_view.dependency_scope_universe == ()
            assert static_view.dependency.collision_revision == "collision.static"
            assert (target.actor, target.entity_id, target.group) == (
                "robot",
                "robots.arm",
                "arm",
            )
            assert target.joint_ids == ("joint.arm",)
            assert target.world_T_ee is not None

            revalidation = await asyncio.wait_for(
                static_capture._lease.revalidate(
                    expected_motion_entities=(),
                    timeout=0.5,
                ),
                1.0,
            )
            assert revalidation.result.profile == "static"
            assert revalidation.validated_at.profile == "static"
            assert revalidation.validated_at.geometry_catalog is None
            assert revalidation.validated_at.geometry_transforms is None
            assert revalidation.validated_at.geometry_resources == ()
            assert revalidation.submission is not None
        finally:
            if revalidation is not None:
                await revalidation.close()
            if static_capture is not None:
                await static_capture.close()
            if collision_capture is not None:
                await collision_capture.close()
            if collision_peer is not None:
                await collision_peer.close()
            await _close_easy_vertical(vertical)
        assert planning_submission_record_count() == 0
        assert vertical["runtime"].authority_thread_alive is False
        assert vertical["executor"].live_session_count == 0
        assert vertical["raw"].opened == {}

    asyncio.run(asyncio.wait_for(scenario(), 3.0))


async def _start_easy_path(vertical, actor: str, group: str, values: tuple[float, ...]):
    _refresh_easy_planning(vertical)
    capture = await asyncio.wait_for(
        vertical["client"].capture(
            actor,
            group,
            ee="ee" if group == "arm" else None,
            geometry=True,
            timeout=0.5,
        ),
        1.0,
    )
    task = asyncio.create_task(
        vertical["client"].control.joints(
            tuple((value,) for value in values),
            source=capture,
            dt=0.01,
            expected_motion_entities=("robots.arm",),
            timeout=2.0,
        )
    )
    await _wait_for_queued(vertical["executor"])
    return task


def test_rulebased_easy_client_real_broker_multitrack_blocking_vertical() -> None:
    async def scenario() -> None:
        vertical = _easy_vertical()
        client = vertical["client"]
        runtime = vertical["runtime"]
        try:
            capture = await asyncio.wait_for(
                client.capture_many(
                    (
                        CaptureTarget("robot", "arm", "ee"),
                        CaptureTarget("appliance", "door"),
                    ),
                    geometry=True,
                    timeout=_LIVE_CAPTURE_TIMEOUT_S,
                ),
                _LIVE_CAPTURE_WATCHDOG_S,
            )
            robot = capture.view.target("robot", "arm")
            appliance = capture.view.target("appliance", "door")
            assert robot.joint_ids == ("joint.arm",)
            assert robot.positions == (0.0,)
            assert robot.world_T_ee is not None
            assert appliance.joint_ids == ("joint.fridge.hinge",)
            assert {item.geometry_id for item in capture.view.geometry.entries} == {
                "geometry.arm.hand",
                "geometry.box.mesh",
                "geometry.fridge.door",
                "geometry.ground",
            }
            mesh_ref = next(
                item for item in capture.view.planning.geometry_resources if item.geometry_id == "geometry.box.mesh"
            )
            mesh = await asyncio.wait_for(capture.resolve(mesh_ref, timeout=0.5), 1.0)
            assert mesh.read() == _MESH_BYTES
            mesh_batch = await asyncio.wait_for(capture.resolve_many(timeout=0.5), 1.0)
            assert tuple(item.geometry_id for item in mesh_batch.descriptors) == (
                "geometry.box.mesh",
            )
            assert mesh_batch.read("geometry.box.mesh") == _MESH_BYTES
            reads = mesh_batch.read_many(
                (
                    GeometryResourceReadRequest("geometry.box.mesh", 0, 8),
                    GeometryResourceReadRequest("geometry.box.mesh", 0, 8),
                )
            )
            assert tuple(item.data for item in reads) == (_MESH_BYTES[:8], _MESH_BYTES[:8])
            assert vertical["raw"].batch_read_calls == 1

            tick_before_planning = runtime.snapshot.tick
            await asyncio.sleep(0.02)
            ee_delta_x = 0.1
            paths = (
                JointPath(
                    "robot",
                    "arm",
                    (robot.positions, (robot.positions[0] + 2.0 * ee_delta_x,)),
                ),
                JointPath(
                    "appliance",
                    "door",
                    (appliance.positions, (appliance.positions[0] + 0.4,)),
                ),
            )
            assert runtime.snapshot.tick == tick_before_planning

            control_task = asyncio.create_task(
                client.control.joints_many(
                    paths,
                    source=capture,
                    dt=0.01,
                    expected_motion_entities=(
                        "articulations.fridge",
                        "robots.arm",
                    ),
                    timeout=2.0,
                )
            )
            await _wait_for_queued(vertical["executor"])
            runtime.single_step(timeout=1.0)
            runtime.single_step(timeout=1.0)
            result = await asyncio.wait_for(control_task, 1.0)

            assert result.ok is True
            assert result.status is PluginControlStatus.SUCCEEDED
            assert {(item.actor, item.group) for item in result.track_results} == {
                ("appliance", "door"),
                ("robot", "arm"),
            }
            assert len(vertical["actuation"].frames) == 2
            assert all(len(frame.commands) == 2 for frame in vertical["actuation"].frames)
            assert vertical["actuation"].convergence_checks == 0
            assert mesh.closed is True
            assert mesh_batch.closed is True
            assert len(vertical["raw"].opened) == 1
        finally:
            await _close_easy_vertical(vertical)
        assert vertical["backend"].closed is True
        assert vertical["provider"].closed is True
        assert vertical["runtime"].authority_thread_alive is False
        assert vertical["runtime"].mailbox_size == 0
        assert vertical["executor"].closed is True
        assert vertical["executor"].live_session_count == 0
        assert vertical["executor"].queued_chunk_count == 0
        assert vertical["executor"].active_chunk_count == 0
        assert vertical["raw"].opened == {}
        assert all(subscription._closed for subscription in vertical["raw"].subscriptions)
        assert planning_submission_record_count() == 0

    asyncio.run(asyncio.wait_for(scenario(), _LIVE_SCENARIO_WATCHDOG_S))


def test_easy_joint_control_option_waits_for_controller_convergence() -> None:
    async def scenario() -> None:
        vertical = _easy_vertical(supports_convergence=True)
        client = vertical["client"]
        runtime = vertical["runtime"]
        actuation = vertical["actuation"]
        try:
            _refresh_easy_planning(vertical)
            capture = await client.capture(
                "robot",
                "arm",
                geometry=True,
                timeout=_LIVE_CAPTURE_TIMEOUT_S,
            )
            target = capture.view.single
            execution = next(
                item for item in target.descriptor.controller_executions if item.controller_id == target.controller_id
            )
            assert execution.supports_convergence is True

            control_task = asyncio.create_task(
                client.control.joints(
                    (target.positions, (0.2,)),
                    source=capture,
                    dt=0.01,
                    expected_motion_entities=("robots.arm",),
                    wait_until_settled=True,
                    timeout=2.0,
                )
            )
            await _wait_for_queued(vertical["executor"])
            runtime.single_step(timeout=1.0)
            runtime.single_step(timeout=1.0)
            await asyncio.sleep(0)
            assert control_task.done() is False
            assert actuation.convergence_checks == 1

            actuation.converged = True
            runtime.single_step(timeout=1.0)
            result = await asyncio.wait_for(control_task, 1.0)
            assert result.status is PluginControlStatus.SUCCEEDED
            assert result.raw.terminal is not None
            assert result.raw.terminal.reason_code == "control.controller_converged"
            assert actuation.convergence_checks == 2
        finally:
            await _close_easy_vertical(vertical)

    asyncio.run(asyncio.wait_for(scenario(), _LIVE_SCENARIO_WATCHDOG_S))


def test_easy_joint_control_failure_message_preserves_terminal_reason_code() -> None:
    async def scenario() -> None:
        vertical = _easy_vertical(
            supports_convergence=True,
            controller_done_max_settle_ticks=3,
        )
        try:
            _refresh_easy_planning(vertical)
            capture = await vertical["client"].capture(
                "robot",
                "arm",
                geometry=True,
                timeout=_LIVE_CAPTURE_TIMEOUT_S,
            )
            target = capture.view.single
            control_task = asyncio.create_task(
                vertical["client"].control.joints(
                    (target.positions, (0.2,)),
                    source=capture,
                    dt=0.01,
                    expected_motion_entities=("robots.arm",),
                    wait_until_settled=True,
                    timeout=2.0,
                )
            )
            await _wait_for_queued(vertical["executor"])
            for _ in range(8):
                vertical["runtime"].single_step(timeout=1.0)
                await asyncio.sleep(0)
                if control_task.done():
                    break
            result = await asyncio.wait_for(control_task, 1.0)
            assert result.status is PluginControlStatus.CONTROL_FAILED
            assert result.raw.terminal is not None
            assert result.raw.terminal.reason_code == "control.controller_settle_timeout"
            assert result.message == "control finished with failed: control.controller_settle_timeout"
        finally:
            await _close_easy_vertical(vertical)

    asyncio.run(asyncio.wait_for(scenario(), _LIVE_SCENARIO_WATCHDOG_S))


def test_easy_joint_control_rejects_non_boolean_settle_option_without_consuming_capture() -> None:
    async def scenario() -> None:
        vertical = _easy_vertical(supports_convergence=True)
        capture = None
        try:
            _refresh_easy_planning(vertical)
            capture = await vertical["client"].capture(
                "robot",
                "arm",
                geometry=True,
                timeout=_LIVE_CAPTURE_TIMEOUT_S,
            )
            with pytest.raises(PluginClientError) as caught:
                await vertical["client"].control.joints(
                    (capture.view.single.positions, (0.2,)),
                    source=capture,
                    dt=0.01,
                    wait_until_settled=1,  # type: ignore[arg-type]
                    timeout=1.0,
                )
            assert caught.value.code == "INVALID_INPUT"
            assert capture.closed is False
            assert vertical["actuation"].frames == []
        finally:
            if capture is not None and not capture.closed:
                await capture.close()
            await _close_easy_vertical(vertical)

    asyncio.run(asyncio.wait_for(scenario(), _LIVE_SCENARIO_WATCHDOG_S))


def test_model_easy_client_same_session_preempts_exactly_after_twenty_of_forty_frames() -> None:
    async def scenario() -> None:
        vertical = _easy_vertical()
        runtime = vertical["runtime"]
        results = []
        try:
            paths = tuple(tuple(chunk * 0.2 + frame * 0.001 for frame in range(40)) for chunk in range(4))
            current = await _start_easy_path(vertical, "robot", "arm", paths[0])
            for _ in range(20):
                runtime.single_step(timeout=0.5)

            for path in paths[1:]:
                challenger = await _start_easy_path(vertical, "robot", "arm", path)
                runtime.single_step(timeout=0.5)
                results.append(await asyncio.wait_for(current, 0.5))
                current = challenger
                for _ in range(19):
                    runtime.single_step(timeout=0.5)

            for _ in range(20):
                runtime.single_step(timeout=0.5)
            results.append(await asyncio.wait_for(current, 0.5))

            gripper = await _start_easy_path(vertical, "robot", "gripper", (0.01, 0.02))
            runtime.single_step(timeout=0.5)
            runtime.single_step(timeout=0.5)
            gripper_result = await asyncio.wait_for(gripper, 0.5)

            assert tuple(result.status for result in results) == (
                PluginControlStatus.CONTROL_PREEMPTED,
                PluginControlStatus.CONTROL_PREEMPTED,
                PluginControlStatus.CONTROL_PREEMPTED,
                PluginControlStatus.SUCCEEDED,
            )
            assert tuple(result.track_results[0].applied_frames for result in results) == (
                20,
                20,
                20,
                40,
            )
            assert tuple(result.track_results[0].final_frame_index for result in results) == (
                19,
                19,
                19,
                39,
            )
            assert gripper_result.status is PluginControlStatus.SUCCEEDED
            assert gripper_result.track_results[0].applied_frames == 2

            applied_indices: dict[str, list[int]] = {}
            for event in vertical["executor"].events:
                if event.kind is not ControlEventKind.FRAME_APPLIED:
                    continue
                indices = event.details.get("new_frames", ())
                applied_indices.setdefault(event.chunk_id, []).extend(frame_index for _, frame_index in indices)
            for result, expected in zip(
                results,
                (tuple(range(20)), tuple(range(20)), tuple(range(20)), tuple(range(40))),
                strict=True,
            ):
                assert tuple(applied_indices[result.chunk_id]) == expected
            assert all(index < 20 for result in results[:3] for index in applied_indices[result.chunk_id])
        finally:
            await _close_easy_vertical(vertical)
        assert vertical["runtime"].authority_thread_alive is False
        assert vertical["executor"].closed is True
        assert vertical["executor"].live_session_count == 0
        assert vertical["executor"].queued_chunk_count == 0
        assert vertical["executor"].active_chunk_count == 0
        assert vertical["raw"].opened == {}
        assert planning_submission_record_count() == 0

    asyncio.run(asyncio.wait_for(scenario(), 5.0))


def test_planning_submission_registry_rejects_forged_reused_wrong_identity_and_scope() -> None:
    plan_digest = "a" * 64
    other_plan_digest = "b" * 64
    baseline = _broker_chunk()
    expected_motion = ("robots.franka",)
    expected_resources = baseline.resources

    def handle(ordinal: int, *, expires_at: int | None = None) -> PlanningSubmissionHandle:
        return PlanningSubmissionHandle(
            "fastsim-planning-submission/1",
            f"planning-submit-{ordinal:08d}",
            baseline.run_id,
            baseline.generation,
            "rulebased",
            baseline.session_id,
            time.monotonic_ns() + 1_000_000_000 if expires_at is None else expires_at,
        )

    def validate(candidate) -> None:
        if candidate.resources != expected_resources:
            raise ControlValidationError("planning resource set differs")
        if candidate.provenance.details.get("expected_motion_entities") != expected_motion:
            raise ControlValidationError("planning expected-motion set differs")

    valid_chunk = replace(
        baseline,
        provenance=ControlProvenance(
            "tests",
            "v1",
            "trace-planning",
            {"expected_motion_entities": expected_motion},
        ),
    )
    assert planning_submission_record_count() == 0

    original = handle(1)
    register_planning_submission(original, plan_digest, validate)
    forged = replace(original, handle_id="planning-submit-forged")
    with pytest.raises(ControlValidationError, match="unknown or already consumed"):
        consume_planning_submission(forged, valid_chunk, plan_digest=plan_digest)
    revoke_planning_submission(original)

    wrong_run = handle(2)
    register_planning_submission(wrong_run, plan_digest, validate)
    with pytest.raises(ControlValidationError, match="authority identity"):
        consume_planning_submission(
            wrong_run,
            replace(
                valid_chunk,
                run_id="run-wrong",
                observation=replace(valid_chunk.observation, run_id="run-wrong"),
            ),
            plan_digest=plan_digest,
        )

    wrong_plan = handle(3)
    register_planning_submission(wrong_plan, plan_digest, validate)
    with pytest.raises(ControlValidationError, match="different ExecutionPlan"):
        consume_planning_submission(
            wrong_plan,
            valid_chunk,
            plan_digest=other_plan_digest,
        )

    wrong_entity = handle(4)
    register_planning_submission(wrong_entity, plan_digest, validate)
    with pytest.raises(ControlValidationError, match="expected-motion"):
        consume_planning_submission(
            wrong_entity,
            replace(
                valid_chunk,
                provenance=ControlProvenance(
                    "tests",
                    "v1",
                    "trace-wrong-entity",
                    {"expected_motion_entities": ("objects.box",)},
                ),
            ),
            plan_digest=plan_digest,
        )

    wrong_resource = handle(5)
    register_planning_submission(wrong_resource, plan_digest, validate)
    foreign_track = replace(
        valid_chunk.tracks[0],
        resource=replace(valid_chunk.tracks[0].resource, entity_id="robots.other"),
    )
    with pytest.raises(ControlValidationError, match="resource set"):
        consume_planning_submission(
            wrong_resource,
            replace(valid_chunk, tracks=(foreign_track,)),
            plan_digest=plan_digest,
        )

    expired = handle(6, expires_at=1)
    register_planning_submission(expired, plan_digest, validate)
    with pytest.raises(ControlValidationError, match="expired"):
        consume_planning_submission(expired, valid_chunk, plan_digest=plan_digest)

    revoked = handle(7)
    register_planning_submission(revoked, plan_digest, validate)
    revoke_planning_submission(revoked)
    with pytest.raises(ControlValidationError, match="unknown or already consumed"):
        consume_planning_submission(revoked, valid_chunk, plan_digest=plan_digest)

    single_use = handle(8)
    register_planning_submission(single_use, plan_digest, validate)
    consume_planning_submission(single_use, valid_chunk, plan_digest=plan_digest)
    with pytest.raises(ControlValidationError, match="unknown or already consumed"):
        consume_planning_submission(single_use, valid_chunk, plan_digest=plan_digest)
    assert planning_submission_record_count() == 0


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("run_id", "run-other"),
        ("plan_digest", "e" * 64),
        ("provider_id", "provider.other"),
        ("world_id", "world.other"),
        ("environment_index", 1),
        ("validated_publication_sha256", "f" * 64),
        ("validated_raw_sequence", 999),
        ("expected_motion_entities", ("objects.box",)),
    ),
)
def test_real_capture_handle_exactly_binds_plan_provider_revision_and_expected_motion(
    field: str,
    value: object,
) -> None:
    async def scenario() -> None:
        vertical = _easy_vertical()
        capture = None
        revalidation = None
        try:
            capture = await asyncio.wait_for(
                vertical["client"].capture(
                    "robot",
                    "arm",
                    ee="ee",
                    geometry=True,
                    timeout=_LIVE_CAPTURE_TIMEOUT_S,
                ),
                _LIVE_CAPTURE_WATCHDOG_S,
            )
            revalidation = await asyncio.wait_for(
                capture._lease.revalidate(
                    expected_motion_entities=("robots.arm",),
                    timeout=0.5,
                ),
                1.0,
            )
            path = JointPath(
                "robot",
                "arm",
                ((0.0,), (0.1,)),
                (0.0, 0.01),
            )
            chunk = vertical["client"]._encode_chunk(
                (path,),
                capture.view,
                revalidation,
            )
            planning_details = dict(chunk.provenance.details["fastsim.planning_dependency"])
            planning_details[field] = value
            tampered = replace(
                chunk,
                provenance=ControlProvenance(
                    chunk.provenance.producer,
                    chunk.provenance.producer_version,
                    chunk.provenance.trace_id,
                    {"fastsim.planning_dependency": planning_details},
                ),
            )
            with pytest.raises(ControlValidationError, match="planning submission validation failed"):
                consume_planning_submission(
                    revalidation.submission,
                    tampered,
                    plan_digest=vertical["plan"].digest,
                )
        finally:
            if revalidation is not None:
                await revalidation.close()
            if capture is not None:
                await capture.close()
            await _close_easy_vertical(vertical)
        assert planning_submission_record_count() == 0
        assert vertical["runtime"].authority_thread_alive is False
        assert vertical["executor"].live_session_count == 0
        assert vertical["raw"].opened == {}

    asyncio.run(asyncio.wait_for(scenario(), _LIVE_SCENARIO_WATCHDOG_S))


@pytest.mark.parametrize("failure", ("world_stale", "future_observation", "entity_scope", "timeout"))
def test_rulebased_easy_client_errors_are_bounded_and_leave_no_resources(failure: str) -> None:
    async def scenario() -> None:
        vertical = _easy_vertical()
        runtime = vertical["runtime"]
        try:
            capture = await asyncio.wait_for(
                vertical["client"].capture(
                    "robot",
                    "arm",
                    ee="ee",
                    geometry=True,
                    timeout=0.5,
                ),
                1.0,
            )
            mesh_ref = next(
                item for item in capture.view.planning.geometry_resources if item.geometry_id == "geometry.box.mesh"
            )
            mesh = await asyncio.wait_for(capture.resolve(mesh_ref, timeout=0.5), 1.0)

            if failure == "world_stale":
                current = vertical["raw"].snapshot()
                changed = _multi_entity_publication(
                    plan_digest=vertical["plan"].digest,
                    sequence=current.sequence + 1,
                    moving_x=0.25,
                )
                changed = _at_runtime_snapshot(
                    replace(
                        changed,
                        sequence=current.sequence,
                        state=replace(changed.state, sequence=current.sequence),
                    ),
                    runtime.snapshot,
                )
                vertical["raw"].publish(changed)
                _wait_until(
                    lambda: vertical["provider"].capture_composite().scene_state.sequence == changed.sequence,
                    timeout=1.0,
                )
                timeout = 0.5
                expected = PluginControlStatus.CAPTURE_STALE
                motion = ("robots.arm",)
            elif failure == "future_observation":
                current = vertical["raw"].snapshot()
                future_runtime = replace(
                    runtime.snapshot,
                    tick=runtime.snapshot.tick + 1,
                    sim_time_seconds=runtime.snapshot.sim_time_seconds + 0.01,
                )
                future = _at_runtime_snapshot(current, future_runtime)
                vertical["raw"].publish(future)
                _wait_until(
                    lambda: vertical["provider"].capture_composite().scene_state.sequence == future.sequence,
                    timeout=1.0,
                )
                timeout = 0.5
                expected = PluginControlStatus.CONTROL_REJECTED
                motion = ("robots.arm",)
            elif failure == "entity_scope":
                timeout = 0.5
                expected = PluginControlStatus.CONTROL_REJECTED
                motion = ("objects.box",)
            else:
                timeout = 0.05
                expected = PluginControlStatus.CONTROL_TIMEOUT
                motion = ("robots.arm",)

            result = await asyncio.wait_for(
                vertical["client"].control.joints(
                    ((0.0,), (0.1,)),
                    source=capture,
                    dt=0.01,
                    expected_motion_entities=motion,
                    timeout=timeout,
                ),
                1.0,
            )
            assert result.status is expected
            if failure == "timeout":
                await _wait_async(
                    lambda: (
                        mesh.closed
                        and vertical["executor"].queued_chunk_count == 0
                        and vertical["executor"].active_chunk_count == 0
                    ),
                    timeout=1.0,
                )
            assert mesh.closed is True
            assert vertical["actuation"].frames == []
        finally:
            await _close_easy_vertical(vertical)
        assert vertical["runtime"].authority_thread_alive is False
        assert vertical["executor"].closed is True
        assert vertical["executor"].live_session_count == 0
        assert vertical["executor"].queued_chunk_count == 0
        assert vertical["executor"].active_chunk_count == 0
        assert vertical["raw"].opened == {}
        assert all(subscription._closed for subscription in vertical["raw"].subscriptions)
        assert planning_submission_record_count() == 0

    asyncio.run(asyncio.wait_for(scenario(), 3.0))


def test_plugin_client_timeout_then_immediate_close_reconciles_once_without_task_or_control_leaks(
    monkeypatch,
) -> None:
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()
        loop_failures: list[dict[str, object]] = []
        cancel_counts: dict[object, int] = {}
        original_cancel = None

        def capture_loop_failure(_loop, context) -> None:
            loop_failures.append(dict(context))

        loop.set_exception_handler(capture_loop_failure)
        try:
            for _ in range(16):
                vertical = _easy_vertical()
                client = vertical["client"]
                executor = vertical["executor"]
                try:
                    capture = await asyncio.wait_for(
                        client.capture(
                            "robot",
                            "arm",
                            ee="ee",
                            geometry=True,
                            timeout=0.5,
                        ),
                        1.0,
                    )
                    session = client._session_value
                    assert session is not None
                    if original_cancel is None:
                        session_type = type(session)
                        original_cancel = session_type.cancel

                        async def counted_cancel(
                            self,
                            chunk_id,
                            timeout=None,
                            *,
                            _original_cancel=original_cancel,
                        ):
                            cancel_counts[self] = cancel_counts.get(self, 0) + 1
                            return await _original_cancel(self, chunk_id, timeout)

                        monkeypatch.setattr(session_type, "cancel", counted_cancel)

                    result = await asyncio.wait_for(
                        client.control.joints(
                            ((0.0,), (0.1,)),
                            source=capture,
                            dt=0.01,
                            expected_motion_entities=("robots.arm",),
                            timeout=0.05,
                        ),
                        1.0,
                    )
                    assert result.status is PluginControlStatus.CONTROL_TIMEOUT
                    assert result.chunk_id is not None

                    # No scheduling yield is inserted between the timeout result
                    # and close: this is the production race being guarded.
                    await asyncio.wait_for(client.close(), 1.0)
                    await asyncio.sleep(0)

                    assert cancel_counts[session] == 1
                    cancelled = tuple(
                        event
                        for event in executor.events
                        if event.kind is ControlEventKind.CHUNK_CANCELLED and event.chunk_id == result.chunk_id
                    )
                    assert cancelled
                    assert executor.queued_chunk_count == 0
                    assert executor.active_chunk_count == 0
                    assert executor.live_session_count == 0
                    assert executor.pending_abandoned_session_count == 0
                    assert client._retained == set()
                    assert not any(
                        task.get_name().startswith("fastsim-plugin-cleanup:")
                        for task in asyncio.all_tasks()
                        if task is not asyncio.current_task()
                    )
                finally:
                    await _close_easy_vertical(vertical)

            gc.collect()
            await asyncio.sleep(0)
            assert loop_failures == []
            assert planning_submission_record_count() == 0
        finally:
            loop.set_exception_handler(previous_handler)

    asyncio.run(asyncio.wait_for(scenario(), 30.0))


def test_plugin_client_reconcile_failure_is_consumed_and_reported_by_close(monkeypatch) -> None:
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()
        loop_failures: list[dict[str, object]] = []

        def capture_loop_failure(_loop, context) -> None:
            loop_failures.append(dict(context))

        loop.set_exception_handler(capture_loop_failure)
        vertical = _easy_vertical()
        client = vertical["client"]
        executor = vertical["executor"]
        try:
            capture = await asyncio.wait_for(
                client.capture(
                    "robot",
                    "arm",
                    ee="ee",
                    geometry=True,
                    timeout=0.5,
                ),
                1.0,
            )
            capture_type = type(capture)
            original_finish = capture_type._finish_control

            async def failing_finish(self) -> None:
                await original_finish(self)
                raise RuntimeError("injected reconciliation cleanup failure")

            monkeypatch.setattr(capture_type, "_finish_control", failing_finish)
            result = await asyncio.wait_for(
                client.control.joints(
                    ((0.0,), (0.1,)),
                    source=capture,
                    dt=0.01,
                    expected_motion_entities=("robots.arm",),
                    timeout=0.05,
                ),
                1.0,
            )
            assert result.status is PluginControlStatus.CONTROL_TIMEOUT

            with pytest.raises(PluginClientError) as caught:
                await asyncio.wait_for(client.close(), 1.0)
            assert caught.value.code == "CLEANUP_FAILED"
            assert caught.value.message == "background control reconciliation failed: RuntimeError"

            gc.collect()
            await asyncio.sleep(0)
            assert loop_failures == []
            assert client._retained == set()
            assert client._captures == set()
            assert executor.queued_chunk_count == 0
            assert executor.active_chunk_count == 0
            assert executor.live_session_count == 0
            assert executor.pending_abandoned_session_count == 0
            assert not any(
                task.get_name().startswith("fastsim-plugin-cleanup:")
                for task in asyncio.all_tasks()
                if task is not asyncio.current_task()
            )
        finally:
            loop.set_exception_handler(previous_handler)
            await _close_easy_vertical(vertical)

        assert planning_submission_record_count() == 0

    asyncio.run(asyncio.wait_for(scenario(), 3.0))


def test_native_changed_update_keeps_batch_resource_path_lazy(monkeypatch) -> None:
    import unirobosim.api as api

    plan = _planning_plan()
    initial = _multi_entity_publication(plan_digest=plan.digest)
    changed_transform = replace(
        next(item for item in initial.state.geometry_transforms if item.geometry_id == "geometry.box.mesh"),
        world_pose=_pose(api, initial.state.world_frame_id, 0.25),
    )
    update = _RawPlanningChangedUpdate(
        _RawPlanningUpdateEnvelope(
            initial.run_id,
            initial.plan_digest,
            initial.provider_id,
            initial.world_id,
            initial.environment_index,
            initial.generation,
            1,
            1.0 / 60.0,
            initial.sequence,
            initial.sequence + 1,
            initial.world_revision,
            initial.world_revision + 1,
            initial.catalog_revision,
            initial.catalog_revision,
            initial.catalog_content_sha256,
            initial.catalog_content_sha256,
            initial.geometry_revision,
            initial.geometry_revision,
            initial.transform_revision,
            initial.transform_revision + 1,
            initial.attachment_revision,
            initial.attachment_revision,
        ),
        "state_patch",
        state_patch=_RawPlanningStatePatch(geometry_transforms=(changed_transform,)),
        native_change_only=True,
    )

    class ChangedRoot(_LiveRawRoot):
        def __init__(self, publication):
            super().__init__(publication)
            self.update_calls = 0

        def capture_update(self, base_sequence, *, generation=None, timeout=None):
            del timeout
            self.update_calls += 1
            assert generation == initial.generation
            if base_sequence == initial.sequence:
                return update
            assert base_sequence == initial.sequence + 1
            current = update.envelope
            return _RawPlanningChangedUpdate(
                replace(
                    current,
                    base_sequence=current.sequence,
                    previous_world_revision=current.world_revision,
                    previous_catalog_revision=current.catalog_revision,
                    previous_geometry_revision=current.geometry_revision,
                    previous_transform_revision=current.transform_revision,
                    previous_attachment_revision=current.attachment_revision,
                ),
                "unchanged",
                native_change_only=True,
            )

    raw = ChangedRoot(initial)
    provider = create_planning_read_provider(plan, raw)
    materialize_calls = 0
    original = planning_provider_module._PersistentRecordVector.materialize

    def counted_materialize(*args, **kwargs):
        nonlocal materialize_calls
        materialize_calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(planning_provider_module._PersistentRecordVector, "materialize", counted_materialize)

    async def scenario() -> None:
        batch = await provider.resolve_geometry_many()
        try:
            assert tuple(item.geometry_id for item in batch.descriptors) == ("geometry.box.mesh",)
            values = batch.read_many((GeometryResourceReadRequest("geometry.box.mesh"),))
            assert values[0].data == _MESH_BYTES
        finally:
            batch.close()
        assert provider.geometry_catalog() is provider._current.geometry_catalog
        assert provider.scene_catalog() is provider._current.scene_catalog
        transform = provider.frame_lookup(initial.state.world_frame_id, "frame.box")
        assert transform.source_frame == "frame.box"
        resource = await provider.resolve_geometry("geometry.box.mesh")
        try:
            assert resource.read() == _MESH_BYTES
        finally:
            resource.close()

    try:
        asyncio.run(scenario())
        assert raw.update_calls == 5
        assert raw.capture_calls == 0
        assert raw.batch_open_calls == 1
        assert raw.batch_read_calls == 1
        assert materialize_calls == 0
        full = provider.geometry_transforms()
        assert next(
            item for item in full.transforms if item.geometry_id == "geometry.box.mesh"
        ).world_pose.xyz_m == (0.25, 0.0, 0.0)
        assert materialize_calls == 1
    finally:
        provider.close()


def test_native_changed_subscription_is_preferred_and_delivers_k_without_full_capture(monkeypatch) -> None:
    import unirobosim.api as api

    plan = _planning_plan()
    initial = _multi_entity_publication(plan_digest=plan.digest)
    changed_transform = replace(
        next(item for item in initial.state.geometry_transforms if item.geometry_id == "geometry.box.mesh"),
        world_pose=_pose(api, initial.state.world_frame_id, 0.5),
    )
    update = _RawPlanningChangedUpdate(
        _RawPlanningUpdateEnvelope(
            initial.run_id,
            initial.plan_digest,
            initial.provider_id,
            initial.world_id,
            initial.environment_index,
            initial.generation,
            1,
            1.0 / 60.0,
            initial.sequence,
            initial.sequence + 1,
            initial.world_revision,
            initial.world_revision + 1,
            initial.catalog_revision,
            initial.catalog_revision,
            initial.catalog_content_sha256,
            initial.catalog_content_sha256,
            initial.geometry_revision,
            initial.geometry_revision,
            initial.transform_revision,
            initial.transform_revision + 1,
            initial.attachment_revision,
            initial.attachment_revision,
        ),
        "state_patch",
        state_patch=_RawPlanningStatePatch(geometry_transforms=(changed_transform,)),
        native_change_only=True,
    )

    class ChangedSubscription:
        def __init__(self) -> None:
            self._condition = threading.Condition()
            self._items = deque((update,))
            self._closed = False

        def next(self, timeout=None):
            deadline = None if timeout is None else time.monotonic() + timeout
            with self._condition:
                while not self._items:
                    if self._closed:
                        raise _RawPlanningSubscriptionClosedError("closed")
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0.0:
                        raise TimeoutError("timed out")
                    self._condition.wait(remaining)
                return self._items.popleft()

        def close(self) -> None:
            with self._condition:
                self._closed = True
                self._items.clear()
                self._condition.notify_all()

    class ChangedStreamRoot(_LiveRawRoot):
        def __init__(self, publication):
            super().__init__(publication)
            self.changed_subscribe_calls = 0
            self.legacy_subscribe_calls = 0

        def subscribe_updates(self, *, capacity):
            assert capacity > 0
            self.changed_subscribe_calls += 1
            return ChangedSubscription()

        def subscribe(self, *, capacity):
            self.legacy_subscribe_calls += 1
            return super().subscribe(capacity=capacity)

    raw = ChangedStreamRoot(initial)
    provider = create_planning_read_provider(plan, raw)
    materialize_calls = 0
    original = planning_provider_module._PersistentRecordVector.materialize

    def counted_materialize(*args, **kwargs):
        nonlocal materialize_calls
        materialize_calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(planning_provider_module._PersistentRecordVector, "materialize", counted_materialize)
    subscription = provider.subscribe_geometry(capacity=4)
    try:
        delta = subscription._get(1.0)
        assert delta.kind is GeometryDeltaKind.TRANSFORM
        assert len(delta.transforms) == 1
        assert delta.transforms[0].world_pose.xyz_m == (0.5, 0.0, 0.0)
        assert raw.changed_subscribe_calls == 1
        assert raw.legacy_subscribe_calls == 0
        assert materialize_calls == 0
    finally:
        subscription.close()
        provider.close()


def test_legacy_changed_subscription_resync_falls_back_once_without_reprobe() -> None:
    plan = _planning_plan()
    initial = _multi_entity_publication(plan_digest=plan.digest)
    resync = _RawPlanningChangedUpdate(
        _RawPlanningUpdateEnvelope(
            initial.run_id,
            initial.plan_digest,
            initial.provider_id,
            initial.world_id,
            initial.environment_index,
            initial.generation,
            initial.sim_tick,
            initial.sim_time_s,
            initial.sequence,
            initial.sequence,
            initial.world_revision,
            initial.world_revision,
            initial.catalog_revision,
            initial.catalog_revision,
            initial.catalog_content_sha256,
            initial.catalog_content_sha256,
            initial.geometry_revision,
            initial.geometry_revision,
            initial.transform_revision,
            initial.transform_revision,
            initial.attachment_revision,
            initial.attachment_revision,
        ),
        "resync",
        resync_required=True,
        native_change_only=False,
    )

    class ChangedSubscription:
        def __init__(self) -> None:
            self._items = deque((resync,))
            self._closed = False

        def next(self, timeout=None):
            del timeout
            if self._closed:
                raise _RawPlanningSubscriptionClosedError("closed")
            if self._items:
                return self._items.popleft()
            raise TimeoutError("timed out")

        def close(self) -> None:
            self._closed = True
            self._items.clear()

    class LegacyChangedStreamRoot(_LiveRawRoot):
        def __init__(self, publication):
            super().__init__(publication)
            self.changed_subscribe_calls = 0
            self.legacy_subscribe_calls = 0

        def subscribe_updates(self, *, capacity):
            assert capacity > 0
            self.changed_subscribe_calls += 1
            return ChangedSubscription()

        def subscribe(self, *, capacity):
            self.legacy_subscribe_calls += 1
            return super().subscribe(capacity=capacity)

    raw = LegacyChangedStreamRoot(initial)
    provider = create_planning_read_provider(plan, raw)
    subscription = provider.subscribe_geometry(capacity=4)
    try:
        _wait_until(lambda: raw.legacy_subscribe_calls == 1)
        time.sleep(0.03)
        assert raw.changed_subscribe_calls == 1
        assert raw.legacy_subscribe_calls == 1
        assert provider._capture_update is None
        assert provider._subscribe_updates is None
    finally:
        subscription.close()
        provider.close()
