from __future__ import annotations

import argparse
import gc
import json
import math
from dataclasses import replace
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from types import MethodType

import psutil
from tests.unit.integrations.unirobosim.conftest import plan_factory
from tests.unit.integrations.unirobosim.test_planning_raw_initial import (
    _SERVICES,
    _EntryPoint,
    _PlanningWorldProxy,
    _plugin,
    _Provider,
)
from unirobosim.api import EntityKind, EntityPath, EntitySpec, FrozenMap

from fastsim.integrations.unirobosim._planning_raw import (
    _RawPlanningBridge,
    _RawPlanningResourceRequest,
    _RawPlanningResourceSpan,
    _RawPlanningRoot,
)
from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter
from fastsim.integrations.unirobosim.projection import project_execution_plan
from fastsim.runtime import RuntimeKernel, RuntimeOptions, RuntimeService


def _projection(resource_count: int, temporary: Path):
    make_plan = plan_factory.__wrapped__(temporary)
    plan = make_plan(plugins={"reader": _plugin(required=_SERVICES, accessible=_SERVICES)})
    projection = project_execution_plan(plan)
    resources = tuple(
        EntitySpec(
            EntityPath(f"/batch_{index:05d}"),
            EntityKind.RIGID_BODY,
            asset_uri=f"asset://planning-batch-{index}",
            metadata=FrozenMap(
                {
                    "planning_motion_class": "static",
                    "fake_planning_collision_authority": "effective_native",
                }
            ),
        )
        for index in range(resource_count)
    )
    world_spec = replace(
        projection.world_spec,
        entities=(*projection.world_spec.entities, *resources),
    )
    return plan, replace(projection, world_spec=world_spec)


def _runtime(plan, projection, *, run_id: str):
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
    runtime.prepare(timeout=120)
    world = provider.sessions[0].returned_world
    assert type(world) is _PlanningWorldProxy
    return runtime, root, adapter, world


def _requests(root, expected: int):
    snapshot = root.snapshot()
    geometries = tuple(
        item
        for item in snapshot.catalog.geometries
        if item.sha256 is not None and item.resolution_key is not None
    )
    assert len(geometries) == expected
    return snapshot, tuple(
        _RawPlanningResourceRequest(
            item.geometry_id,
            item.representation,
            item.sha256,
        )
        for item in geometries
    )


