from __future__ import annotations

import gc
import hashlib
import threading
import weakref
from dataclasses import replace

import pytest
from tests.unit.integrations.unirobosim.test_planning_raw_initial import (
    _SERVICES,
    _bundle,
    _EntryPoint,
    _PlanningWorldProxy,
    _plugin,
    _Provider,
)
from unirobosim.api import (
    BoxGeometrySpec,
    EntityKind,
    EntityPath,
    EntitySpec,
    FrozenMap,
    PlanningGeometryRepresentation,
    PlanningSceneDelta,
    PlanningSceneDeltaContinuityError,
    PlanningSceneDeltaKind,
)

from fastsim.integrations.unirobosim._planning_raw import (
    _RawPlanningBridge,
    _RawPlanningResourceError,
    _RawPlanningRoot,
    _RawPlanningSubscriptionClosedError,
    _RawPlanningUpdate,
)
from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter
from fastsim.integrations.unirobosim.projection import project_execution_plan
from fastsim.runtime import RuntimeKernel, RuntimeOptions, RuntimeService, RuntimeServiceError


def _demanded_bundle(plan_factory, *, run_id: str):
    plan = plan_factory(plugins={"reader": _plugin(required=_SERVICES, accessible=_SERVICES)})
    provider = _Provider()
    bundle = _bundle(plan, provider, run_id=run_id)
    root = bundle.planning_raw
    assert root is not None
    bundle.runtime.prepare(timeout=2)
    bundle.runtime.start(timeout=2)
    bundle.runtime.pause(timeout=2)
    world = provider.sessions[0].returned_world
    assert type(world) is _PlanningWorldProxy
    return bundle, root, world


def _resource_runtime(plan_factory, *, run_id: str):
    plan = plan_factory(plugins={"reader": _plugin(required=_SERVICES, accessible=_SERVICES)})
    projection = project_execution_plan(plan)
    resource_entity = EntitySpec(
        EntityPath("/container"),
        EntityKind.RIGID_BODY,
        asset_uri="asset://concave-container",
        metadata=FrozenMap(
            {
                "planning_motion_class": "static",
                "fake_planning_collision_authority": "effective_native",
            }
        ),
    )
    left = EntitySpec(EntityPath("/left"), EntityKind.RIGID_BODY, box=BoxGeometrySpec())
    payload = EntitySpec(EntityPath("/payload"), EntityKind.RIGID_BODY, box=BoxGeometrySpec())
    metadata = projection.world_spec.metadata.to_dict()
    metadata.update(
        {
            "planning_attachment_authority": "exclusive_registry",
            "planning_attachments": (
                {
                    "attachment_id": "attachment.left_payload",
                    "parent_path": "/left",
                    "child_path": "/payload",
                },
            ),
        }
    )
    world_spec = replace(
        projection.world_spec,
        entities=(*projection.world_spec.entities, resource_entity, left, payload),
        metadata=FrozenMap(metadata),
    )
    projection = replace(projection, world_spec=world_spec)
    provider = _Provider()
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (_EntryPoint(provider),))
    root = _RawPlanningRoot(run_id=run_id, plan_digest=projection.plan_digest)
    bridge = _RawPlanningBridge(
        adapter._planning_capture,
        adapter._planning_delta,
        adapter._planning_revoke_resources,
        root,
        provider_id=projection.backend.provider_id,
        world_id=projection.world_spec.world_id,
    )
    kernel = RuntimeKernel(
        plan,
        adapter,
        run_id=run_id,
        options=RuntimeOptions(step_pacing_seconds=0.0),
        authority_participants=(bridge.participant_spec(),),
    )
    root._bind_authority_reads(kernel.submit_authority_read, lambda: kernel.snapshot)
    runtime = RuntimeService(kernel)
    runtime.prepare(timeout=2)
    return runtime, root, adapter, provider


