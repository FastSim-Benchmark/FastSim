from __future__ import annotations

import asyncio
import threading

import pytest
from test_service_broker import _broker, _plan, _plugin

from fastsim.application.recording_services import ScopedPluginEventSubscription, ScopedRunLifecycleSubscription
from fastsim.application.services import _RevocationToken
from fastsim.plugins import PluginBinding, PluginServiceRevokedError
from fastsim.runtime import RuntimeEventKind


def _stream(kind: str):
    plan = _plan(
        {
            "publisher": _plugin("plugin://example/publisher", services=["event.publish"]),
            "reader": _plugin(
                "plugin://example/reader",
                role="interface" if kind == "run.lifecycle" else "data_consumer",
                services=[kind],
            ),
        }
    )
    broker, kernel, _ = _broker(plan, event_history_capacity=1)
    reader = broker.grant(PluginBinding.from_plan(plan, "reader")).require(kind)
    publisher = broker.grant(PluginBinding.from_plan(plan, "publisher")).require("event.publish")
    return broker, kernel, reader, publisher


@pytest.mark.parametrize("kind", ["run.lifecycle", "event.subscribe"])
def test_closed_scoped_streams_do_not_accumulate_on_a_live_grant(kind: str) -> None:
    broker, kernel, grant, publisher = _stream(kind)
    try:
        for index in range(128):
            subscription = grant.subscribe(capacity=1)
            payload = {"value": f"{index}:" + "x" * 4096}
            if kind == "run.lifecycle":
                kernel.publish_application_event(RuntimeEventKind.FINALIZER_RESULT, payload)
            else:
                publisher.publish("ready", payload)
            subscription.close()
            subscription.close()
            assert subscription.closed
        retained_items = sum(len(item._subscription._items) for item in grant._subscriptions)
        assert len(grant._subscriptions) == 0, {
            "closed_handles_retained": len(grant._subscriptions),
            "queued_payloads_retained": retained_items,
            "payload_bytes_at_least": retained_items * 4096,
        }
        # Explicit close must not change the existing drain-after-close rule
        # for a caller that deliberately retains its own handle.
        subscription.get(0)
        with pytest.raises(RuntimeError, match="closed"):
            subscription.get(0)
    finally:
        asyncio.run(broker.close())
        kernel.close()


@pytest.mark.parametrize("kind", ["run.lifecycle", "event.subscribe"])
def test_scoped_stream_churn_then_revoke_releases_every_live_waiter(kind: str) -> None:
    broker, kernel, grant, _ = _stream(kind)
    live = grant.subscribe(capacity=1)
    outcomes: list[BaseException] = []

    def wait() -> None:
        try:
            live.get(None)
        except BaseException as error:
            outcomes.append(error)

    reader = threading.Thread(target=wait, name=f"scoped-waiter-{kind}")
    reader.start()
    try:
        for _ in range(200):
            grant.subscribe(capacity=1).close()
        assert len(grant._subscriptions) == 1
        asyncio.run(broker.revoke("reader"))
        reader.join(1)
        assert not reader.is_alive()
        assert live.closed and not grant._subscriptions
        assert len(outcomes) == 1 and isinstance(outcomes[0], RuntimeError)
        with pytest.raises(PluginServiceRevokedError):
            grant.subscribe()
    finally:
        live.close()
        reader.join(1)
        asyncio.run(broker.close())
        kernel.close()


@pytest.mark.parametrize("kind", ["run.lifecycle", "event.subscribe"])
def test_scoped_subscription_admission_and_close_racing_revocation_are_tracked(kind: str, monkeypatch) -> None:
    broker, kernel, grant, _ = _stream(kind)
    earlier = grant.subscribe(capacity=1)
    subscription_type = ScopedRunLifecycleSubscription if kind == "run.lifecycle" else ScopedPluginEventSubscription
    original_init = subscription_type.__init__
    original_begin = _RevocationToken.begin
    entered = threading.Event()
    release = threading.Event()
    revoking = threading.Event()
    revoked = threading.Event()
    admitted: list[object] = []
    errors: list[BaseException] = []

    def gated_init(self, *args, **kwargs) -> None:
        original_init(self, *args, **kwargs)
        entered.set()
        assert release.wait(2)

    def begin(self, reason: str) -> bool:
        result = original_begin(self, reason)
        revoking.set()
        return result

    monkeypatch.setattr(subscription_type, "__init__", gated_init)
    monkeypatch.setattr(_RevocationToken, "begin", begin)

    def subscribe() -> None:
        try:
            admitted.append(grant.subscribe(capacity=1))
        except BaseException as error:
            errors.append(error)

    def revoke() -> None:
        try:
            asyncio.run(broker.revoke("reader"))
        except BaseException as error:
            errors.append(error)
        finally:
            revoked.set()

    producer = threading.Thread(target=subscribe, name=f"late-scoped-subscribe-{kind}")
    revoker = threading.Thread(target=revoke, name=f"scoped-revoke-{kind}")
    closer = threading.Thread(target=earlier.close, name=f"scoped-close-{kind}")
    try:
        producer.start()
        assert entered.wait(1)
        revoker.start()
        assert revoking.wait(1)
        closer.start()
        revoked.wait(0.1)
    finally:
        release.set()
        for thread in (producer, revoker, closer):
            if thread.ident is not None:
                thread.join(2)
    try:
        assert all(not thread.is_alive() for thread in (producer, revoker, closer))
        assert not errors
        assert len(admitted) == 1 and admitted[0].closed
        assert earlier.closed and not grant._subscriptions
        with pytest.raises(PluginServiceRevokedError):
            grant.subscribe()
    finally:
        earlier.close()
        for subscription in admitted:
            subscription.close()
        asyncio.run(broker.close())
        kernel.close()
