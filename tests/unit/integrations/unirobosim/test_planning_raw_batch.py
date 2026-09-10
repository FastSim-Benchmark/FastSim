from __future__ import annotations

import asyncio
from dataclasses import replace
from types import MethodType

import pytest
from tests.unit.integrations.unirobosim.planning_raw_batch_benchmark import (
    _projection,
    _requests,
    _runtime,
)
from tests.unit.integrations.unirobosim.test_planning_raw_live import _resource_runtime
from unirobosim.api import PlanningGeometryRepresentation

from fastsim.integrations.unirobosim import adapter as adapter_module
from fastsim.integrations.unirobosim._planning_raw import (
    _RawPlanningResourceError,
    _RawPlanningResourceRequest,
    _RawPlanningResourceSpan,
)


def _mesh_request(root):
    snapshot = root.snapshot()
    geometry = next(
        item
        for item in snapshot.catalog.geometries
        if item.representation is PlanningGeometryRepresentation.TRIANGLE_MESH
    )
    assert geometry.sha256 is not None
    return snapshot, _RawPlanningResourceRequest(
        geometry.geometry_id,
        geometry.representation,
        geometry.sha256,
    )


def _trace_authority_operations(root):
    operations: list[str] = []
    original = root._RawPlanningRoot__submit_read

    def submit(request):
        operations.append(request.operation)
        return original(request)

    root._RawPlanningRoot__submit_read = submit
    return operations


def test_open_and_close_batch_each_use_one_mailbox_and_preserve_order(plan_factory) -> None:
    runtime, root, adapter, provider = _resource_runtime(plan_factory, run_id="raw-batch-mailbox")
    snapshot, request = _mesh_request(root)
    requests = (request,) * 64
    world = provider.sessions[0].returned_world
    operations = _trace_authority_operations(root)
    try:
        batch = root.open_resources(
            requests,
            generation=snapshot.generation,
            catalog_revision=snapshot.catalog_revision,
            timeout=2,
        )

        assert len(batch.resources) == len(requests)
        assert all(resource is batch.resources[0] for resource in batch.resources)
        assert tuple(resource.geometry_id for resource in batch.resources) == tuple(
            item.geometry_id for item in requests
        )
        assert operations == ["planning_geometry.open_many"]
        assert world.resource_calls == 1
        assert len(adapter._planning_resource_leases) == 1

        root.close_resources(batch.resources, generation=snapshot.generation, timeout=2)
        assert operations == ["planning_geometry.open_many", "planning_geometry.close_many"]
        assert not hasattr(adapter, "_planning_resource_leases")

        root.close_resources(batch.resources, generation=snapshot.generation, timeout=2)
        assert operations == ["planning_geometry.open_many", "planning_geometry.close_many"]
    finally:
        runtime.close(timeout=2)


def test_single_open_and_close_delegate_to_batch_authority_requests(plan_factory) -> None:
    runtime, root, _, _ = _resource_runtime(plan_factory, run_id="raw-single-via-batch")
    snapshot, request = _mesh_request(root)
    operations = _trace_authority_operations(root)
    try:
        resource = root.open_resource(
            request.geometry_id,
            request.representation,
            generation=snapshot.generation,
            catalog_revision=snapshot.catalog_revision,
            sha256=request.sha256,
            timeout=2,
        )
        root.close_resource(resource, generation=snapshot.generation, timeout=2)
        assert operations == ["planning_geometry.open_many", "planning_geometry.close_many"]
    finally:
        runtime.close(timeout=2)


def test_unique_batch_results_follow_request_order(tmp_path) -> None:
    plan, projection = _projection(3, tmp_path)
    runtime, root, adapter, world = _runtime(plan, projection, run_id="raw-batch-order")
    snapshot, requests = _requests(root, 3)
    requested = (requests[2], requests[0], requests[2], requests[1])
    operations = _trace_authority_operations(root)
    try:
        batch = root.open_resources(
            requested,
            generation=snapshot.generation,
            catalog_revision=snapshot.catalog_revision,
            timeout=2,
        )
        assert tuple(resource.geometry_id for resource in batch.resources) == tuple(
            request.geometry_id for request in requested
        )
        assert batch.resources[0] is batch.resources[2]
        assert len({resource.token for resource in batch.resources}) == 3
        assert len(adapter._planning_resource_leases) == 3
        assert world.resource_calls == 3
        assert operations == ["planning_geometry.open_many"]
        root.close_resources(batch.resources, generation=snapshot.generation, timeout=2)
    finally:
        runtime.close(timeout=2)