def test_live_subscription_applies_state_delta_and_strictly_advances(plan_factory) -> None:
    bundle, root, world = _demanded_bundle(plan_factory, run_id="raw-live-state")
    reset = bundle.runtime.reset(timeout=2)
    deltas: list[PlanningSceneDelta] = []
    original_delta = world.planning_scene_delta

    def traced_delta(base_sequence: int, environment_index: int = 0) -> PlanningSceneDelta:
        delta = original_delta(base_sequence, environment_index)
        assert type(delta) is PlanningSceneDelta
        deltas.append(delta)
        return delta

    world.planning_scene_delta = traced_delta
    subscription = root.subscribe(capacity=4)
    try:
        initial = subscription.next(timeout=0)
        assert type(initial) is _RawPlanningUpdate
        assert initial.publication is root.snapshot()
        assert not initial.resync_required and not initial.terminal

        captures_before_resync = (world.catalog_captures, world.state_captures)
        delta_calls_before_resync = world.delta_calls
        settled_step = bundle.runtime.single_step(timeout=2)
        settled = subscription.next(timeout=1)
        assert type(settled) is _RawPlanningUpdate
        assert settled.publication is root.snapshot()
        assert reset.generation == initial.generation == settled.generation == settled_step.generation == 2
        assert settled.sequence > initial.sequence
        assert settled.publication is not None
        assert (settled.publication.sim_tick, settled.publication.sim_time_s) == (
            settled_step.tick,
            settled_step.sim_time_seconds,
        )
        assert len(deltas) == 1
        assert deltas[0].kind is PlanningSceneDeltaKind.RESYNC
        assert deltas[0].resync_required
        assert deltas[0].base_sequence == initial.sequence
        assert deltas[0].sequence == settled.sequence
        assert world.delta_calls == delta_calls_before_resync + 1
        assert (world.catalog_captures, world.state_captures) == (
            captures_before_resync[0],
            captures_before_resync[1] + 1,
        )

        settled_captures = (world.catalog_captures, world.state_captures)
        settled_delta_calls = world.delta_calls
        stepped = bundle.runtime.single_step(timeout=2)
        update = subscription.next(timeout=1)
        assert type(update) is _RawPlanningUpdate
        assert update.publication is root.snapshot()
        assert update.generation == settled.generation == stepped.generation == 2
        assert update.sequence > settled.sequence
        assert update.publication is not None
        assert (update.publication.sim_tick, update.publication.sim_time_s) == (
            stepped.tick,
            stepped.sim_time_seconds,
        )
        assert stepped.tick > settled_step.tick
        assert stepped.sim_time_seconds > settled_step.sim_time_seconds
        assert len(deltas) == 2
        assert deltas[1].kind is PlanningSceneDeltaKind.STATE
        assert not deltas[1].resync_required
        assert deltas[1].base_sequence == settled.sequence
        assert deltas[1].sequence == update.sequence
        assert world.delta_calls == settled_delta_calls + 1
        assert (world.catalog_captures, world.state_captures) == settled_captures
        assert world.resource_calls == 0
    finally:
        bundle.close(timeout=2)


def test_subscription_overflow_is_one_terminal_resync_and_removes_interest(plan_factory) -> None:
    bundle, root, world = _demanded_bundle(plan_factory, run_id="raw-live-overflow")
    subscription = root.subscribe(capacity=1)
    try:
        bundle.runtime.single_step(timeout=2)
        terminal = subscription.next(timeout=0)
        assert terminal.publication is None
        assert terminal.resync_required and terminal.terminal
        assert terminal.reason == "overflow"
        assert subscription.closed
        with pytest.raises(_RawPlanningSubscriptionClosedError, match="closed"):
            subscription.next(timeout=0)

        published_tick = root.snapshot().sim_tick
        first_delta_count = world.delta_calls
        bundle.runtime.single_step(timeout=2)
        assert world.delta_calls == first_delta_count
        assert root.snapshot().sim_tick == published_tick
    finally:
        bundle.close(timeout=2)


