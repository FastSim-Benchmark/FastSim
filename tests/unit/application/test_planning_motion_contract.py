"""Contract boundaries across real capture authority and one-shot submission."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from tests.unit.application.test_planning_point_closures import _chunk, _target
from tests.unit.application.test_planning_point_closures import world as world

from fastsim.api import PlanningCaptureError
from fastsim.api.services import ControlAxisDescriptor
from fastsim.application._planning_capture import ScopedPlanningCaptureGrant
from fastsim.control import ControlProvenance, ControlValidationError
from fastsim.control._planning_submission import consume_planning_submission, planning_submission_record_count
from fastsim.plugins.spi import PluginBinding


def _grant(plan, current, unit="rad"):
    target = _target()
    target = replace(
        target, command_spaces=(replace(target.command_spaces[0], axes=(ControlAxisDescriptor("arm_joint", (unit,)),)),)
    )
    return ScopedPlanningCaptureGrant(
        SimpleNamespace(generation=1, capture_composite=lambda: current[0]),
        SimpleNamespace(require_active=lambda _: None),
        PluginBinding.from_plan(plan, "reader"),
        (target,),
        owns_session=lambda _: True,
    )


def _submission_chunk(lease, validation, value=0.1, unit="rad"):
    chunk = _chunk(value)
    track = chunk.tracks[0]
    chunk = replace(chunk, tracks=(replace(track, frames=(replace(track.frames[0], units=(unit,)),)),))
    return replace(
        chunk,
        run_id=lease.view.run_id,
        session_id=lease.view.session_id,
        generation=lease.view.generation,
        dependency=validation.result.dependency,
        observation=validation.result.validated_observation_ref,
        provenance=ControlProvenance(
            "tests", "v1", "motion-contract", {"fastsim.planning_dependency": validation.result.provenance_details}
        ),
    )


def _with_unit(public, unit):
    if unit == "rad":
        return public
    catalog = replace(
        public.scene_catalog,
        articulations=tuple(
            replace(a, joints=tuple(replace(j, joint_type="prismatic", position_unit="m") for j in a.joints))
            if a.entity_id == "robots.arm"
            else a
            for a in public.scene_catalog.articulations
        ),
    )
    state = replace(
        public.scene_state,
        articulation_states=tuple(
            replace(a, position_units=("m",), velocity_units=("m/s",)) if a.entity_id == "robots.arm" else a
            for a in public.scene_state.articulation_states
        ),
    )
    return replace(public, scene_catalog=catalog, scene_state=state)


@pytest.mark.parametrize("unit", ["rad", "m"])
@pytest.mark.parametrize("profile", ["static", "collision-aware"])
@pytest.mark.parametrize("contract", [None, "tree-planned", "physical-joints"])
def test_contract_controls_closure_guard_without_joint_type_or_geometry_inference(world, unit, profile, contract):
    plan, _, public = world
    grant = _grant(plan, [_with_unit(public, unit)], unit)

    async def scenario():
        lease = await grant.capture(session_id="owned-session", geometry=profile == "collision-aware", timeout=1.0)
        try:
            options = {} if contract is None else {"motion_contract": contract}
            validation = await lease.revalidate(**options)
            expected = contract or "tree-planned"
            assert validation.result.motion_contract == validation.submission.motion_contract == expected
            assert validation.result.provenance_details["motion_contract"] == expected
            chunk = _submission_chunk(lease, validation, unit=unit)
            if expected == "physical-joints":
                assert consume_planning_submission(validation.submission, chunk, plan_digest=plan.digest) == expected
            else:
                with pytest.raises(ControlValidationError, match="PLANNING_CLOSURE_MOTION_UNSUPPORTED"):
                    consume_planning_submission(validation.submission, chunk, plan_digest=plan.digest)
            with pytest.raises(ControlValidationError, match="already consumed"):
                consume_planning_submission(validation.submission, chunk, plan_digest=plan.digest)
        finally:
            await lease.close()
            await grant._revoke(0.0)

    asyncio.run(scenario())
    assert planning_submission_record_count() == 0


@pytest.mark.parametrize("first,second", [("tree-planned", "physical-joints"), ("physical-joints", "tree-planned")])
def test_capture_contract_is_sealed_before_credential_issuance(world, first, second):
    plan, _, public = world
    grant = _grant(plan, [public])

    async def scenario():
        lease = await grant.capture(session_id="owned-session")
        try:
            await lease.revalidate(motion_contract=first)
            with pytest.raises(PlanningCaptureError) as caught:
                await lease.revalidate(motion_contract=second)
            assert caught.value.code == "PLANNING_MOTION_CONTRACT_MISMATCH"
            same = await lease.revalidate(motion_contract=first)
            assert same.submission.motion_contract == first
        finally:
            await lease.close()
            await grant._revoke(0.0)

    asyncio.run(scenario())
    assert planning_submission_record_count() == 0


@pytest.mark.parametrize(
    "mutation",
    [
        "handle_contract",
        "handle_expiry",
        "handle_run",
        "copy",
        "result_contract",
        "provenance_contract",
        "chunk_session",
        "chunk_run",
        "chunk_generation",
        "plan",
    ],
)
def test_public_mutations_and_foreign_credentials_cannot_change_trusted_submission(world, mutation):
    plan, _, public = world
    grant = _grant(plan, [public])

    async def scenario():
        lease = await grant.capture(session_id="owned-session")
        try:
            validation = await lease.revalidate()
            handle = validation.submission
            chunk = _submission_chunk(lease, validation, value=0.0)
            digest = plan.digest
            if mutation == "handle_contract":
                object.__setattr__(handle, "motion_contract", "physical-joints")
            elif mutation == "handle_expiry":
                object.__setattr__(handle, "expires_at_monotonic_ns", handle.expires_at_monotonic_ns + 10**12)
            elif mutation == "handle_run":
                object.__setattr__(handle, "run_id", "foreign-run")
                chunk = replace(
                    chunk, run_id="foreign-run", observation=replace(chunk.observation, run_id="foreign-run")
                )
            elif mutation == "copy":
                handle = replace(handle)
            elif mutation == "result_contract":
                object.__setattr__(validation.result, "motion_contract", "physical-joints")
                chunk = _submission_chunk(lease, validation, value=0.0)
            elif mutation == "provenance_contract":
                details = dict(validation.result.provenance_details) | {"motion_contract": "physical-joints"}
                chunk = replace(
                    chunk,
                    provenance=ControlProvenance("tests", "v1", "mutation", {"fastsim.planning_dependency": details}),
                )
            elif mutation == "chunk_session":
                chunk = replace(chunk, session_id="foreign-session")
            elif mutation == "chunk_run":
                chunk = replace(
                    chunk, run_id="foreign-run", observation=replace(chunk.observation, run_id="foreign-run")
                )
            elif mutation == "chunk_generation":
                chunk = replace(
                    chunk,
                    generation=chunk.generation + 1,
                    observation=replace(chunk.observation, generation=chunk.generation + 1),
                    dependency=replace(chunk.dependency, generation=chunk.generation + 1),
                )
            else:
                digest = "f" * 64
            with pytest.raises(ControlValidationError):
                consume_planning_submission(handle, chunk, plan_digest=digest)
        finally:
            await lease.close()
            await grant._revoke(0.0)

    asyncio.run(scenario())
    assert planning_submission_record_count() == 0


def test_physical_motion_requires_fresh_tree_capture_with_new_closure_position(world):
    plan, _, public = world
    current = [public]
    grant = _grant(plan, current)

    async def scenario():
        old = await grant.capture(session_id="owned-session")
        fresh = None
        try:
            physical = await old.revalidate(motion_contract="physical-joints")
            consume_planning_submission(physical.submission, _submission_chunk(old, physical), plan_digest=plan.digest)
            current[0] = replace(
                public,
                scene_state=replace(
                    public.scene_state,
                    articulation_states=tuple(
                        replace(a, positions=(0.1,)) if a.entity_id == "robots.arm" else a
                        for a in public.scene_state.articulation_states
                    ),
                ),
            )
            with pytest.raises(PlanningCaptureError, match="already sealed"):
                await old.revalidate(motion_contract="tree-planned")
            with pytest.raises(PlanningCaptureError) as stale:
                await old.revalidate(motion_contract="physical-joints")
            assert stale.value.code == "CAPTURE_STALE"
            fresh = await grant.capture(session_id="owned-session")
            tree = await fresh.revalidate()
            assert (
                consume_planning_submission(tree.submission, _submission_chunk(fresh, tree), plan_digest=plan.digest)
                == "tree-planned"
            )
            second = await fresh.revalidate()
            with pytest.raises(ControlValidationError, match="PLANNING_CLOSURE_MOTION_UNSUPPORTED"):
                consume_planning_submission(
                    second.submission, _submission_chunk(fresh, second, value=0.0), plan_digest=plan.digest
                )
        finally:
            if fresh:
                await fresh.close()
            await old.close()
            await grant._revoke(0.0)

    asyncio.run(scenario())
    assert planning_submission_record_count() == 0


@pytest.mark.parametrize("mutation", ["limit", "unadvertised_axis", "wrong_unit"])
@pytest.mark.parametrize("unit", ["rad", "m"])
def test_physical_authority_rejects_limits_and_unadvertised_axes(world, mutation, unit):
    plan, _, public = world
    grant = _grant(plan, [_with_unit(public, unit)], unit)

    async def scenario():
        lease = await grant.capture(session_id="owned-session")
        try:
            validation = await lease.revalidate(motion_contract="physical-joints")
            chunk = _submission_chunk(lease, validation, value=10000.0 if mutation == "limit" else 0.1, unit=unit)
            track = chunk.tracks[0]
            if mutation == "unadvertised_axis":
                frame = replace(track.frames[0], axes=("passive_follower",))
                chunk = replace(chunk, tracks=(replace(track, frames=(frame,)),))
            elif mutation == "wrong_unit":
                frame = replace(track.frames[0], units=("m" if unit == "rad" else "rad",))
                chunk = replace(chunk, tracks=(replace(track, frames=(frame,)),))
            code = "PHYSICAL_JOINT_LIMIT_EXCEEDED" if mutation == "limit" else "PHYSICAL_JOINT_TARGET_UNSUPPORTED"
            with pytest.raises(ControlValidationError, match=code):
                consume_planning_submission(validation.submission, chunk, plan_digest=plan.digest)
        finally:
            await lease.close()
            await grant._revoke(0.0)

    asyncio.run(scenario())
    assert planning_submission_record_count() == 0


@pytest.mark.parametrize("unit,tolerance", [("rad", 1e-5), ("m", 1e-5)])
@pytest.mark.parametrize("mode", ["captured_start", "authored_start", "later_frame", "excess_noise"])
def test_physical_authority_retains_only_exact_first_captured_limit_exception(world, unit, tolerance, mode):
    plan, _, public = world
    public = _with_unit(public, unit)
    value = -2.0 - tolerance * (1.1 if mode == "excess_noise" else 0.8)
    public = replace(
        public,
        scene_state=replace(
            public.scene_state,
            articulation_states=tuple(
                replace(a, positions=(value,)) if a.entity_id == "robots.arm" else a
                for a in public.scene_state.articulation_states
            ),
        ),
    )
    grant = _grant(plan, [public], unit)

    async def scenario():
        lease = await grant.capture(session_id="owned-session")
        try:
            validation = await lease.revalidate(motion_contract="physical-joints")
            chunk = _submission_chunk(lease, validation, value=value, unit=unit)
            track = chunk.tracks[0]
            frame = track.frames[0]
            if mode == "authored_start":
                chunk = replace(
                    chunk, tracks=(replace(track, frames=(replace(frame, values=(value + tolerance * 0.1,)),)),)
                )
            elif mode == "later_frame":
                chunk = replace(
                    chunk,
                    tracks=(
                        replace(track, frames=(replace(frame, values=(0.0,)), replace(frame, time_from_start_s=0.1))),
                    ),
                )
            if mode == "captured_start":
                assert (
                    consume_planning_submission(validation.submission, chunk, plan_digest=plan.digest)
                    == "physical-joints"
                )
            else:
                with pytest.raises(ControlValidationError, match="PHYSICAL_JOINT_LIMIT_EXCEEDED"):
                    consume_planning_submission(validation.submission, chunk, plan_digest=plan.digest)
        finally:
            await lease.close()
            await grant._revoke(0.0)

    asyncio.run(scenario())
    assert planning_submission_record_count() == 0


def test_physical_limit_exception_requires_entire_first_frame_to_equal_capture():
    from fastsim.application._planning_joint_limits import physical_joint_submission_validator
    from fastsim.control import ControlFrame

    joints = tuple(
        SimpleNamespace(authored_name=name, joint_id=name, position_unit="rad", lower=0.0, upper=1.0)
        for name in ("axis_a", "axis_b")
    )
    catalog = SimpleNamespace(articulations=(SimpleNamespace(entity_id="robots.arm", joints=joints),))
    state = SimpleNamespace(
        articulation_states=(
            SimpleNamespace(entity_id="robots.arm", joint_ids=("axis_a", "axis_b"), positions=(-8e-6, 0.0)),
        )
    )
    target = _target()
    target = replace(
        target,
        command_spaces=(
            replace(
                target.command_spaces[0],
                axes=tuple(ControlAxisDescriptor(name, ("rad",)) for name in ("axis_a", "axis_b")),
            ),
        ),
    )
    validate = physical_joint_submission_validator(catalog, state, (target,))
    chunk = _chunk()
    frame = ControlFrame(0.0, ("axis_a", "axis_b"), (-8e-6, 0.0), ("rad", "rad"))
    track = replace(chunk.tracks[0], frames=(frame,))
    validate(replace(chunk, tracks=(track,)))
    changed = replace(track, frames=(replace(frame, values=(-8e-6, 0.5)),))
    with pytest.raises(ControlValidationError, match="PHYSICAL_JOINT_LIMIT_EXCEEDED"):
        validate(replace(chunk, tracks=(changed,)))


def test_failed_first_revalidation_cannot_downgrade_capture_contract(world):
    plan, _, public = world
    current = [public]
    grant = _grant(plan, current)

    async def scenario():
        lease = await grant.capture(session_id="owned-session")
        try:
            current[0] = replace(
                public,
                scene_state=replace(
                    public.scene_state,
                    articulation_states=tuple(
                        replace(a, positions=(0.1,)) if a.entity_id == "robots.arm" else a
                        for a in public.scene_state.articulation_states
                    ),
                ),
            )
            with pytest.raises(PlanningCaptureError) as stale:
                await lease.revalidate()
            assert stale.value.code == "CAPTURE_STALE"
            assert planning_submission_record_count() == 0
            current[0] = public
            with pytest.raises(PlanningCaptureError) as mismatch:
                await lease.revalidate(motion_contract="physical-joints")
            assert mismatch.value.code == "PLANNING_MOTION_CONTRACT_MISMATCH"
        finally:
            await lease.close()
            await grant._revoke(0.0)

    asyncio.run(scenario())
