from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from types import MethodType

from tests.unit.integrations.unirobosim.planning_raw_batch_benchmark import (
    _projection,
    _runtime,
)


def _measure(resource_count: int, samples: int) -> dict[str, object]:
    with TemporaryDirectory() as directory:
        plan, projection = _projection(resource_count, Path(directory))
        projection = replace(
            projection,
            world_spec=replace(
                projection.world_spec,
                physics=replace(
                    projection.world_spec.physics,
                    gravity_m_s2=(0.0, 0.0, 0.0),
                ),
            ),
        )
        full_runtime, full_root, _, _ = _runtime(
            plan,
            projection,
            run_id="planning-changed-benchmark-full",
        )
        changed_runtime, changed_root, _, changed_world = _runtime(
            plan,
            projection,
            run_id="planning-changed-benchmark-native",
        )

        def update(proxy, base_sequence: int, environment_index: int = 0):
            return proxy.inner.planning_scene_update(base_sequence, environment_index)

        changed_world.planning_scene_update = MethodType(update, changed_world)
        full_runtime.start(timeout=10)
        full_runtime.pause(timeout=10)
        changed_runtime.start(timeout=10)
        changed_runtime.pause(timeout=10)
        full_current = full_root.capture(timeout=10)
        changed_root.capture(timeout=10)
        changed_cursor = changed_root._RawPlanningRoot__changed_cursor
        assert changed_cursor is not None
        full_ms: list[float] = []
        changed_ms: list[float] = []
        warm_ms: list[float] = []
        changed_counts: list[int] = []
        try:
            for _ in range(samples):
                full_runtime.single_step(timeout=10)
                started = perf_counter()
                full_current = full_root.capture(generation=full_current.generation, timeout=10)
                full_ms.append((perf_counter() - started) * 1_000.0)

                changed_runtime.single_step(timeout=10)
                started = perf_counter()
                changed = changed_root.capture_update(
                    changed_cursor.sequence,
                    generation=changed_cursor.generation,
                    timeout=10,
                )
                changed_ms.append((perf_counter() - started) * 1_000.0)
                changed_counts.append(changed.changed_record_count)
                changed_cursor = changed.envelope

                started = perf_counter()
                warm = changed_root.capture_update(
                    changed_cursor.sequence,
                    generation=changed_cursor.generation,
                    timeout=10,
                )
                warm_ms.append((perf_counter() - started) * 1_000.0)
                assert warm.kind == "unchanged" and warm.changed_record_count == 0
        finally:
            full_runtime.close(timeout=10)
            changed_runtime.close(timeout=10)
    full_p50 = median(full_ms)
    changed_p50 = median(changed_ms)
    warm_p50 = median(warm_ms)
    return {
        "resource_count": resource_count,
        "samples": samples,
        "legacy_full_capture_ms": full_ms,
        "native_changed_capture_ms": changed_ms,
        "native_same_tick_warm_ms": warm_ms,
        "native_changed_record_counts": changed_counts,
        "legacy_full_capture_p50_ms": full_p50,
        "native_changed_capture_p50_ms": changed_p50,
        "native_same_tick_warm_p50_ms": warm_p50,
        "native_changed_vs_full_speedup": full_p50 / changed_p50,
        "native_same_tick_vs_full_speedup": full_p50 / warm_p50,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--resources", type=int, default=4_247)
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--output", type=Path)
    arguments = parser.parse_args()
    if arguments.resources <= 0 or arguments.samples <= 0:
        raise SystemExit("resources and samples must be positive")
    result = _measure(arguments.resources, arguments.samples)
    encoded = json.dumps(result, indent=2, sort_keys=True)
    if arguments.output is not None:
        arguments.output.parent.mkdir(parents=True, exist_ok=True)
        arguments.output.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)


if __name__ == "__main__":
    main()