def test_idle_root_does_no_native_delta_and_capture_refreshes_one_committed_tick(plan_factory) -> None:
    bundle, root, world = _demanded_bundle(plan_factory, run_id="raw-demand-refresh")
    try:
        initial = root.snapshot()
        initial_captures = (world.catalog_captures, world.state_captures)
        initial_delta_calls = world.delta_calls

        stepped = bundle.runtime.single_step(timeout=2)
        assert root.snapshot() is initial
        assert world.delta_calls == initial_delta_calls
        assert (world.catalog_captures, world.state_captures) == initial_captures

        refreshed = root.capture(timeout=1)
        assert refreshed is root.snapshot()
        assert (refreshed.sim_tick, refreshed.sim_time_s) == (
            stepped.tick,
            stepped.sim_time_seconds,
        )
        assert refreshed.sequence > initial.sequence
        assert world.delta_calls == initial_delta_calls
        assert (world.catalog_captures, world.state_captures) == (
            initial_captures[0],
            initial_captures[1] + 1,
        )

        assert root.capture(timeout=1) is refreshed
        assert (world.catalog_captures, world.state_captures) == (
            initial_captures[0],
            initial_captures[1] + 1,
        )

        subscription = root.subscribe(capacity=4)
        assert subscription.next(timeout=0).publication is refreshed
        live_step = bundle.runtime.single_step(timeout=2)
        live = subscription.next(timeout=1)
        assert live.publication is root.snapshot()
        assert live.publication is not None
        assert live.publication.sim_tick == live_step.tick
        assert world.delta_calls == initial_delta_calls + 1

        subscription.close()
        idle_tick = root.snapshot().sim_tick
        bundle.runtime.single_step(timeout=2)
        assert root.snapshot().sim_tick == idle_tick
        assert world.delta_calls == initial_delta_calls + 1
    finally:
        bundle.close(timeout=2)


def test_unirobosim_resync_delta_triggers_one_full_recapture(plan_factory) -> None:
    bundle, root, world = _demanded_bundle(plan_factory, run_id="raw-live-resync")
    subscription = root.subscribe(capacity=4)
    initial = subscription.next(timeout=0)
    world.inner._planning_runtime.environments[0].force_resync = True
    try:
        stepped = bundle.runtime.single_step(timeout=2)
        update = subscription.next(timeout=1)
        assert update.publication is root.snapshot()
        assert update.sequence > initial.sequence
        assert update.publication is not None
        assert update.publication.sim_tick == stepped.tick
        assert world.delta_calls == 1
        assert (world.catalog_captures, world.state_captures) == (1, 2)
        assert world.resource_calls == 0
    finally:
        bundle.close(timeout=2)


def test_delta_continuity_error_triggers_one_full_recapture(plan_factory) -> None:
    bundle, root, world = _demanded_bundle(plan_factory, run_id="raw-live-continuity")
    subscription = root.subscribe(capacity=4)
    initial = subscription.next(timeout=0)
    calls = 0

    def continuity_lost(base_sequence: int, environment_index: int = 0):
        nonlocal calls
        calls += 1
        raise PlanningSceneDeltaContinuityError(
            "provider history was compacted",
            operation="world.planning_scene_delta",
        )

    world.planning_scene_delta = continuity_lost
    try:
        stepped = bundle.runtime.single_step(timeout=2)
        update = subscription.next(timeout=1)
        assert calls == 1
        assert update.publication is root.snapshot()
        assert update.sequence > initial.sequence
        assert update.publication is not None
        assert update.publication.sim_tick == stepped.tick
        assert (world.catalog_captures, world.state_captures) == (1, 2)
    finally:
        bundle.close(timeout=2)


def test_invalid_delta_fails_runtime_with_scrubbed_bounded_error(plan_factory) -> None:
    bundle, root, world = _demanded_bundle(plan_factory, run_id="raw-live-invalid-delta")
    subscription = root.subscribe(capacity=2)
    assert subscription.next(timeout=0).publication is root.snapshot()

    class HostileDelta:
        secret = "must-not-escape"

    world.planning_scene_delta = lambda base_sequence, environment_index=0: HostileDelta()
    try:
        with pytest.raises(RuntimeServiceError, match="PLANNING_SCENE_INCOMPLETE") as captured:
            bundle.runtime.single_step(timeout=2)
        assert HostileDelta.secret not in str(captured.value)
        assert root.closed
    finally:
        bundle.close(timeout=2)


