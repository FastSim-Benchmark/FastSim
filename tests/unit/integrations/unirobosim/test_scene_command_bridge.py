from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, replace
from typing import ClassVar

import pytest
from tests.unit.integrations.unirobosim.test_unirobosim_composition import _EntryPoint, _Provider
from tests.unit.integrations.unirobosim.test_unirobosim_projection import (
    _multi_entity_plan,
    _with_selected_entities,
)
from unirobosim.api import CapabilityDeclaration, CapabilitySet, EntityKind, EntityPath, FrozenMap
from unirobosim.testing.fake_backend import FakeSession

from fastsim.api.application import _application_plan
from fastsim.api.scene import SceneQuery
from fastsim.api.scene_command import (
    SCENE_COMMAND_SERVICE_ID,
    SceneCommandError,
    SceneCommandErrorCode,
    SceneCommandStatus,
)
from fastsim.integrations.unirobosim import compose_unirobosim_runtime
from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter
from fastsim.runtime import RuntimeBackend, RuntimeOptions, RuntimeSnapshot


def _object_plan(plan_factory):
    return _with_selected_entities(
        _multi_entity_plan(plan_factory()),
        ("articulations.microwave", "objects.cube"),
        default_robot=None,
    )


def _bundle(plan, provider: _Provider, *, run_id: str, planning_reads: bool = False):
    return compose_unirobosim_runtime(
        plan,
        run_id=run_id,
        runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
        provider_entry_point_source=lambda: (_EntryPoint(provider),),
        application_planning_reads=planning_reads,
    )


@dataclass(frozen=True, slots=True)
class _BlockAuthority:
    operation: ClassVar[str] = "test.block-authority"
    entered: threading.Event
    release: threading.Event

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> None:
        del backend, context
        self.entered.set()
        if not self.release.wait(2.0):
            raise RuntimeError("test authority blocker was not released")


class _PlanningSession(FakeSession):
    """Admit the fake backend's test-only effective collision authority."""

    def build(self, spec, *, build_input=None):
        original_digest = spec.digest
        entities = []
        for entity in spec.entities:
            metadata = entity.metadata.to_dict()
            if entity.kind is EntityKind.RIGID_BODY and entity.asset_uri is not None:
                metadata["fake_planning_collision_authority"] = "effective_native"
            entities.append(replace(entity, metadata=FrozenMap(metadata)))
        world = super().build(replace(spec, entities=tuple(entities)), build_input=build_input)
        world._build_report = replace(
            world.build_report,
            fingerprint=replace(world.build_report.fingerprint, world_digest=original_digest),
        )
        return world


class _PlanningProvider(_Provider):
    def open(self) -> _PlanningSession:
        session = _PlanningSession(self.descriptor)
        self.sessions.append(session)
        return session


