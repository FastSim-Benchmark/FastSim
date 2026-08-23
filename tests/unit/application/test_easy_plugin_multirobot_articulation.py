from __future__ import annotations

import asyncio
import time
from dataclasses import replace

import unirobosim.api as unisim_api
from tests.unit.application.test_application_planning_provider_live import (
    _at_runtime_snapshot,
    _EasyVerticalActuation,
    _EasyVerticalBackend,
    _LiveRawRoot,
    _multi_entity_publication,
    _planning_plan,
    _pose,
    _wait_until,
    create_planning_read_provider,
    planning_submission_record_count,
)
from tests.unit.application.test_service_broker import _plugin as _broker_plugin

from fastsim.application._planning_capture import _world_dependency
from fastsim.application.services import ServiceBroker
from fastsim.control import (
    ActuatorResource,
    ChunkStatus,
    ControlAuthorityDriver,
    ControlChunkExecutor,
    ControlService,
    ResourceCapability,
    WorldDependencyStamp,
    default_passthrough_registry,
)
from fastsim.plan import content_digest, freeze, thaw
from fastsim.plugins import PluginBinding, PluginRuntimeContext
from fastsim.plugins.easy import CaptureTarget, JointPath, PluginClient, PluginControlStatus
from fastsim.runtime import RuntimeKernel, RuntimeService

_RUN_ID = "run-1"


def _with_helper_robot(plan):
    entities = thaw(plan.entities)
    entities["robots.helper"] = {
        "component": {"identity": "robot://test/helper", "version": "1.0.0"},
        "kind": "robot",
        "semantics": {
            "groups": {"arm": {}},
            "joints": ["helper_shoulder", "helper_elbow"],
            "links": ["base", "upper", "tool"],
            "planning_frames": {
                "schema": "fastsim-planning-frames/2",
                "entries": {
                    "ee": {
                        "kind": "ee",
                        "owner_link": "tool",
                        "source": {"kind": "native_named", "name": "ee"},
                    }
                },
            },
        },
    }
    provisional = replace(plan, entities=freeze(entities))
    return replace(
        provisional,
        digest=content_digest(provisional.to_dict(include_digest=False, portable=True)),
    )


def _two_robot_plan():
    plugin = _broker_plugin(
        "plugin://example/rulebased-multirobot",
        role="control_producer",
        bindings={
            "appliance": "articulations.fridge",
            "robot_a": "robots.arm",
            "robot_b": "robots.helper",
        },
        control={
            "appliance": ["door"],
            "robot_a": ["arm"],
            "robot_b": ["arm"],
        },
        services=["control", "control.targets", "planning.capture"],
    )
    return _with_helper_robot(
        _planning_plan(
            plugins={"rulebased": plugin},
            precedence=["rulebased"],
        )
    )


