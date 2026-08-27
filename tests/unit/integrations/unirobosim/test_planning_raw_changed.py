from __future__ import annotations

from dataclasses import replace
from importlib import import_module
from types import MethodType
from typing import Any

import pytest
from tests.unit.integrations.unirobosim.planning_raw_batch_benchmark import (
    _projection,
    _requests,
    _runtime,
)
from tests.unit.integrations.unirobosim.test_planning_raw_live import _resource_runtime

from fastsim.integrations.unirobosim._planning_raw import (
    _RawPlanningResourceError,
    _RawPlanningResourceSpan,
    _RawPlanningUnavailableError,
)


def _require_native_update(world: Any) -> Any:
    api = _native_api_or_skip()
    if not hasattr(world.inner, "planning_scene_update"):
        pytest.skip("installed UniRoboSim does not expose the optional changed-only SPI")

    def update(proxy: Any, base_sequence: int, environment_index: int = 0) -> object:
        return proxy.inner.planning_scene_update(base_sequence, environment_index)

    world.planning_scene_update = MethodType(update, world)
    return api


def _native_api_or_skip() -> Any:
    api = import_module("unirobosim.api")
    if not hasattr(api, "PlanningSceneUpdate"):
        pytest.skip("installed UniRoboSim does not expose the optional changed-only SPI")
    return api


def _start_paused(runtime: Any) -> None:
    runtime.start(timeout=2)
    runtime.pause(timeout=2)


def _unsafe_replace(value: Any, **changes: object) -> object:
    result = object.__new__(type(value))
    for name in type(value).__slots__:
        object.__setattr__(result, name, changes.get(name, getattr(value, name)))
    return result


def _mixed_update(api: Any, previous: Any, current: Any) -> object:
    attachment = previous.attachments[0]
    state_patch = api.PlanningSceneStatePatch(entities=(current.entities[0],))
    attachment_patch = api.PlanningSceneAttachmentPatch(
        removed_ids=(attachment.attachment_id,),
    )
    return api.PlanningSceneUpdate(
        provider_id=current.provider_id,
        world_id=current.world_id,
        generation=current.generation,
        environment_index=current.environment_index,
        tick=current.tick,
        base_sequence=previous.sequence,
        sequence=current.sequence,
        previous_world_revision=previous.world_revision,
        world_revision=current.world_revision,
        previous_catalog_revision=previous.catalog_revision,
        catalog_revision=current.catalog_revision,
        previous_catalog_content_sha256=previous.catalog_content_sha256,
        catalog_content_sha256=current.catalog_content_sha256,
        previous_geometry_revision=previous.geometry_revision,
        geometry_revision=current.geometry_revision,
        previous_transform_revision=previous.transform_revision,
        transform_revision=current.transform_revision,
        previous_attachment_revision=previous.attachment_revision,
        attachment_revision=previous.attachment_revision + 1,
        kind=api.PlanningSceneUpdateKind.ATTACHMENT_PATCH,
        state_patch=state_patch,
        attachment_patch=attachment_patch,
    )


def test_native_unchanged_update_advances_only_lightweight_cursor(tmp_path) -> None:
    _native_api_or_skip()
    plan, projection = _projection(4_247, tmp_path)
    projection = replace(
        projection,
        world_spec=replace(
            projection.world_spec,
            physics=replace(projection.world_spec.physics, gravity_m_s2=(0.0, 0.0, 0.0)),
        ),
    )
    runtime, root, _, world = _runtime(plan, projection, run_id="raw-changed-unchanged")
    _require_native_update(world)
    _start_paused(runtime)
    initial = root.capture(timeout=2)
    planning_runtime = world.inner._planning_runtime
    hashes = planning_runtime.geometry_hash_calls
    materializations = planning_runtime.geometry_materializations
    try:
        runtime.single_step(timeout=2)
        update = root.capture_update(initial.sequence, generation=initial.generation, timeout=2)
        assert update.kind == "unchanged"
        assert update.native_change_only
        assert update.changed_record_count == 0
        assert update.envelope.sequence > initial.sequence
        assert root.snapshot() is initial
        assert planning_runtime.geometry_hash_calls == hashes
        assert planning_runtime.geometry_materializations == materializations

        same_tick = root.capture_update(
            update.envelope.sequence,
            generation=initial.generation,
            timeout=2,
        )
        assert same_tick.kind == "unchanged"
        assert same_tick.envelope.sequence == update.envelope.sequence
        assert same_tick.changed_record_count == 0
    finally:
        runtime.close(timeout=2)


