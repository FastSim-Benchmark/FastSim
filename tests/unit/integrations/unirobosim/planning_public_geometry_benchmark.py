from __future__ import annotations

import argparse
import asyncio
import gc
import hashlib
import json
import math
from collections import Counter
from dataclasses import replace
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from types import MethodType

import psutil
from tests.unit.integrations.unirobosim.planning_raw_batch_benchmark import (
    _projection,
    _runtime,
)

from fastsim.api.geometry import GeometryResourceReadRequest
from fastsim.application._planning_provider import create_planning_read_provider
from fastsim.plan import content_digest, freeze


def _public_projection(resource_count: int, temporary: Path):
    plan, projection = _projection(resource_count, temporary)
    entities = dict(plan.entities)
    entities.update(
        {
            f"objects.batch_{index:05d}": freeze(
                {
                    "component": {
                        "identity": "object://fastsim/planning-benchmark-mesh",
                        "version": "1.0.0",
                    },
                    "kind": "object",
                    "semantics": {"groups": {}},
                }
            )
            for index in range(resource_count)
        }
    )
    provisional = replace(plan, entities=freeze(entities), digest="")
    plan = replace(
        provisional,
        digest=content_digest(provisional.to_dict(include_digest=False, portable=True)),
    )
    metadata = dict(projection.world_spec.metadata)
    metadata["fastsim_plan_digest"] = plan.digest
    world_spec = replace(
        projection.world_spec,
        metadata=type(projection.world_spec.metadata)(metadata),
    )
    projection = replace(
        projection,
        plan_digest=plan.digest,
        plan_content_digest=content_digest(plan.to_dict(include_digest=False, portable=True)),
        world_spec=world_spec,
    )
    return plan, projection


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    position = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * fraction) - 1))
    return ordered[position]


async def _sample(
    plan,
    projection,
    *,
    resource_count: int,
    request_repeats: int,
    mode: str,
    sample_index: int,
) -> dict[str, object]:
    runtime, root, _, world = _runtime(
        plan,
        projection,
        run_id=f"public-geometry-{mode}-{sample_index}",
    )
    native_batch_resolve_calls = 0
    if mode == "compiled_batch":
        if not hasattr(world.inner, "resolve_planning_geometries"):
            runtime.close(timeout=120)
            raise RuntimeError("compiled_batch requires UniRoboSim's optional batch SPI")

        def resolve_many(proxy, native_requests, environment_index=0):
            nonlocal native_batch_resolve_calls
            native_batch_resolve_calls += 1
            return proxy.inner.resolve_planning_geometries(native_requests, environment_index)

        world.resolve_planning_geometries = MethodType(resolve_many, world)

    operations: list[str] = []
    original_submit = root._RawPlanningRoot__submit_read

    def traced_submit(request):
        operations.append(request.operation)
        return original_submit(request)

    root._RawPlanningRoot__submit_read = traced_submit
    provider = None
    resources = []
    batch = None
    try:
        provider = create_planning_read_provider(plan, root)
        catalog = provider.geometry_catalog()
        geometry_ids = tuple(
            entry.geometry_id for entry in catalog.entries if entry.resource_id is not None
        )
        assert len(geometry_ids) == resource_count

        gc.collect()
        rss_before = psutil.Process().memory_info().rss
        objects_before = len(gc.get_objects())
        acquisition_started = perf_counter()
        if mode == "single_resource_loop":
            for geometry_id in geometry_ids:
                resources.append(await provider.resolve_geometry(geometry_id))
            requests = ()
        elif mode == "compiled_batch":
            # None selects the canonical full static catalog.  Both this batch
            # and the immutable request tuple are compiled once per structural
            # geometry revision and intentionally retained across frames.
            batch = await provider.resolve_geometry_many()
            requests = tuple(
                GeometryResourceReadRequest(descriptor.geometry_id)
                for _ in range(request_repeats)
                for descriptor in batch.descriptors
            )
        else:
            raise ValueError(f"unsupported benchmark mode: {mode}")
        acquisition_ms = (perf_counter() - acquisition_started) * 1_000.0
        acquisition_operation_count = len(operations)

        first_started = perf_counter()
        if mode == "single_resource_loop":
            first_payloads = tuple(
                resource.read() for _ in range(request_repeats) for resource in resources
            )
            first_results = None
        else:
            assert batch is not None
            first_results = batch.read_many(requests)
            first_payloads = tuple(result.data for result in first_results)
        first_read_ms = (perf_counter() - first_started) * 1_000.0
        first_read_operation_count = len(operations) - acquisition_operation_count

        warm_started = perf_counter()
        if mode == "single_resource_loop":
            warm_payloads = tuple(
                resource.read() for _ in range(request_repeats) for resource in resources
            )
            warm_results = None
        else:
            assert batch is not None
            warm_results = batch.read_many(requests)
            warm_payloads = tuple(result.data for result in warm_results)
        warm_read_ms = (perf_counter() - warm_started) * 1_000.0
        warm_read_operation_count = (
            len(operations) - acquisition_operation_count - first_read_operation_count
        )

        assert warm_payloads == first_payloads
        if mode == "compiled_batch":
            assert warm_read_operation_count == 0

        # The digest is evidence-only and deliberately outside every measured
        # region.  Production hot-path code does not hash payloads per frame.
        evidence_digest = hashlib.sha256()
        for payload in first_payloads:
            evidence_digest.update(len(payload).to_bytes(8, "little"))
            evidence_digest.update(payload)

        planning_runtime = world.inner._planning_runtime
        rss_after = psutil.Process().memory_info().rss
        objects_after = len(gc.get_objects())
        return {
            "acquisition_ms": acquisition_ms,
            "first_read_ms": first_read_ms,
            "warm_read_ms": warm_read_ms,
            "acquisition_authority_calls": acquisition_operation_count,
            "first_read_authority_calls": first_read_operation_count,
            "warm_read_authority_calls": warm_read_operation_count,
            "authority_operation_counts": dict(sorted(Counter(operations).items())),
            "native_single_resolve_calls": world.resource_calls,
            "native_batch_resolve_calls": native_batch_resolve_calls,
            "native_batch_read_calls": getattr(planning_runtime, "geometry_batch_reads", None),
            "native_hash_calls": getattr(planning_runtime, "geometry_hash_calls", None),
            "native_materializations": planning_runtime.geometry_materializations,
            "payload_count": len(first_payloads),
            "payload_bytes": sum(len(payload) for payload in first_payloads),
            "payload_evidence_sha256": evidence_digest.hexdigest(),
            "warm_result_identity_reused": warm_results is first_results,
            "rss_delta_bytes": rss_after - rss_before,
            "gc_object_delta": objects_after - objects_before,
        }
    finally:
        if batch is not None:
            batch.close()
        for resource in resources:
            resource.close()
        if provider is not None:
            provider.close()
        runtime.close(timeout=120)


