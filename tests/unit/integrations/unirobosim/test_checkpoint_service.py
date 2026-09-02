from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from tests.unit.integrations.unirobosim.test_unirobosim_composition import (
    _arm,
    _chunk,
    _EntryPoint,
    _Provider,
)

from fastsim.api.checkpoint import CheckpointBusyError, CheckpointCompatibilityError
from fastsim.application.composition import CompositionRoot
from fastsim.control import ResourceSet, SessionPolicy
from fastsim.integrations.unirobosim import compose_unirobosim_runtime
from fastsim.integrations.unirobosim.composition import _compose_unirobosim_runtime
from fastsim.runtime import RecordingCaptureContext, RecordingSource, RuntimeEventKind, RuntimeOptions, RuntimeState


def _bundle(plan, provider: _Provider, run_id: str):
    return compose_unirobosim_runtime(
        plan,
        run_id=run_id,
        runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
        provider_entry_point_source=lambda: (_EntryPoint(provider),),
    )


def test_checkpoint_round_trip_across_runs(plan_factory, tmp_path: Path) -> None:
    plan = plan_factory()
    path = tmp_path / "before_pick.fsc"
    first_provider = _Provider()
    first = _bundle(plan, first_provider, "checkpoint-source")
    first.control.start()
    first.runtime.prepare()

    handle = asyncio.run(first.checkpoint.create())
    saved = asyncio.run(first.checkpoint.save(handle, path))

    assert saved == path.resolve()
    assert path.read_bytes().startswith(b"FASTFSC1")
    assert any(event.kind is RuntimeEventKind.CHECKPOINT_CREATED for event in first.runtime.event_history)
    first.close()

    second_provider = _Provider()
    second = _bundle(plan, second_provider, "checkpoint-target")
    second.control.start()
    second.runtime.prepare()
    loaded = asyncio.run(second.checkpoint.load(path))
    result = asyncio.run(second.checkpoint.restore(loaded))

    assert loaded.run_id == "checkpoint-source"
    assert loaded.plan_digest == plan.digest
    assert result.checkpoint_id == loaded.checkpoint_id
    restored = [event for event in second.runtime.event_history if event.kind is RuntimeEventKind.CHECKPOINT_RESTORED]
    assert len(restored) == 1
    assert restored[0].details["external_root"] is True
    assert restored[0].details["checkpoint_capture_record_sequence"] is None
    world = second_provider.sessions[-1]._active_world
    assert world is not None
    assert world._checkpoint_state_revision == 1
    second.close()


def test_checkpoint_rejects_a_different_plan(plan_factory, tmp_path: Path) -> None:
    source_plan = plan_factory()
    source = _bundle(source_plan, _Provider(), "checkpoint-source")
    source.control.start()
    source.runtime.prepare()
    handle = asyncio.run(source.checkpoint.create())
    path = asyncio.run(source.checkpoint.save(handle, tmp_path / "state.fsc"))
    source.close()

    target_plan = plan_factory(xyz_m=(1.0, 0.0, 0.0))
    target = _bundle(target_plan, _Provider(), "checkpoint-target")
    target.control.start()
    target.runtime.prepare()
    try:
        try:
            asyncio.run(target.checkpoint.load(path))
        except CheckpointCompatibilityError as error:
            assert "Plan digest" in str(error)
        else:
            raise AssertionError("a different Plan accepted the checkpoint")
    finally:
        target.close()