def _with_helper_robot_publication(publication):
    helper_entity = unisim_api.PlanningEntityDescriptor(
        "robots.helper",
        "/robots/helper",
        unisim_api.PlanningEntityKind.ROBOT,
        True,
        "frame.helper",
        tuple(sorted(("link.helper.base", "link.helper.upper", "link.helper.tool"))),
        tuple(
            sorted(
                (
                    "frame.helper",
                    "frame.helper.base",
                    "frame.helper.shoulder",
                    "frame.helper.upper",
                    "frame.helper.elbow",
                    "frame.helper.tool",
                    "frame.helper.ee",
                )
            )
        ),
        ("geometry.helper.tool",),
        tuple(sorted(("joint.helper.shoulder.opaque", "joint.helper.elbow.opaque"))),
    )
    helper_links = (
        unisim_api.PlanningLinkDescriptor(
            "link.helper.base",
            "robots.helper",
            "base",
            "frame.helper.base",
        ),
        unisim_api.PlanningLinkDescriptor(
            "link.helper.upper",
            "robots.helper",
            "upper",
            "frame.helper.upper",
            "link.helper.base",
        ),
        unisim_api.PlanningLinkDescriptor(
            "link.helper.tool",
            "robots.helper",
            "tool",
            "frame.helper.tool",
            "link.helper.upper",
            ("geometry.helper.tool",),
        ),
    )
    helper_joints = (
        unisim_api.PlanningJointDescriptor(
            "joint.helper.shoulder.opaque",
            "robots.helper",
            "helper_shoulder",
            "link.helper.base",
            "link.helper.upper",
            unisim_api.PlanningJointType.REVOLUTE,
            "frame.helper.shoulder",
            (0.0, 0.0, 1.0),
            "rad",
            -2.0,
            2.0,
            2.0,
            20.0,
        ),
        unisim_api.PlanningJointDescriptor(
            "joint.helper.elbow.opaque",
            "robots.helper",
            "helper_elbow",
            "link.helper.upper",
            "link.helper.tool",
            unisim_api.PlanningJointType.REVOLUTE,
            "frame.helper.elbow",
            (0.0, 1.0, 0.0),
            "rad",
            -2.0,
            2.0,
            2.0,
            20.0,
        ),
    )
    helper_frames = (
        unisim_api.PlanningFrameDescriptor(
            "frame.helper",
            unisim_api.PlanningFrameKind.ENTITY,
            "frame.world",
            "robots.helper",
            None,
        ),
        unisim_api.PlanningFrameDescriptor(
            "frame.helper.base",
            unisim_api.PlanningFrameKind.LINK,
            "frame.helper",
            "robots.helper",
            "link.helper.base",
        ),
        unisim_api.PlanningFrameDescriptor(
            "frame.helper.shoulder",
            unisim_api.PlanningFrameKind.JOINT,
            "frame.helper.base",
            "robots.helper",
            "link.helper.upper",
        ),
        unisim_api.PlanningFrameDescriptor(
            "frame.helper.upper",
            unisim_api.PlanningFrameKind.LINK,
            "frame.helper.shoulder",
            "robots.helper",
            "link.helper.upper",
        ),
        unisim_api.PlanningFrameDescriptor(
            "frame.helper.elbow",
            unisim_api.PlanningFrameKind.JOINT,
            "frame.helper.upper",
            "robots.helper",
            "link.helper.tool",
        ),
        unisim_api.PlanningFrameDescriptor(
            "frame.helper.tool",
            unisim_api.PlanningFrameKind.LINK,
            "frame.helper.elbow",
            "robots.helper",
            "link.helper.tool",
        ),
        unisim_api.PlanningFrameDescriptor(
            "frame.helper.ee",
            unisim_api.PlanningFrameKind.NAMED,
            "frame.helper.tool",
            "robots.helper",
            "link.helper.tool",
            "ee",
        ),
    )
    helper_geometry = unisim_api.PlanningGeometryDescriptor(
        "geometry.helper.tool",
        "robots.helper",
        "link.helper.tool",
        "frame.helper.tool",
        unisim_api.PlanningGeometryPurpose.COLLISION,
        unisim_api.PlanningGeometryRepresentation.BOX,
        unisim_api.PlanningGeometryLocalPose(),
        (1.0, 1.0, 1.0),
        unisim_api.PlanningGeometryMotionClass.DYNAMIC,
        1,
        2**32 - 1,
        "e" * 64,
        unisim_api.PlanningPrimitiveGeometry(
            unisim_api.PlanningGeometryRepresentation.BOX,
            (0.1, 0.1, 0.2),
        ),
    )

    source_catalog = publication.catalog
    catalog = unisim_api.PlanningSceneCatalog.build(
        source_catalog.provider_id,
        source_catalog.world_id,
        source_catalog.generation,
        source_catalog.environment_index,
        source_catalog.catalog_revision,
        source_catalog.geometry_revision,
        tuple(sorted((*source_catalog.entities, helper_entity), key=lambda item: item.entity_id)),
        tuple(sorted((*source_catalog.links, *helper_links), key=lambda item: item.link_id)),
        tuple(sorted((*source_catalog.joints, *helper_joints), key=lambda item: item.joint_id)),
        tuple(sorted((*source_catalog.frames, *helper_frames), key=lambda item: item.frame_id)),
        tuple(sorted((*source_catalog.geometries, helper_geometry), key=lambda item: item.geometry_id)),
    )

    def world(x=0.0):
        return _pose(unisim_api, "frame.world", x)

    source_state = publication.state
    helper_frame_states = tuple(unisim_api.PlanningFrameState(frame.frame_id, world(1.0)) for frame in helper_frames)
    state = replace(
        source_state,
        catalog_content_sha256=catalog.content_sha256,
        entities=tuple(
            sorted(
                (
                    *source_state.entities,
                    unisim_api.PlanningEntityState(
                        "robots.helper",
                        world(1.0),
                        unisim_api.PlanningTwist("frame.world"),
                    ),
                ),
                key=lambda item: item.entity_id,
            )
        ),
        links=tuple(
            sorted(
                (
                    *source_state.links,
                    *(
                        unisim_api.PlanningLinkState(
                            link.link_id,
                            world(1.0),
                            unisim_api.PlanningTwist("frame.world"),
                        )
                        for link in helper_links
                    ),
                ),
                key=lambda item: item.link_id,
            )
        ),
        frames=tuple(
            sorted(
                (*source_state.frames, *helper_frame_states),
                key=lambda item: item.frame_id,
            )
        ),
        articulations=tuple(
            sorted(
                (
                    *source_state.articulations,
                    unisim_api.PlanningArticulationState(
                        "robots.helper",
                        ("joint.helper.elbow.opaque", "joint.helper.shoulder.opaque"),
                        (-0.5, 0.25),
                        (0.0, 0.0),
                        ("rad", "rad"),
                    ),
                ),
                key=lambda item: item.entity_id,
            )
        ),
        geometry_transforms=tuple(
            sorted(
                (
                    *source_state.geometry_transforms,
                    unisim_api.PlanningGeometryTransform("geometry.helper.tool", world(1.0)),
                ),
                key=lambda item: item.geometry_id,
            )
        ),
    )
    state.validate_against(catalog)
    return replace(
        publication,
        catalog_content_sha256=catalog.content_sha256,
        catalog=catalog,
        state=state,
    )