def test_reset_revokes_subscription_and_new_generation_can_resubscribe(plan_factory) -> None:
    bundle, root, world = _demanded_bundle(plan_factory, run_id="raw-live-reset")
    old = root.subscribe(capacity=4)
    assert old.next(timeout=0).generation == 1
    try:
        reset = bundle.runtime.reset(timeout=2)
        terminal = old.next(timeout=0)
        assert terminal.terminal and terminal.resync_required
        assert terminal.generation == 1
        assert old.closed
        assert reset.generation == root.snapshot().generation == 2

        current = root.subscribe(capacity=2)
        assert current.next(timeout=0).generation == 2
        bundle.runtime.single_step(timeout=2)
        assert current.next(timeout=1).publication is root.snapshot()
        assert world.delta_calls == 1
    finally:
        bundle.close(timeout=2)


def test_concurrent_snapshot_readers_observe_only_closed_pairs(plan_factory) -> None:
    bundle, root, _ = _demanded_bundle(plan_factory, run_id="raw-live-readers")
    subscription = root.subscribe(capacity=64)
    assert subscription.next(timeout=0).publication is root.snapshot()
    starting_tick = bundle.runtime.snapshot.tick
    stop = threading.Event()
    failures: list[str] = []

    def read() -> None:
        while not stop.is_set():
            snapshot = root.snapshot(generation=1)
            state = snapshot.state
            catalog = snapshot.catalog
            try:
                state.validate_against(catalog)
            except BaseException as error:  # pragma: no cover - assertion capture across threads
                failures.append(type(error).__name__)
                return
            if (
                snapshot.sequence != state.sequence
                or snapshot.catalog_revision != catalog.catalog_revision
                or snapshot.catalog_content_sha256 != catalog.content_sha256
            ):
                failures.append("torn publication")
                return

    readers = tuple(threading.Thread(target=read) for _ in range(8))
    for reader in readers:
        reader.start()
    try:
        for _ in range(20):
            bundle.runtime.single_step(timeout=2)
            update = subscription.next(timeout=1)
            assert update.publication is not None
        assert root.snapshot().sim_tick == starting_tick + 20
    finally:
        stop.set()
        for reader in readers:
            reader.join(2)
        bundle.close(timeout=2)
    assert not failures
    assert all(not reader.is_alive() for reader in readers)


def test_resource_bytes_stay_in_adapter_and_reads_use_bounded_authority_mailbox(plan_factory) -> None:
    runtime, root, adapter, provider = _resource_runtime(plan_factory, run_id="raw-resource")
    snapshot = root.snapshot()
    geometry = next(
        item
        for item in snapshot.catalog.geometries
        if item.representation is PlanningGeometryRepresentation.TRIANGLE_MESH
    )
    assert geometry.sha256 is not None
    world = provider.sessions[0].returned_world
    assert type(world) is _PlanningWorldProxy
    try:
        resource = root.open_resource(
            geometry.geometry_id,
            geometry.representation,
            generation=snapshot.generation,
            catalog_revision=snapshot.catalog_revision,
            sha256=geometry.sha256,
            timeout=2,
        )
        assert world.resource_calls == 1
        assert resource.descriptor.byte_size == 216
        assert resource.descriptor.sha256 == geometry.sha256
        assert not hasattr(resource, "lease")
        registry = adapter._planning_resource_leases
        assert tuple(registry) == (resource.token,)
        assert registry[resource.token].lease is not resource

        first = root.read_resource(resource, 0, 100, generation=1, timeout=2)
        second = root.read_resource(resource.token, 100, 116, generation=1, timeout=2)
        assert hashlib.sha256(first + second).hexdigest() == resource.sha256
        with pytest.raises(_RawPlanningResourceError, match="64 MiB"):
            root.read_resource(resource, 0, 64 * 1024 * 1024 + 1, generation=1, timeout=2)

        root.close_resource(resource, generation=1, timeout=2)
        root.close_resource(resource, generation=1, timeout=2)
        assert not hasattr(adapter, "_planning_resource_leases")
    finally:
        runtime.close(timeout=2)