def test_batch_commit_failure_closes_every_temporary_native_lease(
    plan_factory,
    monkeypatch,
) -> None:
    runtime, root, adapter, provider = _resource_runtime(plan_factory, run_id="raw-batch-atomic")
    snapshot, request = _mesh_request(root)
    world = provider.sessions[0].returned_world
    original_resolve = world.resolve_planning_geometry
    leases: list[object] = []

    def resolve(geometry_id, representation=None, environment_index=0):
        lease = original_resolve(geometry_id, representation, environment_index)
        leases.append(lease)
        return lease

    world.resolve_planning_geometry = resolve

    def fail_token_generation(_size):
        raise RuntimeError("injected batch token failure")

    monkeypatch.setattr(adapter_module.secrets, "token_hex", fail_token_generation)
    try:
        with pytest.raises(_RawPlanningResourceError) as captured:
            root.open_resources(
                (request,),
                generation=snapshot.generation,
                catalog_revision=snapshot.catalog_revision,
                timeout=2,
            )
        assert captured.value.kind == "unavailable"
        assert len(leases) == 1 and leases[0].closed
        assert not hasattr(adapter, "_planning_resource_leases")
        assert not hasattr(adapter, "_planning_cleanup_leases")
    finally:
        runtime.close(timeout=2)


def test_mid_batch_native_failure_closes_all_earlier_temporary_leases(tmp_path) -> None:
    plan, projection = _projection(3, tmp_path)
    runtime, root, adapter, world = _runtime(plan, projection, run_id="raw-batch-mid-failure")
    snapshot, requests = _requests(root, 3)
    original_resolve = world.resolve_planning_geometry
    leases: list[object] = []
    calls = 0

    def resolve(geometry_id, representation=None, environment_index=0):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("injected second native resolve failure")
        lease = original_resolve(geometry_id, representation, environment_index)
        leases.append(lease)
        return lease

    world.resolve_planning_geometry = resolve
    operations = _trace_authority_operations(root)
    try:
        with pytest.raises(_RawPlanningResourceError) as captured:
            root.open_resources(
                requests,
                generation=snapshot.generation,
                catalog_revision=snapshot.catalog_revision,
                timeout=2,
            )
        assert captured.value.kind == "unavailable"
        assert calls == 2
        assert len(leases) == 1 and leases[0].closed
        assert operations == ["planning_geometry.open_many"]
        assert not hasattr(adapter, "_planning_resource_leases")
        assert not hasattr(adapter, "_planning_cleanup_leases")
    finally:
        runtime.close(timeout=2)


def test_reset_revokes_every_batch_handle_and_native_lease(plan_factory) -> None:
    runtime, root, adapter, _ = _resource_runtime(plan_factory, run_id="raw-batch-reset")
    snapshot, request = _mesh_request(root)
    batch = root.open_resources(
        (request, request),
        generation=snapshot.generation,
        catalog_revision=snapshot.catalog_revision,
        timeout=2,
    )
    native = adapter._planning_resource_leases[batch.resources[0].token].lease
    try:
        reset = runtime.reset(timeout=2)
        assert reset.generation == snapshot.generation + 1
        assert native.closed
        assert not hasattr(adapter, "_planning_resource_leases")
        for resource in batch.resources:
            with pytest.raises(_RawPlanningResourceError, match="stale"):
                root.read_resource(resource, generation=snapshot.generation, timeout=2)
    finally:
        runtime.close(timeout=2)