def test_scene_command_service_applies_deduplicates_rejects_and_drags(plan_factory) -> None:
    provider = _Provider()
    bundle = _bundle(_object_plan(plan_factory), provider, run_id="scene-command-contract")
    try:
        bundle.runtime.prepare(timeout=2)
        service = bundle.scene_command
        assert service.service_id == SCENE_COMMAND_SERVICE_ID

        applied = service.set_pose(
            "objects.cube",
            xyz_m=(0.8, -0.1, 0.7),
            command_id="set-cube-once",
            deadline_s=2,
        )
        duplicate = service.set_pose(
            "objects.cube",
            xyz_m=(0.8, -0.1, 0.7),
            command_id="set-cube-once",
            deadline_s=2,
        )
        assert applied.status is SceneCommandStatus.APPLIED
        assert duplicate.status is SceneCommandStatus.DUPLICATE
        assert duplicate.scene_sequence == applied.scene_sequence

        long_identifier = "c" * 128
        compacted = service.set_pose(
            "objects.cube",
            xyz_m=(0.8, -0.1, 0.7),
            command_id=long_identifier,
            deadline_s=2,
        )
        assert compacted.status is SceneCommandStatus.APPLIED
        assert compacted.command_id == long_identifier

        missing = service.set_pose(
            "objects.missing",
            xyz_m=(0.0, 0.0, 0.0),
            command_id="missing-object",
            deadline_s=2,
        )
        articulation = service.set_pose(
            "articulations.microwave",
            xyz_m=(0.0, 0.0, 0.0),
            command_id="articulation-object",
            deadline_s=2,
        )
        assert (missing.status, missing.error_code) == (SceneCommandStatus.REJECTED, "target_not_found")
        assert (articulation.status, articulation.error_code) == (
            SceneCommandStatus.REJECTED,
            "unsupported_entity_kind",
        )

        attachment = service.attach(
            "objects.cube",
            parent_entity_id="articulations.microwave",
            attachment_id="held-cube",
            command_id="attach-cube",
            deadline_s=2,
        )
        assert attachment.status is SceneCommandStatus.APPLIED
        assert attachment.attachment_id == "held-cube"
        assert attachment.sim_tick == applied.sim_tick
        detached = service.detach(
            "objects.cube",
            "held-cube",
            command_id="detach-cube",
            deadline_s=2,
        )
        assert detached.status is SceneCommandStatus.APPLIED
        assert detached.attachment_id == "held-cube"

        held_door = service.attach(
            "articulations.microwave",
            child_link_name="door",
            parent_entity_id="objects.cube",
            attachment_id="held-door",
            command_id="attach-door",
            deadline_s=2,
        )
        assert held_door.status is SceneCommandStatus.APPLIED
        assert service.detach(
            "articulations.microwave",
            "held-door",
            command_id="detach-door",
            deadline_s=2,
        ).status is SceneCommandStatus.APPLIED

        begun = service.begin_drag(
            "objects.cube",
            grab_point_world_m=(0.8, -0.1, 0.7),
            drag_id="drag-cube",
            command_id="drag-begin",
            deadline_s=2,
        )
        updated = service.update_drag(
            "objects.cube",
            "drag-cube",
            xyz_m=(1.0, 0.2, 0.9),
            command_id="drag-update",
            deadline_s=2,
        )
        ended = service.end_drag(
            "objects.cube",
            "drag-cube",
            command_id="drag-end",
            deadline_s=2,
        )
        assert tuple(item.status for item in (begun, updated, ended)) == (
            SceneCommandStatus.APPLIED,
            SceneCommandStatus.APPLIED,
            SceneCommandStatus.APPLIED,
        )
        assert ended.scene_sequence == begun.scene_sequence + 2

        implicit = service.begin_drag(
            "objects.cube",
            grab_point_world_m=(1.0, 0.2, 0.9),
            command_id="implicit-drag-begin",
            deadline_s=2,
        )
        implicit_retry = service.begin_drag(
            "objects.cube",
            grab_point_world_m=(1.0, 0.2, 0.9),
            command_id="implicit-drag-begin",
            deadline_s=2,
        )
        assert implicit.status is SceneCommandStatus.APPLIED
        assert implicit_retry.status is SceneCommandStatus.DUPLICATE
        assert implicit_retry.drag_id == implicit.drag_id
        assert implicit_retry.scene_sequence == implicit.scene_sequence
        assert implicit.drag_id is not None
        implicit_update = service.update_drag(
            "objects.cube",
            implicit.drag_id,
            xyz_m=(1.1, 0.3, 0.9),
            command_id="implicit-drag-update",
            deadline_s=2,
        )
        assert implicit_update.status is SceneCommandStatus.APPLIED
        service.end_drag(
            "objects.cube",
            implicit.drag_id,
            command_id="implicit-drag-end",
            deadline_s=2,
        )

        conflict = service.set_pose(
            "objects.cube",
            xyz_m=(9.0, 9.0, 9.0),
            command_id="implicit-drag-begin",
            deadline_s=2,
        )
        assert (conflict.status, conflict.error_code) == (
            SceneCommandStatus.REJECTED,
            "command_id_conflict",
        )

        service.begin_drag(
            "objects.cube",
            grab_point_world_m=(1.0, 0.2, 0.9),
            drag_id="drag-cancel",
            command_id="cancel-begin",
            deadline_s=2,
        )
        service.update_drag(
            "objects.cube",
            "drag-cancel",
            xyz_m=(2.0, 2.0, 2.0),
            command_id="cancel-update",
            deadline_s=2,
        )
        cancelled = service.cancel_drag(
            "objects.cube",
            "drag-cancel",
            command_id="cancel-end",
            deadline_s=2,
        )
        assert cancelled.status is SceneCommandStatus.APPLIED
    finally:
        bundle.close(timeout=2)