def _sample(plan, projection, *, resource_count: int, mode: str, sample_index: int):
    runtime, root, adapter, world = _runtime(plan, projection, run_id=f"raw-{mode}-{sample_index}")
    snapshot, requests = _requests(root, resource_count)
    operations: list[str] = []
    native_batch_calls = 0
    if mode == "native_batch":
        if not hasattr(world.inner, "resolve_planning_geometries"):
            runtime.close(timeout=120)
            raise RuntimeError("native_batch mode requires UniRoboSim's optional batch SPI")

        def resolve_many(proxy, native_requests, environment_index=0):
            nonlocal native_batch_calls
            native_batch_calls += 1
            return proxy.inner.resolve_planning_geometries(native_requests, environment_index)

        world.resolve_planning_geometries = MethodType(resolve_many, world)
    original_submit = root._RawPlanningRoot__submit_read

    def traced_submit(request):
        operations.append(request.operation)
        return original_submit(request)

    root._RawPlanningRoot__submit_read = traced_submit
    opened = ()
    try:
        gc.collect()
        objects_before = len(gc.get_objects())
        rss_before = psutil.Process().memory_info().rss
        started = perf_counter()
        if mode in {"batch_fallback", "native_batch"}:
            opened = root.open_resources(
                requests,
                generation=snapshot.generation,
                catalog_revision=snapshot.catalog_revision,
                timeout=120,
            ).resources
        else:
            opened = tuple(
                root.open_resource(
                    request.geometry_id,
                    request.representation,
                    generation=snapshot.generation,
                    catalog_revision=snapshot.catalog_revision,
                    sha256=request.sha256,
                    timeout=120,
                )
                for request in requests
            )
        acquisition_ms = (perf_counter() - started) * 1_000.0
        open_operations = tuple(operations)
        planning_runtime = world.inner._planning_runtime
        hashes_after_acquisition = getattr(planning_runtime, "geometry_hash_calls", None)
        materializations_after_acquisition = planning_runtime.geometry_materializations
        registry = getattr(adapter, "_planning_resource_leases", {})
        native_lease_objects = len({id(item.lease) for item in registry.values()})
        native_groups = len({id(item.group) for item in registry.values() if item.group is not None})
        spans = tuple(_RawPlanningResourceSpan(resource) for resource in opened)
        started = perf_counter()
        if mode == "single_loop":
            payloads = tuple(
                root.read_resource(resource, generation=snapshot.generation, timeout=120)
                for resource in opened
            )
        else:
            payloads = root.read_resources(spans, generation=snapshot.generation, timeout=120)
        payload_ms = (perf_counter() - started) * 1_000.0
        hashes_after_payload = getattr(planning_runtime, "geometry_hash_calls", None)
        materializations_after_payload = planning_runtime.geometry_materializations
        operations_after_payload = tuple(operations)
        started = perf_counter()
        if mode == "single_loop":
            cached_payloads = tuple(
                root.read_resource(resource, generation=snapshot.generation, timeout=120)
                for resource in opened
            )
        else:
            cached_payloads = root.read_resources(spans, generation=snapshot.generation, timeout=120)
        cached_payload_ms = (perf_counter() - started) * 1_000.0
        hashes_after_cached_payload = getattr(planning_runtime, "geometry_hash_calls", None)
        materializations_after_cached_payload = planning_runtime.geometry_materializations
        assert cached_payloads == payloads
        objects_after = len(gc.get_objects())
        rss_after = psutil.Process().memory_info().rss
        root.close_resources(opened, generation=snapshot.generation, timeout=120)
        unique_tokens = len({resource.token for resource in opened})
        first_pass_operations = (
            *operations_after_payload,
            *(item for item in operations if item.endswith("close_many")),
        )
        return {
            "acquisition_ms": acquisition_ms,
            "payload_ms": payload_ms,
            "cached_payload_ms": cached_payload_ms,
            "authority_open_calls": sum(
                operation == "planning_geometry.open_many" for operation in open_operations
            ),
            "authority_read_calls": sum(
                operation in {"planning_geometry.read", "planning_geometry.read_many"}
                for operation in operations_after_payload
            ),
            "authority_cached_read_calls": len(operations) - len(operations_after_payload) - 1,
            "authority_close_calls": sum(
                operation == "planning_geometry.close_many" for operation in operations
            ),
            "authority_total_calls": len(first_pass_operations),
            "native_single_resolve_calls": world.resource_calls,
            "native_batch_resolve_calls": native_batch_calls,
            "native_hash_calls": getattr(planning_runtime, "geometry_hash_calls", None),
            "native_hash_calls_after_acquisition": hashes_after_acquisition,
            "native_hash_calls_after_payload": hashes_after_payload,
            "native_hash_calls_after_cached_payload": hashes_after_cached_payload,
            "native_batch_read_calls": getattr(planning_runtime, "geometry_batch_reads", None),
            "native_materializations": planning_runtime.geometry_materializations,
            "native_materializations_after_acquisition": materializations_after_acquisition,
            "native_materializations_after_payload": materializations_after_payload,
            "native_materializations_after_cached_payload": materializations_after_cached_payload,
            "native_lease_objects": native_lease_objects,
            "native_groups": native_groups,
            "ordered_resources": len(opened),
            "unique_tokens": unique_tokens,
            "payload_count": len(payloads),
            "payload_bytes": sum(len(payload) for payload in payloads),
            "rss_before_bytes": rss_before,
            "rss_after_bytes": rss_after,
            "rss_delta_bytes": rss_after - rss_before,
            "gc_object_delta": objects_after - objects_before,
        }
    finally:
        runtime.close(timeout=120)


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(len(ordered) * fraction) - 1))]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--resources", type=int, default=4_247)
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument(
        "--modes",
        nargs="+",
        choices=("single_loop", "batch_fallback", "native_batch"),
        default=("single_loop", "batch_fallback"),
    )
    parser.add_argument("--output", type=Path)
    arguments = parser.parse_args()
    if arguments.resources <= 0 or arguments.samples <= 0:
        raise SystemExit("resources and samples must be positive")

    with TemporaryDirectory() as directory:
        plan, projection = _projection(arguments.resources, Path(directory))
        results = {
            mode: [
                _sample(
                    plan,
                    projection,
                    resource_count=arguments.resources,
                    mode=mode,
                    sample_index=index,
                )
                for index in range(arguments.samples)
            ]
            for mode in arguments.modes
        }
    summary: dict[str, object] = {
        "resource_count": arguments.resources,
        "samples": arguments.samples,
        "modes": results,
    }
    for mode, samples in results.items():
        for metric in (
            "acquisition_ms",
            "payload_ms",
            "cached_payload_ms",
            "rss_delta_bytes",
            "gc_object_delta",
        ):
            values = [item[metric] for item in samples]
            summary[f"{mode}_{metric}_p50"] = median(values)
            summary[f"{mode}_{metric}_p95"] = _percentile(values, 0.95)
            summary[f"{mode}_{metric}_p99"] = _percentile(values, 0.99)
            summary[f"{mode}_{metric}_max"] = max(values)
    if "single_loop" in results:
        for comparison in ("batch_fallback", "native_batch"):
            if comparison in results:
                summary[f"{comparison}_acquisition_p50_speedup"] = (
                    summary["single_loop_acquisition_ms_p50"]
                    / summary[f"{comparison}_acquisition_ms_p50"]
                )
                summary[f"{comparison}_payload_p50_speedup"] = (
                    summary["single_loop_payload_ms_p50"] / summary[f"{comparison}_payload_ms_p50"]
                )
                summary[f"{comparison}_cached_payload_p50_speedup"] = (
                    summary["single_loop_cached_payload_ms_p50"]
                    / summary[f"{comparison}_cached_payload_ms_p50"]
                )
    encoded = json.dumps(summary, indent=2, sort_keys=True)
    if arguments.output is not None:
        arguments.output.parent.mkdir(parents=True, exist_ok=True)
        arguments.output.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)


if __name__ == "__main__":
    main()