def test_validate_resources_has_no_authority_work_and_preserves_duplicate_handles(plan_factory) -> None:
    runtime, root, _, _ = _resource_runtime(plan_factory, run_id="raw-batch-validate")
    snapshot, request = _mesh_request(root)
    try:
        resources = root.open_resources(
            (request, request),
            generation=snapshot.generation,
            catalog_revision=snapshot.catalog_revision,
            timeout=2,
        ).resources
        operations = _trace_authority_operations(root)
        assert resources[0] is resources[1]
        root.validate_resources(resources, generation=snapshot.generation)
        root.validate_resources((), generation=snapshot.generation)
        assert operations == []

        copied = replace(resources[0])
        assert copied == resources[0] and copied is not resources[0]
        with pytest.raises(_RawPlanningResourceError) as captured:
            root.validate_resources((copied,), generation=snapshot.generation)
        assert captured.value.kind == "stale_generation"
        assert operations == []
    finally:
        runtime.close(timeout=2)


@pytest.mark.parametrize("reason", ["reset", "token_close", "token_revoke", "root_close"])
def test_validate_resources_rejects_revoked_handles_without_authority_work(plan_factory, reason) -> None:
    runtime, root, _, _ = _resource_runtime(plan_factory, run_id=f"raw-batch-validate-{reason}")
    snapshot, request = _mesh_request(root)
    try:
        resources = root.open_resources(
            (request,),
            generation=snapshot.generation,
            catalog_revision=snapshot.catalog_revision,
            timeout=2,
        ).resources
        root.validate_resources(resources, generation=snapshot.generation)
        if reason == "reset":
            runtime.reset(timeout=2)
        elif reason == "token_close":
            root.close_resources(resources, generation=snapshot.generation, timeout=2)
        elif reason == "token_revoke":
            root._revoke_resource_tokens()
        else:
            root.close(timeout=2)
        operations = _trace_authority_operations(root)
        with pytest.raises(_RawPlanningResourceError) as captured:
            root.validate_resources(resources, generation=snapshot.generation)
        assert captured.value.kind == "stale_generation"
        assert operations == []
    finally:
        runtime.close(timeout=2)


@pytest.mark.parametrize("field", ["catalog_revision", "catalog_content_sha256", "geometry_revision"])
def test_validate_resources_checks_each_catalog_stamp_without_authority_work(plan_factory, field) -> None:
    runtime, root, _, _ = _resource_runtime(plan_factory, run_id=f"raw-batch-validate-{field}")
    snapshot, request = _mesh_request(root)
    try:
        resources = root.open_resources(
            (request,),
            generation=snapshot.generation,
            catalog_revision=snapshot.catalog_revision,
            timeout=2,
        ).resources
        value = getattr(snapshot, field)
        # A detached publication can advance before the mapper consumes it.
        # Retain the token here to test the stamp check independently of revocation.
        root._publish(
            replace(snapshot, sequence=snapshot.sequence + 1, **{field: "0" * 64 if type(value) is str else value + 1})
        )
        operations = _trace_authority_operations(root)
        with pytest.raises(_RawPlanningResourceError) as captured:
            root.validate_resources(resources, generation=snapshot.generation)
        assert captured.value.kind == "stale_generation"
        assert operations == []
    finally:
        runtime.close(timeout=2)


@pytest.mark.parametrize("resources,generation", [([], 1), (("token",), 1), ((), True), ((), 0)])
def test_validate_resources_rejects_invalid_inputs_without_authority_work(plan_factory, resources, generation) -> None:
    runtime, root, _, _ = _resource_runtime(plan_factory, run_id="raw-batch-validate-input")
    operations = _trace_authority_operations(root)
    try:
        with pytest.raises(_RawPlanningResourceError) as captured:
            root.validate_resources(resources, generation=generation)
        assert captured.value.kind == "lookup"
        assert operations == []
    finally:
        runtime.close(timeout=2)