def test_application_scene_command_is_immediately_visible_to_same_tick_scene_query(plan_factory) -> None:
    provider = _PlanningProvider()
    plan = _object_plan(plan_factory)

    def factory(compiled, *, run_id, application_planning_reads=False, recording_capture=None):
        assert recording_capture is None
        return compose_unirobosim_runtime(
            compiled,
            run_id=run_id,
            runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
            provider_entry_point_source=lambda: (_EntryPoint(provider),),
            application_planning_reads=application_planning_reads,
        )

    async def scenario() -> None:
        app = _application_plan(
            plan,
            planning_reads=True,
            runtime_bundle_factory=factory,
            timeout=2,
        )
        try:
            prepared = await app.prepare()
            before = await app.scene.state(SceneQuery(entity_ids=("objects.cube",)))
            result = await app.scene.set_pose(
                "objects.cube",
                xyz_m=(1.25, -0.75, 0.6),
                command_id="application-set-pose",
            )
            after = await app.scene.state(SceneQuery(entity_ids=("objects.cube",)))
            assert result.generation == prepared.runtime.generation == after.generation
            assert result.sim_tick == before.sim_tick == after.sim_tick
            assert before.entity_states[0].pose.xyz_m == pytest.approx((0.5, -0.2, 0.3))
            assert after.entity_states[0].pose.xyz_m == pytest.approx((1.25, -0.75, 0.6))
            assert after.sequence > before.sequence

            attached = await app.scene.attach(
                "objects.cube",
                parent_entity_id="articulations.microwave",
                attachment_id="application-held-cube",
                command_id="application-attach",
            )
            with_attachment = await app.scene.state()
            assert attached.attachment_id == "application-held-cube"
            assert any(
                item.attachment_id == "application-held-cube"
                for item in with_attachment.attachments
            )
            await app.scene.detach(
                "objects.cube",
                "application-held-cube",
                command_id="application-detach",
            )
            without_attachment = await app.scene.state()
            assert all(
                item.attachment_id != "application-held-cube"
                for item in without_attachment.attachments
            )
        finally:
            await app.close()

    asyncio.run(scenario())


def test_scene_command_reset_generation_and_closed_service_are_fenced(plan_factory) -> None:
    provider = _Provider()
    bundle = _bundle(_object_plan(plan_factory), provider, run_id="scene-command-fences")
    service = bundle.scene_command
    bundle.runtime.prepare(timeout=2)
    first_generation = bundle.runtime.snapshot.generation
    bundle.runtime.reset(timeout=2)
    with pytest.raises(SceneCommandError) as stale:
        service.set_pose(
            "objects.cube",
            xyz_m=(0.1, 0.2, 0.3),
            generation=first_generation,
            command_id="stale-generation",
            deadline_s=2,
        )
    assert stale.value.code is SceneCommandErrorCode.STALE_GENERATION
    reused_after_reset = service.set_pose(
        "objects.cube",
        xyz_m=(0.1, 0.2, 0.3),
        command_id="stale-generation",
        deadline_s=2,
    )
    assert reused_after_reset.status is SceneCommandStatus.APPLIED
    assert reused_after_reset.generation == first_generation + 1
    bundle.close(timeout=2)
    with pytest.raises(SceneCommandError) as closed:
        service.set_pose(
            "objects.cube",
            xyz_m=(0.0, 0.0, 0.0),
            command_id="after-close",
            deadline_s=2,
        )
    assert closed.value.code is SceneCommandErrorCode.CLOSED


def test_scene_command_deadline_cancels_queued_mutation_without_late_apply(plan_factory) -> None:
    provider = _Provider()
    bundle = _bundle(_object_plan(plan_factory), provider, run_id="scene-command-timeout")
    entered = threading.Event()
    release = threading.Event()
    try:
        bundle.runtime.prepare(timeout=2)
        kernel = bundle._UniRoboSimRuntimeBundle__kernel
        blocker = kernel.submit_authority(_BlockAuthority(entered, release))
        assert entered.wait(1)
        with pytest.raises(SceneCommandError) as timed_out:
            bundle.scene_command.set_pose(
                "objects.cube",
                xyz_m=(8.0, 8.0, 8.0),
                command_id="must-not-apply-late",
                deadline_s=0.01,
            )
        assert timed_out.value.code is SceneCommandErrorCode.TIMEOUT
        release.set()
        blocker.result(1)
        world = provider.sessions[0]._active_world
        assert world is not None
        handle = world.resolve(EntityPath("/objects/cube"))
        state = world.read_rigid_body(handle)
        assert state.positions_m.rows()[0] == pytest.approx((0.5, -0.2, 0.3))
    finally:
        release.set()
        bundle.close(timeout=2)