def test_startup_checkpoint_restores_during_prepare(plan_factory, tmp_path: Path) -> None:
    plan = plan_factory()
    source = _bundle(plan, _Provider(), "checkpoint-source")
    source.control.start()
    source.runtime.prepare()
    session = source.control.bind_session_factory(
        SessionPolicy(
            principal_id="plugin:test",
            source_id="checkpoint-test",
            allowed_resources=ResourceSet((_arm(),)),
            observation_channels=("robot.joint_position",),
            precedence_tier=0,
        )
    ).open_session()
    context = session.observe(timeout=2)
    submission = session.submit(
        _chunk(
            session,
            context,
            run_id="checkpoint-source",
            chunk_id="checkpoint-state",
        )
    )
    submission.wait_admitted(timeout=2)
    source.runtime.start(timeout=2)
    submission.wait_result(timeout=2)
    if source.runtime.state is RuntimeState.RUNNING:
        source.runtime.pause(timeout=2)
    expected_joint_state = tuple(
        source.runtime.world_state.latest_snapshot().values["robots.franka.joint_position"].value
    )
    assert expected_joint_state == pytest.approx((0.1,) * 7)
    handle = asyncio.run(source.checkpoint.create())
    path = asyncio.run(source.checkpoint.save(handle, tmp_path / "startup.fsc"))
    source.close()

    provider = _Provider()

    def runtime_factory(selected_plan, **options):
        return compose_unirobosim_runtime(
            selected_plan,
            run_id=options["run_id"],
            runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
            provider_entry_point_source=lambda: (_EntryPoint(provider),),
        )

    async def exercise() -> None:
        root = await CompositionRoot.open_plan(
            plan,
            run_id="checkpoint-startup",
            runtime_bundle_factory=runtime_factory,
            startup_checkpoint=path,
        )
        try:
            snapshot = await root.prepare()
            assert snapshot.state.value == "ready"
            world = provider.sessions[-1]._active_world
            assert world is not None
            assert world._checkpoint_state_revision == 1
            startup_event = next(
                event
                for event in root._bundle.runtime.event_history
                if event.kind is RuntimeEventKind.CHECKPOINT_RESTORED
            )
            assert startup_event.details["external_root"] is True
            assert startup_event.details["initial_commit"] is True
            restored_joint_state = tuple(
                root._bundle.runtime.world_state.latest_snapshot().values["robots.franka.joint_position"].value
            )
            assert restored_joint_state == pytest.approx(expected_joint_state)
        finally:
            await root.close()

    asyncio.run(exercise())


def test_checkpoint_busy_rejection_does_not_fail_runtime(plan_factory) -> None:
    bundle = _bundle(plan_factory(), _Provider(), "checkpoint-busy")
    bundle.control.start()
    bundle.runtime.prepare()
    session = bundle.control.bind_session_factory(
        SessionPolicy(
            principal_id="plugin:test",
            source_id="checkpoint-test",
            allowed_resources=ResourceSet((_arm(),)),
            observation_channels=("robot.joint_position",),
            precedence_tier=0,
        )
    ).open_session()
    context = session.observe(timeout=2)
    submission = session.submit(
        _chunk(
            session,
            context,
            run_id="checkpoint-busy",
            chunk_id="still-active",
            times=(0.0, 10.0),
        )
    )
    submission.wait_admitted(timeout=2)
    try:
        with pytest.raises(CheckpointBusyError, match="idle control boundary"):
            asyncio.run(bundle.checkpoint.create())
        assert bundle.runtime.state is RuntimeState.READY
        assert bundle.runtime.failure is None
    finally:
        bundle.close()


def test_checkpoint_from_previous_reset_generation_is_non_fatal(plan_factory) -> None:
    bundle = _bundle(plan_factory(), _Provider(), "checkpoint-reset")
    bundle.control.start()
    bundle.runtime.prepare()
    handle = asyncio.run(bundle.checkpoint.create())
    bundle.runtime.reset(timeout=2)
    assert bundle.runtime.snapshot.generation != handle.source_generation
    try:
        with pytest.raises(CheckpointCompatibilityError, match="crossed a Runtime reset generation"):
            asyncio.run(bundle.checkpoint.restore(handle))
        assert bundle.runtime.state is RuntimeState.READY
        assert bundle.runtime.failure is None
    finally:
        bundle.close()


def test_checkpoint_lifecycle_is_globally_ordered_for_record(plan_factory) -> None:
    plan = plan_factory()
    capture = RecordingCaptureContext("checkpoint-record", (RecordingSource.LIFECYCLE,))
    provider = _Provider()
    bundle = _compose_unirobosim_runtime(
        plan,
        run_id="checkpoint-record",
        seed=None,
        runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
        executor_options=None,
        entry_points=lambda: (_EntryPoint(provider),),
        recording_capture=capture,
    )
    bundle.control.start()
    bundle.runtime.prepare()
    handle = asyncio.run(bundle.checkpoint.create())
    result = asyncio.run(bundle.checkpoint.restore(handle))
    try:
        created = next(
            event for event in bundle.runtime.event_history if event.kind is RuntimeEventKind.CHECKPOINT_CREATED
        )
        restored = next(
            event for event in bundle.runtime.event_history if event.kind is RuntimeEventKind.CHECKPOINT_RESTORED
        )
        assert handle.capture_record_sequence == created.record_sequence
        assert restored.record_sequence == result.restore_record_sequence
        assert type(created.record_sequence) is int
        assert type(restored.record_sequence) is int
        assert restored.record_sequence > created.record_sequence
        assert restored.details["checkpoint_capture_record_sequence"] == created.record_sequence
        assert restored.details["external_root"] is False
    finally:
        bundle.close()