def test_legacy_provider_stays_on_full_capture_without_fake_patch_or_delta_thrash(tmp_path) -> None:
    plan, projection = _projection(8, tmp_path)
    runtime, root, _, world = _runtime(plan, projection, run_id="raw-changed-legacy")
    _start_paused(runtime)
    initial = root.capture(timeout=2)
    state_captures = world.state_captures
    try:
        unsupported = root.capture_update(initial.sequence, generation=initial.generation, timeout=2)
        assert unsupported.kind == "resync"
        assert unsupported.resync_required
        assert not unsupported.native_change_only
        assert unsupported.state_patch is unsupported.attachment_patch is None
        assert world.delta_calls == 0

        runtime.single_step(timeout=2)
        first = root.capture_update(initial.sequence, generation=initial.generation, timeout=2)
        first_full = root.snapshot()
        assert first.kind == "resync" and not first.native_change_only
        assert first_full.sequence > initial.sequence
        assert world.delta_calls == 0

        runtime.single_step(timeout=2)
        second = root.capture_update(first_full.sequence, generation=initial.generation, timeout=2)
        second_full = root.snapshot()
        assert second.kind == "resync" and not second.native_change_only
        assert second_full.sequence > first_full.sequence
        assert world.delta_calls == 0
        assert world.state_captures == state_captures + 2
    finally:
        runtime.close(timeout=2)


def test_native_changed_subscription_streams_k_without_advancing_full_checkpoint(tmp_path) -> None:
    _native_api_or_skip()
    plan, projection = _projection(32, tmp_path)
    projection = replace(
        projection,
        world_spec=replace(
            projection.world_spec,
            physics=replace(projection.world_spec.physics, gravity_m_s2=(0.0, 0.0, 0.0)),
        ),
    )
    runtime, root, _, world = _runtime(plan, projection, run_id="raw-changed-subscription")
    _require_native_update(world)
    calls = 0
    original = world.planning_scene_update

    def traced(proxy: Any, base_sequence: int, environment_index: int = 0) -> object:
        nonlocal calls
        calls += 1
        return original(base_sequence, environment_index)

    world.planning_scene_update = MethodType(traced, world)
    _start_paused(runtime)
    checkpoint = root.capture(timeout=2)
    subscription = root.subscribe_updates(capacity=4)
    try:
        seeded = subscription.next(timeout=0)
        assert seeded.kind == "unchanged"
        assert seeded.envelope.sequence == checkpoint.sequence

        runtime.single_step(timeout=2)
        update = subscription.next(timeout=1)
        assert update.kind == "unchanged"
        assert update.native_change_only
        assert update.changed_record_count == 0
        assert update.envelope.sequence > checkpoint.sequence
        assert root.snapshot() is checkpoint
        assert world.delta_calls == 0
        assert calls == 1

        subscription.close()
        runtime.single_step(timeout=2)
        assert calls == 1
        assert root.snapshot() is checkpoint
    finally:
        runtime.close(timeout=2)


def test_legacy_changed_subscription_emits_resync_and_one_exact_full_checkpoint(tmp_path) -> None:
    plan, projection = _projection(8, tmp_path)
    runtime, root, _, world = _runtime(plan, projection, run_id="raw-changed-subscription-legacy")
    _start_paused(runtime)
    checkpoint = root.capture(timeout=2)
    subscription = root.subscribe_updates(capacity=4)
    try:
        assert subscription.next(timeout=0).kind == "unchanged"
        runtime.single_step(timeout=2)
        update = subscription.next(timeout=1)
        assert update.kind == "resync"
        assert update.resync_required
        assert not update.native_change_only
        assert update.state_patch is update.attachment_patch is None
        assert root.snapshot().sequence > checkpoint.sequence
        assert world.delta_calls == 0
    finally:
        runtime.close(timeout=2)


