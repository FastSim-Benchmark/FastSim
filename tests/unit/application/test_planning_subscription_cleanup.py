from __future__ import annotations

import asyncio
import threading
from contextlib import asynccontextmanager

import pytest
from tests.unit.application.test_application_planning_provider_live import (
    _LiveRawRoot,
    _multi_entity_publication,
    _planning_plan,
)
from tests.unit.application.test_service_broker import _roots

from fastsim.api.frames import FrameQueryError
from fastsim.api.geometry import SceneGeometryError
from fastsim.api.scene import SceneQueryError
from fastsim.application._planning_provider import create_planning_read_provider
from fastsim.application.services import ServiceBroker
from fastsim.plugins import PluginBinding

_SERVICES = ("scene.query", "frame.query", "scene.geometry")
_PUBLIC_ERRORS = (SceneQueryError, FrameQueryError, SceneGeometryError)


@asynccontextmanager
async def _granted_provider(service_name, transform=None):
    plan = _planning_plan()
    raw = _LiveRawRoot(_multi_entity_publication(plan_digest=plan.digest))
    provider = create_planning_read_provider(plan, raw)

    class ProviderProxy:
        def __getattr__(self, name):
            method = getattr(provider, name)
            if name in {"subscribe_scene", "subscribe_frames", "subscribe_geometry"} and transform is not None:
                return lambda *args, **kwargs: transform(method, args, kwargs)
            return method

    _kernel, runtime, control, _executor = _roots(plan)
    runtime.prepare(timeout=1.0)
    broker = ServiceBroker(plan, runtime, control, planning_reads=ProviderProxy())
    try:
        services = broker.grant(PluginBinding.from_plan(plan, "reader"))
        yield services.require(service_name), broker, provider, raw, plan
    finally:
        try:
            await broker.close("planning subscription cleanup test")
        finally:
            provider.close()
            runtime.close(timeout=1.0)
            control.close(timeout=1.0)


@pytest.mark.parametrize("service_name", _SERVICES)
def test_explicit_subscription_close_releases_grant_ownership(service_name: str) -> None:
    async def scenario() -> None:
        async with _granted_provider(service_name) as (service, _broker, provider, _raw, _plan):
            for _ in range(128):
                subscription = service.subscribe(capacity=1)
                subscription.close()
                assert subscription.closed
            assert not provider._subscriptions
            # Ownership accounting is inspected after exclusively public
            # subscribe/close calls through an actual granted service.
            assert len(service._subscriptions) == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("service_name", _SERVICES)
@pytest.mark.parametrize("stage", ["before_create", "after_create"])
def test_revoke_closes_subscription_created_by_already_entered_call(service_name: str, stage: str) -> None:
    entered = threading.Event()
    release = threading.Event()
    created = []

    def transform(method, args, kwargs):
        def gate():
            entered.set()
            assert release.wait(3.0)

        if stage == "before_create":
            gate()
        subscription = method(*args, **kwargs)
        created.append(subscription)
        if stage == "after_create":
            gate()
        return subscription

    async def scenario() -> None:
        async with _granted_provider(service_name, transform) as (service, broker, provider, _raw, _plan):
            pending = asyncio.create_task(asyncio.to_thread(service.subscribe, capacity=1))
            try:
                assert await asyncio.to_thread(entered.wait, 1.0)
                await broker.revoke("reader")
                assert not pending.done()
            finally:
                release.set()
            with pytest.raises(_PUBLIC_ERRORS) as failure:
                await pending
            assert failure.value.code == "SERVICE_REVOKED"
            assert len(created) == 1 and created[0].closed
            assert not provider._subscriptions
            assert not service._subscriptions

    asyncio.run(scenario())


@pytest.mark.parametrize("service_name", _SERVICES)
def test_failed_explicit_close_retains_ownership_until_success(service_name: str) -> None:
    calls = []

    class RetryClose:
        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def close(self):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("provider close failed before releasing subscription")
            self.inner.close()

    async def scenario() -> None:
        def transform(method, args, kwargs):
            return RetryClose(method(*args, **kwargs))

        async with _granted_provider(service_name, transform) as (service, _broker, provider, _raw, _plan):
            subscription = service.subscribe(capacity=1)
            with pytest.raises(OSError, match="provider close failed"):
                subscription.close()
            assert not subscription.closed
            assert len(service._subscriptions) == len(provider._subscriptions) == 1
            subscription.close()
            assert subscription.closed
            assert not service._subscriptions
            assert not provider._subscriptions
            with pytest.raises(_PUBLIC_ERRORS) as failure:
                await subscription.get_async(1.0)
            assert failure.value.code == "SERVICE_REVOKED"

    asyncio.run(scenario())


@pytest.mark.parametrize("service_name", _SERVICES)
def test_automatic_overflow_preserves_terminal_marker_until_explicit_close(service_name: str) -> None:
    async def scenario() -> None:
        async with _granted_provider(service_name) as (service, _broker, _provider, raw, plan):
            subscription = service.subscribe(capacity=1)
            # Wait for each real mapper publication so the second item, not a
            # collapsed raw snapshot, causes bounded public-stream overflow.
            for sequence in (2, 3):
                raw.publish(
                    _multi_entity_publication(
                        plan_digest=plan.digest,
                        sequence=sequence,
                        moving_x=sequence * 0.1,
                    )
                )
                for _ in range(200):
                    if _provider.scene_state().sequence == sequence:
                        break
                    await asyncio.sleep(0.005)
                else:
                    pytest.fail("mapper publication did not arrive")
            for _ in range(200):
                if subscription.closed:
                    break
                await asyncio.sleep(0.005)
            assert subscription.closed
            assert subscription.dropped == 2
            # Automatic termination keeps its readable final marker and the
            # prior ownership semantics; this fix targets explicit close only.
            assert len(service._subscriptions) == 1
            marker = await subscription.get_async(1.0)
            assert marker.resync_required
            subscription.close()
            assert not service._subscriptions

    asyncio.run(scenario())


@pytest.mark.parametrize("service_name", _SERVICES)
def test_explicit_close_can_overlap_public_revoke(service_name: str) -> None:
    entered = threading.Event()
    release = threading.Event()
    calls_lock = threading.Lock()
    calls = []

    class GatedClose:
        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def close(self):
            with calls_lock:
                calls.append(1)
                first = len(calls) == 1
            if first:
                entered.set()
                assert release.wait(3.0)
            self.inner.close()

    def transform(method, args, kwargs):
        return GatedClose(method(*args, **kwargs))

    async def scenario() -> None:
        async with _granted_provider(service_name, transform) as (service, broker, provider, _raw, _plan):
            subscription = service.subscribe(capacity=1)
            closing = asyncio.create_task(asyncio.to_thread(subscription.close))
            try:
                assert await asyncio.to_thread(entered.wait, 1.0)
                await broker.revoke("reader")
                assert subscription.closed
            finally:
                release.set()
            await closing
            assert len(calls) == 2
            assert not service._subscriptions
            assert not provider._subscriptions

    asyncio.run(scenario())
