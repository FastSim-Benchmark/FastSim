from __future__ import annotations

import asyncio
import threading
from dataclasses import replace

import pytest
from tests.unit.application.test_application_planning_provider_live import (
    _MESH_BYTES,
    _box_removed,
    _LiveRawRoot,
    _multi_entity_publication,
    _planning_plan,
    _with_second_mesh_resource,
)

import fastsim.application._planning_provider as implementation
from fastsim.api.geometry import GeometryQuery, GeometryResourceReadRequest, SceneGeometryError, SceneGeometryErrorCode
from fastsim.integrations.unirobosim._planning_raw import _RawPlanningResourceError

BOX = "geometry.box.mesh"
ARM = "geometry.arm.hand"


class ValidatingRaw(_LiveRawRoot):
    def validate_resources(self, resources, *, generation):
        current = self.snapshot(generation=generation)
        if self.closed or any(
            self.opened.get(resource.token) is not resource
            or resource.catalog_revision != current.catalog_revision
            or resource.catalog_content_sha256 != current.catalog_content_sha256
            or resource.geometry_revision != current.geometry_revision
            for resource in resources
        ):
            raise _RawPlanningResourceError("lookup", "resource revoked")


def setup_provider(*, validating=False):
    plan = _planning_plan()
    initial = _with_second_mesh_resource(_multi_entity_publication(plan_digest=plan.digest, attached=False))
    raw = (ValidatingRaw if validating else _LiveRawRoot)(initial)
    return implementation.create_planning_read_provider(plan, raw), raw, initial


def test_equivalent_reads_share_payloads_but_keep_validation_and_order():
    async def scenario():
        provider, raw, _ = setup_provider()
        try:
            batch = await provider.resolve_geometry_many((BOX, ARM))
            requests = (GeometryResourceReadRequest(BOX, 0, 4), GeometryResourceReadRequest(ARM, 4, 8))
            first = batch.read_many(requests)
            equivalent = tuple(replace(request) for request in requests)
            assert equivalent is not requests and equivalent == requests
            assert batch.read_many(equivalent) is first
            assert raw.batch_read_calls == 1
            for budget in (1, 11):
                with pytest.raises(ValueError, match="max_total_bytes"):
                    batch.read_many(equivalent, max_total_bytes=budget)
            for budget in (True, 0, 64 * 1024 * 1024 + 1):
                with pytest.raises((ValueError, TypeError)):
                    batch.read_many(equivalent, max_total_bytes=budget)

            class Impostor:
                def __eq__(self, other):
                    raise AssertionError("invalid request equality must not execute")

            with pytest.raises(TypeError, match="exact request"):
                batch.read_many((Impostor(), equivalent[1]))
            assert raw.batch_read_calls == 1
            for changed in (
                equivalent[::-1],
                (replace(equivalent[0], geometry_id=ARM), equivalent[1]),
                (replace(equivalent[0], offset=1), equivalent[1]),
                (replace(equivalent[0], length=3), equivalent[1]),
                (equivalent[0], equivalent[0]),
            ):
                result = batch.read_many(changed)
                assert tuple(item.request for item in result) == changed
                assert tuple(item.data for item in result) == tuple(
                    _MESH_BYTES[item.offset:item.offset + item.length] for item in changed
                )
            assert raw.batch_read_calls == 6
        finally:
            provider.close()
        assert not raw.opened

    asyncio.run(scenario())


def test_explicit_subset_order_query_scope_and_alias_close():
    async def scenario():
        provider, raw, _ = setup_provider()
        try:
            first = await provider.resolve_geometry_many((BOX, ARM))
            second = await provider.resolve_geometry_many(tuple([BOX, ARM]))
            assert first is not second
            assert first.descriptors is second.descriptors
            reverse = await provider.resolve_geometry_many((ARM, BOX))
            assert tuple(item.geometry_id for item in reverse.descriptors) == (ARM, BOX)
            assert raw.batch_open_calls == 2
            with pytest.raises(SceneGeometryError) as missing:
                await provider.resolve_geometry_many((BOX, ARM), GeometryQuery(entity_ids=("objects.box",)))
            assert missing.value.code == SceneGeometryErrorCode.GEOMETRY_NOT_FOUND.value
            first.close()
            with pytest.raises(SceneGeometryError):
                first.read_many((GeometryResourceReadRequest(BOX),))
            assert second.read(BOX) == _MESH_BYTES
            second.close()
            reverse.close()
            assert raw.batch_close_calls == 0
        finally:
            provider.close()
        assert not raw.opened
        assert second.closed and reverse.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["generation", "catalog", "geometry_revision", "digest", "token", "closed"])
def test_cached_reads_reject_raw_revocation_without_mapper_refresh(change):
    async def scenario():
        provider, raw, initial = setup_provider(validating=True)
        try:
            batch = await provider.resolve_geometry_many((BOX,))
            request = (GeometryResourceReadRequest(BOX),)
            batch.read_many(request)
            if change == "generation":
                raw.reset_to(replace(initial, generation=2))
            elif change == "catalog":
                raw.publish(_box_removed(initial))
            elif change == "geometry_revision":
                raw.publish(replace(initial, geometry_revision=2))
            elif change == "digest":
                raw.publish(replace(initial, catalog_content_sha256="0" * 64))
            elif change == "token":
                raw.opened.clear()
            else:
                raw.closed = True
            with pytest.raises(SceneGeometryError) as revoked:
                batch.read_many(tuple(replace(item) for item in request))
            assert revoked.value.code == SceneGeometryErrorCode.RESOURCE_LEASE_REVOKED.value
            assert batch.closed
            assert raw.batch_read_calls == 1
        finally:
            provider.close()

    asyncio.run(scenario())