def test_reset_revokes_opaque_resource_and_native_lease(plan_factory) -> None:
    runtime, root, adapter, _ = _resource_runtime(plan_factory, run_id="raw-resource-reset")
    snapshot = root.snapshot()
    geometry = next(
        item
        for item in snapshot.catalog.geometries
        if item.representation is PlanningGeometryRepresentation.TRIANGLE_MESH
    )
    assert geometry.sha256 is not None
    resource = root.open_resource(
        geometry.geometry_id,
        geometry.representation,
        generation=1,
        catalog_revision=snapshot.catalog_revision,
        sha256=geometry.sha256,
        timeout=2,
    )
    native = adapter._planning_resource_leases[resource.token].lease
    try:
        runtime.reset(timeout=2)
        assert native.closed
        assert not hasattr(adapter, "_planning_resource_leases")
        with pytest.raises(_RawPlanningResourceError, match="stale"):
            root.read_resource(resource, generation=1, timeout=2)
        assert root.snapshot().generation == 2
    finally:
        runtime.close(timeout=2)


def test_hostile_native_resource_exception_is_scrubbed_and_not_retained(plan_factory) -> None:
    runtime, root, adapter, provider = _resource_runtime(plan_factory, run_id="raw-resource-hostile")
    snapshot = root.snapshot()
    geometry = next(
        item
        for item in snapshot.catalog.geometries
        if item.representation is PlanningGeometryRepresentation.TRIANGLE_MESH
    )
    assert geometry.sha256 is not None
    world = provider.sessions[0].returned_world
    assert type(world) is _PlanningWorldProxy
    retained: list[weakref.ReferenceType[object]] = []

    class Payload:
        pass

    def fail_resolution(geometry_id, representation=None, environment_index: int = 0):
        payload = Payload()
        retained.append(weakref.ref(payload))
        error = RuntimeError("native-secret-must-not-escape")
        error.payload = payload
        raise error

    world.resolve_planning_geometry = fail_resolution
    try:
        with pytest.raises(_RawPlanningResourceError) as captured:
            root.open_resource(
                geometry.geometry_id,
                geometry.representation,
                generation=1,
                catalog_revision=snapshot.catalog_revision,
                sha256=geometry.sha256,
                timeout=2,
            )
        assert captured.value.kind == "unavailable"
        assert "native-secret" not in str(captured.value)
        assert not hasattr(adapter, "_planning_resource_leases")
        gc.collect()
        assert retained and retained[0]() is None
    finally:
        runtime.close(timeout=2)


def test_invalid_resource_lease_close_failure_is_retained_for_revoke_retry(plan_factory) -> None:
    runtime, root, adapter, provider = _resource_runtime(plan_factory, run_id="raw-resource-invalid-close")
    snapshot = root.snapshot()
    geometry = next(
        item
        for item in snapshot.catalog.geometries
        if item.representation is PlanningGeometryRepresentation.TRIANGLE_MESH
    )
    assert geometry.sha256 is not None
    world = provider.sessions[0].returned_world
    assert type(world) is _PlanningWorldProxy
    original_resolve = world.resolve_planning_geometry

    class InvalidFlakyLease:
        def __init__(self, inner) -> None:
            self.inner = inner
            self.close_calls = 0

        @property
        def descriptor(self):
            return replace(self.inner.descriptor, sha256="0" * 64)

        @property
        def closed(self) -> bool:
            return self.inner.closed

        def read(self, offset: int = 0, length: int | None = None) -> bytes:
            return self.inner.read(offset, length)

        def close(self) -> None:
            self.close_calls += 1
            if self.close_calls == 1:
                raise RuntimeError("first invalid-lease close fails")
            self.inner.close()

    leases: list[InvalidFlakyLease] = []

    def resolve(geometry_id, representation=None, environment_index: int = 0):
        lease = InvalidFlakyLease(original_resolve(geometry_id, representation, environment_index))
        leases.append(lease)
        return lease

    world.resolve_planning_geometry = resolve
    try:
        with pytest.raises(_RawPlanningResourceError) as captured:
            root.open_resource(
                geometry.geometry_id,
                geometry.representation,
                generation=1,
                catalog_revision=snapshot.catalog_revision,
                sha256=geometry.sha256,
                timeout=2,
            )
        assert captured.value.kind == "integrity"
        assert len(leases) == 1 and leases[0].close_calls == 1
        assert hasattr(adapter, "_planning_cleanup_leases")

        runtime.reset(timeout=2)
        assert leases[0].close_calls >= 2
        assert leases[0].closed
        assert not hasattr(adapter, "_planning_cleanup_leases")
    finally:
        runtime.close(timeout=2)