@pytest.mark.parametrize(
    "field",
    (
        "base_sequence",
        "previous_world_revision",
        "previous_catalog_revision",
        "previous_catalog_content_sha256",
        "previous_geometry_revision",
        "previous_transform_revision",
        "previous_attachment_revision",
    ),
)
def test_wrong_native_base_or_previous_revision_fails_without_partial_commit(
    tmp_path,
    field: str,
) -> None:
    _native_api_or_skip()
    plan, projection = _projection(1, tmp_path)
    runtime, root, _, world = _runtime(plan, projection, run_id=f"raw-changed-wrong-{field}")
    _require_native_update(world)
    _start_paused(runtime)
    checkpoint = root.capture(timeout=2)
    _, requests = _requests(root, 1)
    resource = root.open_resources(
        requests,
        generation=checkpoint.generation,
        catalog_revision=checkpoint.catalog_revision,
        timeout=2,
    ).resources[0]
    try:
        runtime.single_step(timeout=2)
        first = root.capture_update(checkpoint.sequence, generation=checkpoint.generation, timeout=2)
        assert first.native_change_only and first.envelope.sequence > checkpoint.sequence
        cursor = root._RawPlanningRoot__changed_cursor
        assert cursor is first.envelope

        runtime.single_step(timeout=2)
        original = world.planning_scene_update

        def malformed(proxy: Any, base_sequence: int, environment_index: int = 0) -> object:
            value = original(base_sequence, environment_index)
            if field == "base_sequence":
                replacement: object = value.base_sequence - 1
            elif field == "previous_catalog_content_sha256":
                replacement = "f" * 64
            else:
                replacement = getattr(value, field) + 1
            return _unsafe_replace(value, **{field: replacement})

        world.planning_scene_update = MethodType(malformed, world)
        with pytest.raises(_RawPlanningUnavailableError):
            root.capture_update(cursor.sequence, generation=checkpoint.generation, timeout=2)
        assert root.snapshot() is checkpoint
        assert root._RawPlanningRoot__changed_cursor is cursor
        assert root.read_resource(resource, generation=checkpoint.generation, timeout=2)
    finally:
        runtime.close(timeout=2)


def test_mixed_attachment_and_state_patch_survive_raw_projection(plan_factory) -> None:
    _native_api_or_skip()
    runtime, root, _, provider = _resource_runtime(plan_factory, run_id="raw-changed-mixed")
    world = provider.sessions[0].returned_world
    api = _require_native_update(world)
    _start_paused(runtime)
    checkpoint = root.capture(timeout=2)
    assert checkpoint.state.attachments
    try:
        runtime.single_step(timeout=2)

        def mixed(proxy: Any, base_sequence: int, environment_index: int = 0) -> object:
            environment = proxy.inner._planning_runtime.environments[environment_index]
            current = environment.history[environment.sequence]
            previous = environment.history[base_sequence]
            return _mixed_update(api, previous, current)

        world.planning_scene_update = MethodType(mixed, world)
        update = root.capture_update(checkpoint.sequence, generation=checkpoint.generation, timeout=2)
        assert update.kind == "attachment_patch"
        assert update.state_patch is not None and update.state_patch.count == 1
        assert update.attachment_patch is not None and update.attachment_patch.count == 1
        assert update.changed_record_count == 2
        assert update.envelope.transform_revision > update.envelope.previous_transform_revision
        assert root.snapshot() is checkpoint
    finally:
        runtime.close(timeout=2)


def test_mixed_patch_wrong_transform_revision_fails_atomically(plan_factory) -> None:
    _native_api_or_skip()
    runtime, root, _, provider = _resource_runtime(plan_factory, run_id="raw-changed-mixed-invalid")
    world = provider.sessions[0].returned_world
    api = _require_native_update(world)
    _start_paused(runtime)
    checkpoint = root.capture(timeout=2)
    cursor = root._RawPlanningRoot__changed_cursor
    try:
        runtime.single_step(timeout=2)

        def malformed(proxy: Any, base_sequence: int, environment_index: int = 0) -> object:
            environment = proxy.inner._planning_runtime.environments[environment_index]
            current = environment.history[environment.sequence]
            previous = environment.history[base_sequence]
            value = _mixed_update(api, previous, current)
            return _unsafe_replace(value, transform_revision=value.previous_transform_revision)

        world.planning_scene_update = MethodType(malformed, world)
        with pytest.raises(_RawPlanningUnavailableError):
            root.capture_update(checkpoint.sequence, generation=checkpoint.generation, timeout=2)
        assert root.snapshot() is checkpoint
        assert root._RawPlanningRoot__changed_cursor is cursor
    finally:
        runtime.close(timeout=2)