def _summarize(
    results: dict[str, list[dict[str, object]]],
    resource_count: int,
    request_repeats: int,
) -> dict[str, object]:
    summary: dict[str, object] = {
        "benchmark": "FastSim public planning geometry API",
        "resource_count": resource_count,
        "request_repeats": request_repeats,
        "samples": len(next(iter(results.values()))),
        "modes": results,
        "measurement_scope": (
            "Public provider API; one static-revision lease/read plan retained across frames"
        ),
    }
    for mode, samples in results.items():
        for metric in (
            "acquisition_ms",
            "first_read_ms",
            "warm_read_ms",
            "rss_delta_bytes",
            "gc_object_delta",
        ):
            values = [float(sample[metric]) for sample in samples]
            summary[f"{mode}_{metric}_p50"] = median(values)
            summary[f"{mode}_{metric}_p95"] = _percentile(values, 0.95)
            summary[f"{mode}_{metric}_p99"] = _percentile(values, 0.99)
            summary[f"{mode}_{metric}_max"] = max(values)
    if "single_resource_loop" in results and "compiled_batch" in results:
        baseline = float(summary["single_resource_loop_warm_read_ms_p50"])
        optimized = float(summary["compiled_batch_warm_read_ms_p50"])
        summary["compiled_batch_warm_read_speedup"] = baseline / optimized
        summary["compiled_batch_first_read_speedup"] = (
            float(summary["single_resource_loop_first_read_ms_p50"])
            / float(summary["compiled_batch_first_read_ms_p50"])
        )
        baseline_digests = {
            sample["payload_evidence_sha256"] for sample in results["single_resource_loop"]
        }
        optimized_digests = {
            sample["payload_evidence_sha256"] for sample in results["compiled_batch"]
        }
        summary["exact_payloads_match_between_modes"] = baseline_digests == optimized_digests
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--resources", type=int, default=4_247)
    parser.add_argument("--request-repeats", type=int, default=1)
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument(
        "--modes",
        nargs="+",
        choices=("single_resource_loop", "compiled_batch"),
        default=("single_resource_loop", "compiled_batch"),
    )
    parser.add_argument("--output", type=Path)
    arguments = parser.parse_args()
    if arguments.resources <= 0 or arguments.samples <= 0 or arguments.request_repeats <= 0:
        raise SystemExit("resources, samples, and request repeats must be positive")

    with TemporaryDirectory() as directory:
        plan, projection = _public_projection(arguments.resources, Path(directory))
        results = {
            mode: [
                asyncio.run(
                    _sample(
                        plan,
                        projection,
                        resource_count=arguments.resources,
                        request_repeats=arguments.request_repeats,
                        mode=mode,
                        sample_index=sample_index,
                    )
                )
                for sample_index in range(arguments.samples)
            ]
            for mode in arguments.modes
        }
    summary = _summarize(results, arguments.resources, arguments.request_repeats)
    encoded = json.dumps(summary, indent=2, sort_keys=True)
    if arguments.output is not None:
        arguments.output.parent.mkdir(parents=True, exist_ok=True)
        arguments.output.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)


if __name__ == "__main__":
    main()