def test_resource_read_rejects_native_short_read_and_closes_lease(plan_factory) -> None:
    runtime, root, adapter, provider = _resource_runtime(plan_factory, run_id="raw-resource-short-read")
    snapshot = root.snapshot()
    geometry = next(
        item
        for item in snapshot.catalog.geometries
        if item.representation is PlanningGeometryRepresentation.TRIANGLE_MESH
    )
    assert geometry.sha256 is not None
    world = provider.sessions[0].returned_world
    assert type(world) is _PlanningWorldProxy
    original_resolve = world.resolve_planning_geometry

    class ShortLease:
        def __init__(self, inner) -> None:
            self.inner = inner

        @property
        def descriptor(self):
            return self.inner.descriptor

        @property
        def closed(self) -> bool:
            return self.inner.closed

        def read(self, offset: int = 0, length: int | None = None) -> bytes:
            payload = self.inner.read(offset, length)
            return payload[:-1] if payload else payload

        def close(self) -> None:
            self.inner.close()

    world.resolve_planning_geometry = lambda geometry_id, representation=None, environment_index=0: ShortLease(
        original_resolve(geometry_id, representation, environment_index)
    )
    try:
        resource = root.open_resource(
            geometry.geometry_id,
            geometry.representation,
            generation=1,
            catalog_revision=snapshot.catalog_revision,
            sha256=geometry.sha256,
            timeout=2,
        )
        with pytest.raises(_RawPlanningResourceError) as captured:
            root.read_resource(resource, 0, 10, generation=1, timeout=2)
        assert captured.value.kind == "integrity"
        root.close_resource(resource, generation=1, timeout=2)
        assert not hasattr(adapter, "_planning_resource_leases")
    finally:
        runtime.close(timeout=2)


def test_resource_open_racing_reset_never_revives_old_generation(plan_factory) -> None:
    runtime, root, adapter, provider = _resource_runtime(plan_factory, run_id="raw-resource-reset-race")
    snapshot = root.snapshot()
    geometry = next(
        item
        for item in snapshot.catalog.geometries
        if item.representation is PlanningGeometryRepresentation.TRIANGLE_MESH
    )
    assert geometry.sha256 is not None
    world = provider.sessions[0].returned_world
    assert type(world) is _PlanningWorldProxy
    original_resolve = world.resolve_planning_geometry
    entered = threading.Event()
    release = threading.Event()
    native_leases: list[object] = []
    opened: dict[str, object] = {}
    reset_result: dict[str, object] = {}

    def blocking_resolve(geometry_id, representation=None, environment_index: int = 0):
        entered.set()
        if not release.wait(2):
            raise RuntimeError("test resource release timed out")
        native = original_resolve(geometry_id, representation, environment_index)
        native_leases.append(native)
        return native

    def open_resource() -> None:
        try:
            opened["resource"] = root.open_resource(
                geometry.geometry_id,
                geometry.representation,
                generation=1,
                catalog_revision=snapshot.catalog_revision,
                sha256=geometry.sha256,
                timeout=3,
            )
        except BaseException as error:
            opened["error"] = error

    def reset() -> None:
        try:
            reset_result["snapshot"] = runtime.reset(timeout=3)
        except BaseException as error:
            reset_result["error"] = error

    world.resolve_planning_geometry = blocking_resolve
    opener = threading.Thread(target=open_resource)
    resetting = threading.Thread(target=reset)
    opener.start()
    assert entered.wait(2)
    resetting.start()
    release.set()
    opener.join(4)
    resetting.join(4)
    try:
        assert not opener.is_alive() and not resetting.is_alive()
        assert "error" not in reset_result
        assert root.snapshot().generation == 2
        assert not hasattr(adapter, "_planning_resource_leases")
        assert native_leases and all(lease.closed for lease in native_leases)
        if "resource" in opened:
            with pytest.raises(_RawPlanningResourceError, match="stale"):
                root.read_resource(opened["resource"], generation=1, timeout=2)
        else:
            assert isinstance(opened.get("error"), _RawPlanningResourceError)
    finally:
        runtime.close(timeout=2)