@pytest.mark.parametrize("reason", ["reset", "catalog", "token_close"])
def test_provider_cached_read_rechecks_real_raw_validity_before_mapper_refresh(tmp_path, reason) -> None:
    from tests.unit.integrations.unirobosim.planning_public_geometry_benchmark import _public_projection

    from fastsim.api.geometry import GeometryResourceReadRequest, SceneGeometryError, SceneGeometryErrorCode
    from fastsim.application._planning_provider import create_planning_read_provider

    plan, projection = _public_projection(1, tmp_path)
    runtime, root, _, _ = _runtime(plan, projection, run_id=f"provider-raw-cache-{reason}")
    provider = None
    try:
        provider = create_planning_read_provider(plan, root)
        snapshot, request = _mesh_request(root)
        batch = asyncio.run(provider.resolve_geometry_many((request.geometry_id,)))
        reads = (GeometryResourceReadRequest(request.geometry_id, 0, 4),)
        first = batch.read_many(reads)
        operations = _trace_authority_operations(root)
        assert batch.read_many(tuple(replace(item) for item in reads)) == first
        assert operations == []
        if reason == "reset":
            runtime.reset(timeout=2)
        elif reason == "catalog":
            root._publish(
                replace(snapshot, sequence=snapshot.sequence + 1, geometry_revision=snapshot.geometry_revision + 1)
            )
        else:
            root.close_resources(
                tuple(root._RawPlanningRoot__resources.values()),
                generation=snapshot.generation,
                timeout=2,
            )
        operations.clear()
        with pytest.raises(SceneGeometryError) as captured:
            batch.read_many(tuple(replace(item) for item in reads))
        assert captured.value.code == SceneGeometryErrorCode.RESOURCE_LEASE_REVOKED.value
        assert "planning_geometry.read_many" not in operations
        assert "planning_geometry.open_many" not in operations
    finally:
        if provider is not None:
            provider.close()
        runtime.close(timeout=2)


def test_empty_batch_is_ordered_and_does_not_submit_authority_work(plan_factory) -> None:
    runtime, root, _, _ = _resource_runtime(plan_factory, run_id="raw-batch-empty")
    snapshot = root.snapshot()
    operations = _trace_authority_operations(root)
    try:
        batch = root.open_resources(
            (),
            generation=snapshot.generation,
            catalog_revision=snapshot.catalog_revision,
            timeout=2,
        )
        assert batch.resources == ()
        assert operations == []
        root.close_resources((), generation=snapshot.generation, timeout=2)
        assert operations == []
    finally:
        runtime.close(timeout=2)


def test_native_batch_and_bulk_read_each_use_one_call_and_close_as_one_group(tmp_path) -> None:
    plan, projection = _projection(3, tmp_path)
    runtime, root, adapter, world = _runtime(plan, projection, run_id="raw-native-batch")
    if not hasattr(world.inner, "resolve_planning_geometries"):
        runtime.close(timeout=2)
        pytest.skip("installed UniRoboSim does not expose the optional native batch SPI")
    snapshot, requests = _requests(root, 3)
    batch_calls = 0

    def resolve_many(proxy, native_requests, environment_index=0):
        nonlocal batch_calls
        batch_calls += 1
        return proxy.inner.resolve_planning_geometries(native_requests, environment_index)

    world.resolve_planning_geometries = MethodType(resolve_many, world)
    operations = _trace_authority_operations(root)
    try:
        batch = root.open_resources(
            requests,
            generation=snapshot.generation,
            catalog_revision=snapshot.catalog_revision,
            timeout=2,
        )
        assert batch_calls == 1
        assert world.resource_calls == 0
        registered = tuple(adapter._planning_resource_leases[item.token] for item in batch.resources)
        assert len({id(item.lease) for item in registered}) == 1
        native_lease = registered[0].lease

        spans = tuple(_RawPlanningResourceSpan(resource) for resource in batch.resources)
        payloads = root.read_resources(spans, generation=snapshot.generation, timeout=2)
        assert len(payloads) == 3 and all(type(payload) is bytes and payload for payload in payloads)
        assert world.inner._planning_runtime.geometry_batch_reads == 1
        assert operations == ["planning_geometry.open_many", "planning_geometry.read_many"]

        root.close_resource(batch.resources[0], generation=snapshot.generation, timeout=2)
        assert not native_lease.closed
        assert len(adapter._planning_resource_leases) == 2
        root.close_resources(batch.resources[1:], generation=snapshot.generation, timeout=2)
        assert native_lease.closed
        assert not hasattr(adapter, "_planning_resource_leases")
    finally:
        runtime.close(timeout=2)


