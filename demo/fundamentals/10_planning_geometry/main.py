"""Resolve one resource-backed collision mesh through FastSim's public geometry API."""

import asyncio
import hashlib
import math
from pathlib import Path

import fastsim

RUN_FILE = Path(__file__).with_name("run.yaml")
VISIBLE_HOLD_SECONDS = 3.0


async def main() -> None:
    async with fastsim.app(RUN_FILE, planning_reads=True) as simulation:
        await simulation.start()
        await simulation.pause()

        capabilities = await simulation.geometry.capabilities()
        catalog = await simulation.geometry.catalog()
        transforms = await simulation.geometry.transforms()
        matches = [
            entry
            for entry in catalog.entries
            if entry.entity_id == "objects.wedge" and entry.resource_id is not None
        ]
        if len(matches) != 1:
            raise RuntimeError(f"expected one resource-backed wedge geometry, found {len(matches)}")
        mesh = matches[0]
        if mesh.representation.value != "triangle_mesh":
            raise RuntimeError(f"expected triangle_mesh, got {mesh.representation.value}")
        if "triangle_mesh" not in {item.value for item in capabilities.representations}:
            raise RuntimeError("provider did not advertise triangle_mesh planning geometry")

        resource = await simulation.geometry.resolve(mesh.geometry_id, mesh.representation)
        async with resource:
            descriptor = await resource.descriptor()
            if descriptor.byte_size <= 0:
                raise RuntimeError("resolved planning geometry is empty")
            payload = await resource.read(0, descriptor.byte_size)

        if len(payload) != descriptor.byte_size:
            raise RuntimeError(f"expected {descriptor.byte_size} resource bytes, read {len(payload)}")
        if hashlib.sha256(payload).hexdigest() != descriptor.sha256:
            raise RuntimeError("resolved geometry bytes do not match the catalog digest")

        transform = next(item for item in transforms.transforms if item.geometry_id == mesh.geometry_id)
        if not all(math.isfinite(value) for value in transform.world_pose.xyz_m):
            raise RuntimeError("planning geometry transform contains a non-finite position")
        print(f"Geometry entries: {len(catalog.entries)}")
        print(f"Representations: {[item.value for item in capabilities.representations]}")
        print(f"Resolved: {mesh.geometry_id} ({mesh.representation.value})")
        print(f"Resource bytes: {len(payload)}, sha256={descriptor.sha256}")
        print(f"World position (m): {transform.world_pose.xyz_m}")

        await asyncio.sleep(VISIBLE_HOLD_SECONDS)


if __name__ == "__main__":
    asyncio.run(main())