def test_one_hundred_reset_resource_revoke_cycles_are_bounded(plan_factory) -> None:
    runtime, root, adapter, provider = _resource_runtime(plan_factory, run_id="raw-resource-100-reset")
    kernel = runtime._RuntimeService__kernel
    final_native = None
    try:
        for expected_generation in range(1, 101):
            snapshot = root.snapshot(generation=expected_generation)
            geometry = next(
                item
                for item in snapshot.catalog.geometries
                if item.representation is PlanningGeometryRepresentation.TRIANGLE_MESH
            )
            assert geometry.sha256 is not None
            resource = root.open_resource(
                geometry.geometry_id,
                geometry.representation,
                generation=expected_generation,
                catalog_revision=snapshot.catalog_revision,
                sha256=geometry.sha256,
                timeout=2,
            )
            native = adapter._planning_resource_leases[resource.token].lease
            reset = runtime.reset(timeout=2)
            assert reset.generation == expected_generation + 1
            assert native.closed
            assert not hasattr(adapter, "_planning_resource_leases")
        final_snapshot = root.snapshot(generation=101)
        final_geometry = next(
            item
            for item in final_snapshot.catalog.geometries
            if item.representation is PlanningGeometryRepresentation.TRIANGLE_MESH
        )
        assert final_geometry.sha256 is not None
        final_resource = root.open_resource(
            final_geometry.geometry_id,
            final_geometry.representation,
            generation=101,
            catalog_revision=final_snapshot.catalog_revision,
            sha256=final_geometry.sha256,
            timeout=2,
        )
        final_native = adapter._planning_resource_leases[final_resource.token].lease
    finally:
        runtime.close(timeout=3)
    assert root.closed
    assert final_native is not None
    assert final_native.closed
    assert not kernel.authority_thread_alive
    assert not hasattr(adapter, "_planning_resource_leases")
    assert all(session.state.value == "closed" for session in provider.sessions)


def test_resource_revoke_attempts_every_lease_and_retries_failed_close(plan_factory) -> None:
    runtime, root, adapter, provider = _resource_runtime(plan_factory, run_id="raw-resource-close-fault")
    snapshot = root.snapshot()
    geometry = next(
        item
        for item in snapshot.catalog.geometries
        if item.representation is PlanningGeometryRepresentation.TRIANGLE_MESH
    )
    assert geometry.sha256 is not None
    world = provider.sessions[0].returned_world
    assert type(world) is _PlanningWorldProxy
    original_resolve = world.resolve_planning_geometry

    class FlakyCloseLease:
        def __init__(self, inner, *, fail_once: bool) -> None:
            self.inner = inner
            self.fail_once = fail_once
            self.close_calls = 0

        @property
        def descriptor(self):
            return self.inner.descriptor

        @property
        def closed(self) -> bool:
            return self.inner.closed

        def read(self, offset: int = 0, length: int | None = None) -> bytes:
            return self.inner.read(offset, length)

        def close(self) -> None:
            self.close_calls += 1
            if self.fail_once:
                self.fail_once = False
                raise RuntimeError("first close fails")
            self.inner.close()

    wrappers: list[FlakyCloseLease] = []

    def resolve(geometry_id, representation=None, environment_index: int = 0):
        wrapper = FlakyCloseLease(
            original_resolve(geometry_id, representation, environment_index),
            fail_once=not wrappers,
        )
        wrappers.append(wrapper)
        return wrapper

    world.resolve_planning_geometry = resolve
    for _ in range(2):
        root.open_resource(
            geometry.geometry_id,
            geometry.representation,
            generation=1,
            catalog_revision=snapshot.catalog_revision,
            sha256=geometry.sha256,
            timeout=2,
        )
    try:
        with pytest.raises(RuntimeServiceError, match="PLANNING_RESOURCE_UNAVAILABLE"):
            runtime.reset(timeout=2)
        assert len(wrappers) == 2
        assert wrappers[0].close_calls >= 2
        assert wrappers[1].close_calls >= 1
        assert all(wrapper.closed for wrapper in wrappers)
        assert root.closed
        assert not hasattr(adapter, "_planning_resource_leases")
    finally:
        runtime.close(timeout=2)