def test_running_scene_command_linearizes_before_deadline_returns(
    plan_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _PlanningProvider()
    plan = _object_plan(plan_factory)
    entered = threading.Event()
    release = threading.Event()
    original = _UniRoboSimAdapter._apply_scene_command

    def blocked_apply(self, command, context):
        entered.set()
        if not release.wait(2):
            raise RuntimeError("scene command test blocker was not released")
        return original(self, command, context)

    monkeypatch.setattr(_UniRoboSimAdapter, "_apply_scene_command", blocked_apply)

    def factory(compiled, *, run_id, application_planning_reads=False, recording_capture=None):
        assert recording_capture is None
        return compose_unirobosim_runtime(
            compiled,
            run_id=run_id,
            runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
            provider_entry_point_source=lambda: (_EntryPoint(provider),),
            application_planning_reads=application_planning_reads,
        )

    async def scenario() -> None:
        app = _application_plan(
            plan,
            planning_reads=True,
            runtime_bundle_factory=factory,
            timeout=2,
        )
        try:
            await app.prepare()
            before = await app.scene.state(SceneQuery(entity_ids=("objects.cube",)))
            command = asyncio.create_task(
                app.scene.set_pose(
                    "objects.cube",
                    xyz_m=(7.0, 7.0, 7.0),
                    command_id="running-past-deadline",
                    deadline_s=0.01,
                )
            )
            assert await asyncio.to_thread(entered.wait, 1)
            await asyncio.sleep(0.05)
            assert not command.done()
            release.set()
            result = await asyncio.wait_for(command, 1)
            after = await app.scene.state(SceneQuery(entity_ids=("objects.cube",)))
            assert result.status is SceneCommandStatus.APPLIED
            assert after.sim_tick == before.sim_tick
            assert after.entity_states[0].pose.xyz_m == pytest.approx((7.0, 7.0, 7.0))
            assert after.sequence > before.sequence
        finally:
            release.set()
            await app.close()

    asyncio.run(scenario())


def test_unused_scene_command_adds_no_authority_participant_or_tick_work(plan_factory) -> None:
    provider = _Provider()
    bundle = _bundle(_object_plan(plan_factory), provider, run_id="scene-command-unused")
    try:
        bundle.runtime.prepare(timeout=2)
        kernel = bundle._UniRoboSimRuntimeBundle__kernel
        assert all("scene.command" not in item for item in kernel.authority_participant_ids)
        bundle.runtime.start(timeout=2)
        bundle.runtime.pause(timeout=2)
        trace = bundle.diagnostics["adapter"]["trace"]
        assert "scene.command.applied" not in trace
    finally:
        bundle.close(timeout=2)


def test_drag_requires_declared_kinematic_rigid_properties(plan_factory) -> None:
    provider = _Provider()
    provider._descriptor = replace(
        provider.descriptor,
        capabilities=CapabilitySet(
            CapabilityDeclaration(item.capability) if item.capability.value == "scene.command.drag@1" else item
            for item in provider.descriptor.capabilities
        ),
    )
    bundle = _bundle(_object_plan(plan_factory), provider, run_id="scene-command-drag-properties")
    try:
        bundle.runtime.prepare(timeout=2)
        pose = bundle.scene_command.set_pose(
            "objects.cube",
            xyz_m=(0.6, 0.0, 0.5),
            command_id="pose-still-supported",
            deadline_s=2,
        )
        drag = bundle.scene_command.begin_drag(
            "objects.cube",
            grab_point_world_m=(0.6, 0.0, 0.5),
            command_id="drag-properties-missing",
            deadline_s=2,
        )
        assert pose.status is SceneCommandStatus.APPLIED
        assert (drag.status, drag.error_code) == (
            SceneCommandStatus.REJECTED,
            "unsupported_capability",
        )
    finally:
        bundle.close(timeout=2)