class _AuthoredAxisCapabilities:
    def resolve(self, resource):
        axes = {
            ("articulations.fridge", "door"): ("door_hinge",),
            ("robots.arm", "arm"): ("arm_joint",),
            ("robots.helper", "arm"): ("helper_shoulder", "helper_elbow"),
        }[(resource.entity_id.value, resource.group.value)]
        return ResourceCapability(
            resource,
            frozenset({"joint.position@1"}),
            frozenset({"joint.passthrough@1"}),
            100.0,
            axis_units={"joint.position@1": {axis: frozenset({"rad"}) for axis in axes}},
            ordered_axes={"joint.position@1": axes},
        )


class _PlanningDependency:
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


class _LegacyPlanDependency:
    def __init__(self) -> None:
        self.requested_scopes: list[tuple[str, ...]] = []

    def current(self, *, generation, scopes):
        self.requested_scopes.append(scopes)
        return WorldDependencyStamp(
            generation,
            "legacy.scene",
            "legacy.collision",
            tuple((scope, "legacy.scope") for scope in scopes),
        )


def _vertical(*, dependency_provider=None):
    plan = _two_robot_plan()
    publication = _with_helper_robot_publication(_multi_entity_publication(plan_digest=plan.digest, attached=False))
    raw = _LiveRawRoot(publication)
    provider = create_planning_read_provider(plan, raw)
    backend = _EasyVerticalBackend()
    actuation = _EasyVerticalActuation()
    holder: dict[str, RuntimeKernel] = {}
    executor = ControlChunkExecutor(
        _RUN_ID,
        controller_registry=default_passthrough_registry(),
        dependency_provider=(_PlanningDependency(provider) if dependency_provider is None else dependency_provider),
        plan_digest=plan.digest,
        capability_provider=_AuthoredAxisCapabilities(),
        authority_submitter=lambda command, **kwargs: holder["kernel"].submit_authority(command, **kwargs),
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
    raw.publish(_at_runtime_snapshot(raw.snapshot(), runtime.snapshot))
    _wait_until(
        lambda: provider.capture_composite().scene_state.sequence == 2,
        timeout=1.0,
    )
    broker = ServiceBroker(plan, runtime, control, planning_reads=provider)
    binding = PluginBinding.from_plan(plan, "rulebased")
    client = PluginClient(
        PluginRuntimeContext(
            _RUN_ID,
            plan.digest,
            binding,
            broker.grant(binding),
        )
    )
    return {
        "actuation": actuation,
        "backend": backend,
        "broker": broker,
        "client": client,
        "control": control,
        "executor": executor,
        "provider": provider,
        "raw": raw,
        "runtime": runtime,
    }


async def _wait_for_queued(executor, count: int = 1) -> None:
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if executor.queued_chunk_count == count:
            return
        await asyncio.sleep(0.001)
    raise AssertionError("control chunk was not queued before the deadline")


async def _close_vertical(vertical) -> None:
    await asyncio.wait_for(vertical["client"].close(), 1.0)
    await asyncio.wait_for(vertical["broker"].close("multirobot cleanup"), 1.0)
    vertical["runtime"].close(timeout=1.0)
    vertical["control"].close(timeout=1.0)


def test_public_easy_client_maps_authored_axes_and_isolates_two_robots_and_articulation() -> None:
    async def scenario() -> None:
        vertical = _vertical()
        capture = None
        try:
            capture = await asyncio.wait_for(
                vertical["client"].capture_many(
                    (
                        CaptureTarget("robot_b", "arm", "ee"),
                        CaptureTarget("appliance", "door"),
                        CaptureTarget("robot_a", "arm", "ee"),
                    ),
                    geometry=True,
                    timeout=0.5,
                ),
                1.0,
            )
            robot_a = capture.view.target("robot_a", "arm")
            robot_b = capture.view.target("robot_b", "arm")
            appliance = capture.view.target("appliance", "door")

            assert (robot_a.joint_ids, robot_a.positions) == (("arm_joint",), (0.0,))
            assert (robot_b.joint_ids, robot_b.positions) == (
                ("helper_shoulder", "helper_elbow"),
                (0.25, -0.5),
            )
            assert (appliance.joint_ids, appliance.positions) == (("door_hinge",), (0.0,))
            assert robot_a.world_T_ee is not None
            assert robot_b.world_T_ee is not None
            assert appliance.ee_frame_id is None
            assert appliance.world_T_ee is None

            planning = capture.view.planning
            opaque_by_authored = {
                joint.authored_name: joint.joint_id
                for articulation in planning.scene_catalog.articulations
                for joint in articulation.joints
            }
            assert opaque_by_authored == {
                "arm_joint": "joint.arm",
                "door_hinge": "joint.fridge.hinge",
                "helper_elbow": "joint.helper.elbow.opaque",
                "helper_shoulder": "joint.helper.shoulder.opaque",
            }
            assert all(name != opaque_by_authored[name] for name in opaque_by_authored)

            paths = {
                ("robot_a", "arm"): ((0.0,), (0.2,), (0.4,)),
                ("robot_b", "arm"): (
                    (0.25, -0.5),
                    (0.35, -0.4),
                    (0.45, -0.3),
                ),
                ("appliance", "door"): ((0.0,), (0.3,), (0.6,)),
            }
            control_task = asyncio.create_task(
                vertical["client"].control.joints_many(
                    tuple(JointPath(actor, group, positions) for (actor, group), positions in paths.items()),
                    source=capture,
                    dt=0.01,
                    expected_motion_entities=(
                        "articulations.fridge",
                        "robots.arm",
                        "robots.helper",
                    ),
                    timeout=2.0,
                )
            )
            capture = None
            await _wait_for_queued(vertical["executor"])
            for _ in range(3):
                vertical["runtime"].single_step(timeout=1.0)
            result = await asyncio.wait_for(control_task, 1.0)

            assert result.ok is True
            assert result.status is PluginControlStatus.SUCCEEDED
            assert result.raw.admission is not None
            assert result.raw.terminal is not None
            assert result.raw.admission.chunk_id == result.chunk_id
            assert result.raw.terminal.chunk_id == result.chunk_id
            assert result.raw.terminal.status is ChunkStatus.SUCCEEDED
            assert {
                (item.actor, item.group): (
                    item.planned_frames,
                    item.applied_frames,
                    item.final_frame_index,
                )
                for item in result.track_results
            } == {
                ("appliance", "door"): (3, 3, 2),
                ("robot_a", "arm"): (3, 3, 2),
                ("robot_b", "arm"): (3, 3, 2),
            }

            resources = {
                ("robot_a", "arm"): ActuatorResource("robots.arm", "arm"),
                ("robot_b", "arm"): ActuatorResource("robots.helper", "arm"),
                ("appliance", "door"): ActuatorResource("articulations.fridge", "door"),
            }
            axes = {
                ("robot_a", "arm"): ("arm_joint",),
                ("robot_b", "arm"): ("helper_shoulder", "helper_elbow"),
                ("appliance", "door"): ("door_hinge",),
            }
            assert len(vertical["actuation"].frames) == 3
            for frame_index, frame in enumerate(vertical["actuation"].frames):
                command_by_resource = {command.resource: command for command in frame.commands}
                assert set(command_by_resource) == set(resources.values())
                for key, resource in resources.items():
                    command = command_by_resource[resource]
                    assert command.axes == axes[key]
                    assert command.values == paths[key][frame_index]
        finally:
            if capture is not None:
                await capture.close()
            await _close_vertical(vertical)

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

    asyncio.run(asyncio.wait_for(scenario(), 4.0))


def test_planning_authorized_chunk_does_not_enter_legacy_dependency_namespace() -> None:
    async def scenario() -> None:
        legacy = _LegacyPlanDependency()
        vertical = _vertical(dependency_provider=legacy)
        capture = None
        try:
            capture = await asyncio.wait_for(
                vertical["client"].capture(
                    "robot_a",
                    "arm",
                    ee="ee",
                    geometry=True,
                    timeout=0.5,
                ),
                1.0,
            )
            control_task = asyncio.create_task(
                vertical["client"].control.joints(
                    ((0.0,), (0.2,), (0.4,)),
                    source=capture,
                    dt=0.01,
                    expected_motion_entities=("robots.arm",),
                    timeout=2.0,
                )
            )
            capture = None
            await _wait_for_queued(vertical["executor"])
            for _ in range(3):
                vertical["runtime"].single_step(timeout=1.0)
            result = await asyncio.wait_for(control_task, 1.0)
            assert result.ok is True
            assert result.status is PluginControlStatus.SUCCEEDED
            assert legacy.requested_scopes
            assert all(scopes == () for scopes in legacy.requested_scopes)
        finally:
            if capture is not None:
                await capture.close()
            await _close_vertical(vertical)
        assert planning_submission_record_count() == 0

    asyncio.run(asyncio.wait_for(scenario(), 4.0))