def test_bulk_read_preserves_duplicate_outputs_but_reads_native_span_once(tmp_path) -> None:
    plan, projection = _projection(1, tmp_path)
    runtime, root, _, world = _runtime(plan, projection, run_id="raw-native-read-dedupe")
    if not hasattr(world.inner, "resolve_planning_geometries"):
        runtime.close(timeout=2)
        pytest.skip("installed UniRoboSim does not expose the optional native batch SPI")
    snapshot, requests = _requests(root, 1)

    def resolve_many(proxy, native_requests, environment_index=0):
        return proxy.inner.resolve_planning_geometries(native_requests, environment_index)

    world.resolve_planning_geometries = MethodType(resolve_many, world)
    try:
        resource = root.open_resources(
            requests,
            generation=snapshot.generation,
            catalog_revision=snapshot.catalog_revision,
            timeout=2,
        ).resources[0]
        spans = (_RawPlanningResourceSpan(resource),) * 64
        payloads = root.read_resources(spans, generation=snapshot.generation, timeout=2)
        assert len(payloads) == 64
        assert all(payload is payloads[0] for payload in payloads)
        assert world.inner._planning_runtime.geometry_batch_reads == 1
        root.close_resource(resource, generation=snapshot.generation, timeout=2)
    finally:
        runtime.close(timeout=2)


def test_warm_batch_cache_is_one_identity_bounded_entry_and_close_clears_it(tmp_path) -> None:
    plan, projection = _projection(3, tmp_path)
    runtime, root, _, world = _runtime(plan, projection, run_id="raw-native-read-warm-cache")
    if not hasattr(world.inner, "resolve_planning_geometries"):
        runtime.close(timeout=2)
        pytest.skip("installed UniRoboSim does not expose the optional native batch SPI")
    snapshot, requests = _requests(root, 3)

    def resolve_many(proxy, native_requests, environment_index=0):
        return proxy.inner.resolve_planning_geometries(native_requests, environment_index)

    world.resolve_planning_geometries = MethodType(resolve_many, world)
    operations = _trace_authority_operations(root)
    try:
        resources = root.open_resources(
            requests,
            generation=snapshot.generation,
            catalog_revision=snapshot.catalog_revision,
            timeout=2,
        ).resources
        spans = tuple(_RawPlanningResourceSpan(resource) for resource in resources)
        first = root.read_resources(spans, generation=snapshot.generation, timeout=2)
        operations_after_first = tuple(operations)
        native_reads = world.inner._planning_runtime.geometry_batch_reads

        warm = root.read_resources(spans, generation=snapshot.generation, timeout=2)
        assert warm is first
        assert tuple(operations) == operations_after_first
        assert world.inner._planning_runtime.geometry_batch_reads == native_reads

        equal_spans = tuple(
            _RawPlanningResourceSpan(span.resource, span.offset, span.length) for span in spans
        )
        assert equal_spans == spans and equal_spans is not spans
        equal = root.read_resources(equal_spans, generation=snapshot.generation, timeout=2)
        assert equal == first
        assert operations[-1] == "planning_geometry.read_many"
        assert len(operations) == len(operations_after_first) + 1
        assert world.inner._planning_runtime.geometry_batch_reads == native_reads
        cached = root._RawPlanningRoot__last_read_batch
        assert cached is not None and cached[0] is equal_spans

        root.close_resources(resources, generation=snapshot.generation, timeout=2)
        assert root._RawPlanningRoot__last_read_batch is None
    finally:
        runtime.close(timeout=2)


def test_bulk_read_budget_fails_before_authority_submission(plan_factory, monkeypatch) -> None:
    runtime, root, _, _ = _resource_runtime(plan_factory, run_id="raw-read-budget")
    snapshot, request = _mesh_request(root)
    operations = _trace_authority_operations(root)
    try:
        resource = root.open_resource(
            request.geometry_id,
            request.representation,
            generation=snapshot.generation,
            catalog_revision=snapshot.catalog_revision,
            sha256=request.sha256,
            timeout=2,
        )
        monkeypatch.setattr(
            "fastsim.integrations.unirobosim._planning_raw._MAX_RESOURCE_BATCH_READ_BYTES",
            1,
        )
        with pytest.raises(_RawPlanningResourceError, match="512 MiB"):
            root.read_resources(
                (_RawPlanningResourceSpan(resource),),
                generation=snapshot.generation,
                timeout=2,
            )
        assert operations == ["planning_geometry.open_many"]
        root.close_resource(resource, generation=snapshot.generation, timeout=2)
    finally:
        runtime.close(timeout=2)