def test_structural_after_patches_revokes_old_resources_and_publishes_checkpoint(tmp_path) -> None:
    _native_api_or_skip()
    plan, projection = _projection(1, tmp_path)
    runtime, root, adapter, world = _runtime(plan, projection, run_id="raw-changed-structural")
    api = _require_native_update(world)
    _start_paused(runtime)
    initial = root.capture(timeout=2)
    _, requests = _requests(root, 1)
    old_resource = root.open_resources(
        requests,
        generation=initial.generation,
        catalog_revision=initial.catalog_revision,
        timeout=2,
    ).resources[0]
    native_lease = adapter._planning_resource_leases[old_resource.token].lease
    try:
        runtime.single_step(timeout=2)
        first = root.capture_update(initial.sequence, generation=initial.generation, timeout=2)
        runtime.single_step(timeout=2)
        second = root.capture_update(first.envelope.sequence, generation=initial.generation, timeout=2)
        assert root.snapshot() is initial

        runtime.single_step(timeout=2)

        def structural(proxy: Any, base_sequence: int, environment_index: int = 0) -> object:
            environment = proxy.inner._planning_runtime.environments[environment_index]
            previous = environment.history[base_sequence]
            current = environment.history[environment.sequence]
            old_catalog = environment.catalog
            assert old_catalog is not None
            catalog = replace(
                old_catalog,
                catalog_revision=old_catalog.catalog_revision + 1,
                content_sha256="",
            )
            state = replace(
                current,
                catalog_revision=catalog.catalog_revision,
                catalog_content_sha256=catalog.content_sha256,
            )
            state.validate_against(catalog)
            update = api.PlanningSceneUpdate(
                provider_id=state.provider_id,
                world_id=state.world_id,
                generation=state.generation,
                environment_index=state.environment_index,
                tick=state.tick,
                base_sequence=previous.sequence,
                sequence=state.sequence,
                previous_world_revision=previous.world_revision,
                world_revision=state.world_revision,
                previous_catalog_revision=previous.catalog_revision,
                catalog_revision=state.catalog_revision,
                previous_catalog_content_sha256=previous.catalog_content_sha256,
                catalog_content_sha256=state.catalog_content_sha256,
                previous_geometry_revision=previous.geometry_revision,
                geometry_revision=state.geometry_revision,
                previous_transform_revision=previous.transform_revision,
                transform_revision=state.transform_revision,
                previous_attachment_revision=previous.attachment_revision,
                attachment_revision=state.attachment_revision,
                kind=api.PlanningSceneUpdateKind.STRUCTURAL,
                catalog=catalog,
                state=state,
            )
            environment.catalog_revision = catalog.catalog_revision
            environment.catalog = catalog
            environment.history[state.sequence] = state
            return update

        world.planning_scene_update = MethodType(structural, world)
        update = root.capture_update(second.envelope.sequence, generation=initial.generation, timeout=2)
        current = root.snapshot()
        assert update.kind == "structural"
        assert update.publication is current
        assert current.sequence > second.envelope.sequence
        assert current.catalog_revision == initial.catalog_revision + 1
        assert native_lease.closed
        with pytest.raises(_RawPlanningResourceError, match="stale"):
            root.read_resource(old_resource, generation=initial.generation, timeout=2)

        geometry = next(item for item in current.catalog.geometries if item.sha256 is not None)
        assert geometry.sha256 is not None
        opened = root.open_resource(
            geometry.geometry_id,
            geometry.representation,
            generation=current.generation,
            catalog_revision=current.catalog_revision,
            sha256=geometry.sha256,
            timeout=2,
        )
        assert root.read_resources(
            (_RawPlanningResourceSpan(opened),),
            generation=current.generation,
            timeout=2,
        )[0]
    finally:
        runtime.close(timeout=2)