def test_structural_delta_replaces_catalog_and_revokes_native_resource(plan_factory) -> None:
    runtime, root, adapter, provider = _resource_runtime(plan_factory, run_id="raw-resource-structural")
    runtime.start(timeout=2)
    runtime.pause(timeout=2)
    before = root.snapshot()
    geometry = next(
        item
        for item in before.catalog.geometries
        if item.representation is PlanningGeometryRepresentation.TRIANGLE_MESH
    )
    assert geometry.sha256 is not None
    resource = root.open_resource(
        geometry.geometry_id,
        geometry.representation,
        generation=1,
        catalog_revision=before.catalog_revision,
        sha256=geometry.sha256,
        timeout=2,
    )
    native = adapter._planning_resource_leases[resource.token].lease
    subscription = root.subscribe(capacity=4)
    assert subscription.next(timeout=0).publication is before
    world = provider.sessions[0].returned_world
    assert type(world) is _PlanningWorldProxy

    def structural_delta(base_sequence: int, environment_index: int = 0):
        inner = world.inner
        planning = inner._planning_runtime
        environment = planning.environments[environment_index]
        history = dict(environment.history)
        environment.sequence += 1
        environment.world_revision += 1
        environment.catalog_revision += 1
        publication = inner._planning_stage_rebuild(
            (environment_index,),
            reset=False,
            operation="test.structural_refresh",
        )
        candidate = publication.environments[environment_index]
        current = candidate.history[candidate.sequence]
        history[current.sequence] = current
        candidate.history = history
        inner._planning_publish(publication)
        return inner.planning_scene_delta(base_sequence, environment_index)

    world.planning_scene_delta = structural_delta
    try:
        runtime.single_step(timeout=2)
        update = subscription.next(timeout=1)
        assert update.publication is root.snapshot()
        assert update.publication is not None
        assert update.publication.catalog_revision > before.catalog_revision
        assert update.publication.catalog is not before.catalog
        assert native.closed
        assert not hasattr(adapter, "_planning_resource_leases")
        with pytest.raises(_RawPlanningResourceError, match="stale"):
            root.read_resource(resource, generation=1, timeout=2)
    finally:
        runtime.close(timeout=2)


def test_attachment_delta_apply_publishes_coherent_complete_state(plan_factory) -> None:
    runtime, root, _, provider = _resource_runtime(plan_factory, run_id="raw-attachment")
    runtime.start(timeout=2)
    runtime.pause(timeout=2)
    before = root.snapshot()
    subscription = root.subscribe(capacity=4)
    assert subscription.next(timeout=0).publication is before
    world = provider.sessions[0].returned_world
    assert type(world) is _PlanningWorldProxy

    def attachment_delta(base_sequence: int, environment_index: int = 0):
        current = world.inner.planning_scene_state(environment_index)
        previous = before.state
        delta = PlanningSceneDelta(
            provider_id=current.provider_id,
            world_id=current.world_id,
            generation=current.generation,
            environment_index=environment_index,
            tick=current.tick,
            base_sequence=base_sequence,
            sequence=current.sequence,
            previous_world_revision=previous.world_revision,
            world_revision=current.world_revision,
            previous_catalog_revision=previous.catalog_revision,
            catalog_revision=previous.catalog_revision,
            previous_catalog_content_sha256=previous.catalog_content_sha256,
            catalog_content_sha256=previous.catalog_content_sha256,
            previous_geometry_revision=previous.geometry_revision,
            geometry_revision=previous.geometry_revision,
            previous_transform_revision=previous.transform_revision,
            transform_revision=previous.transform_revision,
            previous_attachment_revision=previous.attachment_revision,
            attachment_revision=previous.attachment_revision + 1,
            kind=PlanningSceneDeltaKind.ATTACHMENT,
            attachments=(),
        )
        applied = delta.apply(before.catalog, before.state)
        assert applied is not None
        return delta

    world.planning_scene_delta = attachment_delta
    try:
        stepped = runtime.single_step(timeout=2)
        update = subscription.next(timeout=1)
        assert update.publication is root.snapshot()
        assert update.publication is not None
        assert update.publication.attachment_revision > before.attachment_revision
        assert update.publication.state.attachments != before.state.attachments
        assert update.publication.state.tick.step_index == stepped.tick
        update.publication.state.validate_against(update.publication.catalog)
    finally:
        runtime.close(timeout=2)
