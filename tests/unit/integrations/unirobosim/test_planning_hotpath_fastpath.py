from __future__ import annotations

from tests.unit.integrations.unirobosim.test_planning_raw_live import (
    _demanded_bundle,
    _resource_runtime,
)
from unirobosim.api import PlanningGeometryRepresentation

from fastsim.integrations.unirobosim import adapter as adapter_module


def test_unchanged_static_revision_reuses_catalog_and_skips_deep_validation(
    plan_factory,
    monkeypatch,
) -> None:
    validation_calls = 0
    original = adapter_module._invoke

    def counted_invoke(operation, backend, callback):
        nonlocal validation_calls
        if operation == "planning_scene.validate":
            validation_calls += 1
        return original(operation, backend, callback)

    monkeypatch.setattr(adapter_module, "_invoke", counted_invoke)
    bundle, root, world = _demanded_bundle(plan_factory, run_id="raw-static-attestation")
    try:
        initial = root.snapshot()
        initial_catalog_reads = world.catalog_captures
        initial_state_reads = world.state_captures
        initial_validations = validation_calls

        stepped = bundle.runtime.single_step(timeout=2)
        refreshed = root.capture(timeout=2)

        assert refreshed is root.snapshot()
        assert refreshed.catalog is initial.catalog
        assert refreshed.sim_tick == stepped.tick
        assert world.catalog_captures == initial_catalog_reads
        assert world.state_captures == initial_state_reads + 1
        assert validation_calls == initial_validations

        assert root.capture(timeout=2) is refreshed
        assert world.catalog_captures == initial_catalog_reads
        assert world.state_captures == initial_state_reads + 1
        assert validation_calls == initial_validations
    finally:
        bundle.close(timeout=2)


def test_resource_open_uses_revision_index_without_recapturing_catalog(
    plan_factory,
) -> None:
    runtime, root, adapter, provider = _resource_runtime(
        plan_factory,
        run_id="raw-resource-index",
    )
    snapshot = root.snapshot()
    geometry = next(
        item
        for item in snapshot.catalog.geometries
        if item.representation is PlanningGeometryRepresentation.TRIANGLE_MESH
    )
    assert geometry.sha256 is not None
    world = provider.sessions[0].returned_world
    before_catalog_reads = world.catalog_captures
    try:
        resource = root.open_resource(
            geometry.geometry_id,
            geometry.representation,
            generation=snapshot.generation,
            catalog_revision=snapshot.catalog_revision,
            sha256=geometry.sha256,
            timeout=2,
        )
        assert world.catalog_captures == before_catalog_reads
        assert adapter._planning_static_view is not None
        assert adapter._planning_static_view.geometry_by_id[geometry.geometry_id] is geometry
        root.close_resource(resource, generation=snapshot.generation, timeout=2)
    finally:
        runtime.close(timeout=2)