def test_revoked_cached_tokens_are_reopened_on_next_resolve():
    async def scenario():
        provider, raw, _ = setup_provider(validating=True)
        try:
            first = await provider.resolve_geometry_many((BOX,))
            raw.opened.clear()
            second = await provider.resolve_geometry_many((BOX,))
            assert first.closed
            assert second.read(BOX) == _MESH_BYTES
            assert raw.batch_open_calls == 2
            assert provider._geometry_batch_cache_handle_count == 1
            assert len(provider._geometry_batch_contents) == 1
        finally:
            provider.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("batched", [False, True])
def test_resource_revoked_while_reading_is_not_returned_or_cached(batched):
    class RevokingRaw(ValidatingRaw):
        def read_resource(self, *args, **kwargs):
            payload = super().read_resource(*args, **kwargs)
            self.opened.clear()
            return payload

    async def scenario():
        plan = _planning_plan()
        raw = RevokingRaw(_multi_entity_publication(plan_digest=plan.digest))
        provider = implementation.create_planning_read_provider(plan, raw)
        try:
            batch = await provider.resolve_geometry_many((BOX,))
            with pytest.raises(SceneGeometryError) as revoked:
                if batched:
                    batch.read_many((GeometryResourceReadRequest(BOX),))
                else:
                    batch.read(BOX)
            assert revoked.value.code == SceneGeometryErrorCode.RESOURCE_LEASE_REVOKED.value
            assert batch.closed
            assert batch._shared._last_results is None
        finally:
            provider.close()

    asyncio.run(scenario())


def test_pose_update_keeps_static_bytes_and_refreshes_transforms():
    async def scenario():
        plan = _planning_plan()
        initial = _multi_entity_publication(plan_digest=plan.digest, moving_x=0.0)
        raw = _LiveRawRoot(initial)
        provider = implementation.create_planning_read_provider(plan, raw)
        try:
            first = await provider.resolve_geometry_many((BOX,))
            payload = first.read_many((GeometryResourceReadRequest(BOX),))
            raw.publish(_multi_entity_publication(plan_digest=plan.digest, sequence=2, moving_x=0.4))
            transforms = provider.geometry_transforms()
            pose = next(item.world_pose for item in transforms.transforms if item.geometry_id == BOX)
            assert pose.xyz_m == (0.4, 0.0, 0.0)
            second = await provider.resolve_geometry_many((BOX,))
            assert second.descriptors is first.descriptors
            assert second.read_many((GeometryResourceReadRequest(BOX),)) is payload
            assert raw.batch_open_calls == raw.batch_read_calls == 1
        finally:
            provider.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("batched", [False, True])
def test_closing_alias_during_read_rejects_result_without_revoking_other_alias(batched):
    async def scenario():
        provider, raw, _ = setup_provider()
        raw.read_entered = threading.Event()
        raw.read_release = threading.Event()
        task = None
        try:
            first = await provider.resolve_geometry_many((BOX,))
            second = await provider.resolve_geometry_many((BOX,))
            call = (
                (lambda: first.read_many((GeometryResourceReadRequest(BOX),)))
                if batched else lambda: first.read(BOX)
            )
            task = asyncio.create_task(asyncio.to_thread(call))
            assert await asyncio.to_thread(raw.read_entered.wait, 1.0)
            first.close()
            raw.read_release.set()
            with pytest.raises(SceneGeometryError) as revoked:
                await task
            assert revoked.value.code == SceneGeometryErrorCode.RESOURCE_LEASE_REVOKED.value
            assert second.read(BOX) == _MESH_BYTES
            assert not second.closed
        finally:
            raw.read_release.set()
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
            provider.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("limit", ["entries", "handles", "bytes"])
def test_capacity_fallback_keeps_live_aliases_and_releases_uncached_handles(monkeypatch, limit):
    monkeypatch.setattr(implementation, "_GEOMETRY_BATCH_CACHE_CAPACITY", 1 if limit == "entries" else 128)
    monkeypatch.setattr(implementation, "_GEOMETRY_BATCH_CACHE_HANDLE_CAPACITY", 1 if limit == "handles" else 20_000)
    monkeypatch.setattr(
        implementation, "_GEOMETRY_BATCH_CACHE_RESULT_CAPACITY_BYTES",
        1024 * 1024 if limit == "bytes" else 192 * 1024 * 1024,
    )

    async def scenario():
        provider, raw, _ = setup_provider()
        try:
            retained = await provider.resolve_geometry_many((BOX,))
            for _ in range(25):
                for selection in ((ARM,), (ARM, BOX), (BOX, ARM), None):
                    uncached = await provider.resolve_geometry_many(selection)
                    assert uncached.read(ARM) == _MESH_BYTES
                    uncached.close()
                    assert len(provider._geometry_batch_cache) == 1
                    assert provider._geometry_batch_cache_handle_count == 1
                    assert len(provider._geometry_batch_contents) == len(raw.opened) == 1
                    reserved = sum(
                        item._result_cache_limit_bytes for item in provider._geometry_batch_cache.values()
                    )
                    assert reserved <= implementation._GEOMETRY_BATCH_CACHE_RESULT_CAPACITY_BYTES
                    assert retained.read(BOX) == _MESH_BYTES
            alias = await provider.resolve_geometry_many((BOX,))
            assert alias.descriptors is retained.descriptors
        finally:
            provider.close()
        assert not raw.opened

    asyncio.run(scenario())
