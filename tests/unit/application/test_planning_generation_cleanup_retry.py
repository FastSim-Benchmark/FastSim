from __future__ import annotations

import asyncio
import tempfile
from contextlib import asynccontextmanager

import pytest
from tests.unit.application.test_application_planning_provider_live import (
    _LiveRawRoot,
    _multi_entity_publication,
    _planning_plan,
)
from tests.unit.application.test_service_broker import _roots

from fastsim.application._planning_provider import create_planning_read_provider
from fastsim.application.services import ServiceBroker
from fastsim.plugins import PluginBinding


@asynccontextmanager
async def _owned_geometry(fail_first: bool):
    plan = _planning_plan()
    raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
    provider = create_planning_read_provider(plan, raw)
    handles = []

    class Owned:
        def __init__(self, inner):
            self.inner = inner
            self.index = len(handles)
            self.resource = tempfile.TemporaryFile()  # noqa: SIM115 - owned until handle.close
            self.calls = 0
            handles.append(self)

        @property
        def descriptor(self):
            return self.inner.descriptor

        @property
        def descriptors(self):
            return self.inner.descriptors

        @property
        def dropped(self):
            return self.inner.dropped

        @property
        def closed(self):
            return self.resource.closed

        async def get_async(self, timeout=None):
            return await self.inner.get_async(timeout)

        def read(self, *args, **kwargs):
            return self.inner.read(*args, **kwargs)

        def read_many(self, *args, **kwargs):
            return self.inner.read_many(*args, **kwargs)

        def close(self):
            self.calls += 1
            if fail_first and self.index == 0 and self.calls == 1:
                raise OSError("owned planning handle close failed")
            self.inner.close()
            self.resource.close()

    class Provider:
        def __getattr__(self, name):
            return getattr(provider, name)

        def subscribe_geometry(self, *args, **kwargs):
            return Owned(provider.subscribe_geometry(*args, **kwargs))

        async def resolve_geometry(self, *args, **kwargs):
            return Owned(await provider.resolve_geometry(*args, **kwargs))

        async def resolve_geometry_many(self, *args, **kwargs):
            return Owned(await provider.resolve_geometry_many(*args, **kwargs))

    _kernel, runtime, control, _executor = _roots(plan)
    runtime.prepare(timeout=1.0)
    broker = ServiceBroker(plan, runtime, control, planning_reads=Provider())
    body_failed = True
    try:
        services = broker.grant(PluginBinding.from_plan(plan, "reader"))
        yield services.require("scene.geometry"), broker, raw, plan, handles
        body_failed = False
    finally:
        try:
            try:
                await broker.close("owned geometry cleanup test")
            except ExceptionGroup:
                if not body_failed:
                    raise
        finally:
            for handle in handles:
                if not handle.resource.closed:
                    handle.close()
            provider.close()
            runtime.close(timeout=1.0)
            control.close(timeout=1.0)


async def _acquire(service, kind):
    if kind == "subscription":
        return service.subscribe(capacity=1)
    if kind == "resource":
        resource = await service.resolve("geometry.box.mesh")
        assert len(resource.read(0, 4)) == 4
        return resource
    batch = await service.resolve_many(("geometry.box.mesh",))
    assert len(batch.read("geometry.box.mesh", 0, 4)) == 4
    return batch


@pytest.mark.parametrize("kind", ["subscription", "resource", "batch"])
def test_generation_retry_retains_failed_handle_and_does_not_repeat_successful_peer(kind: str) -> None:
    async def scenario():
        async with _owned_geometry(fail_first=True) as (service, broker, raw, plan, handles):
            await _acquire(service, kind)
            await _acquire(service, kind)
            raw.reset_to(_multi_entity_publication(plan_digest=plan.digest, generation=2, sequence=2))
            with pytest.raises(ExceptionGroup, match="planning generation"):
                broker.synchronize_planning_generation(2, timeout=1.0)
            assert not handles[0].resource.closed
            assert handles[1].resource.closed
            assert [handle.calls for handle in handles] == [1, 1]
            broker.synchronize_planning_generation(2, timeout=1.0)
            assert all(handle.resource.closed for handle in handles)
            assert [handle.calls for handle in handles] == [2, 1]
            broker.synchronize_planning_generation(2, timeout=1.0)
            assert [handle.calls for handle in handles] == [2, 1]

    asyncio.run(scenario())


def test_generation_change_closes_batch_without_waiting_for_broker_shutdown() -> None:
    async def scenario():
        async with _owned_geometry(fail_first=False) as (service, broker, raw, plan, handles):
            await _acquire(service, "batch")
            raw.reset_to(_multi_entity_publication(plan_digest=plan.digest, generation=2, sequence=2))
            broker.synchronize_planning_generation(2, timeout=1.0)
            assert handles[0].resource.closed
            assert handles[0].calls == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["subscription", "resource", "batch"])
def test_failed_revoke_retains_ownership_without_reexecuting_terminal_broker_join(kind: str) -> None:
    async def scenario():
        async with _owned_geometry(fail_first=True) as (service, broker, _raw, _plan, handles):
            handle = await _acquire(service, kind)
            with pytest.raises(ExceptionGroup):
                await broker.revoke("reader")
            retained = {
                "subscription": service._subscriptions,
                "resource": service._resources,
                "batch": service._batches,
            }[kind]
            assert len(retained) == 1
            assert not handles[0].resource.closed
            with pytest.raises(ExceptionGroup):
                await broker.revoke("reader")
            # Broker revoke is an idempotent terminal join, not a public
            # cleanup retry operation. Preserve that existing contract.
            assert handles[0].calls == 1
            handle.close()
            assert handles[0].resource.closed
            with pytest.raises(ExceptionGroup, match="service broker close failed"):
                await broker.close("expected terminal revoke failure")

    asyncio.run(scenario())
