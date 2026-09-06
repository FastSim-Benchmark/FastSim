from __future__ import annotations

import asyncio
import threading

from test_service_broker import _broker, _plan, _plugin

from fastsim.application.recording_services import PluginEventSubscription
from fastsim.plugins import PluginBinding


def _streams():
    plan = _plan(
        {
            "publisher_a": _plugin("plugin://example/publisher-a", services=["event.publish"]),
            "publisher_b": _plugin("plugin://example/publisher-b", services=["event.publish"]),
            "reader": _plugin("plugin://example/reader", role="data_consumer", services=["event.subscribe"]),
        }
    )
    broker, kernel, _ = _broker(plan)
    grants = {
        name: broker.grant(PluginBinding.from_plan(plan, name)).require(service)
        for name, service in (
            ("publisher_a", "event.publish"),
            ("publisher_b", "event.publish"),
            ("reader", "event.subscribe"),
        )
    }
    return broker, kernel, grants


def test_public_plugin_event_stream_preserves_journal_order(monkeypatch) -> None:
    broker, kernel, grants = _streams()
    subscription = grants["reader"].subscribe(capacity=8)
    entered = threading.Event()
    release = threading.Event()
    second_done = threading.Event()
    original = PluginEventSubscription._publish
    errors: list[BaseException] = []

    def gated_publish(self, envelope) -> None:
        if envelope.publisher_instance == "publisher_a":
            entered.set()
            assert release.wait(2)
        original(self, envelope)

    monkeypatch.setattr(PluginEventSubscription, "_publish", gated_publish)

    def publish(name: str) -> None:
        try:
            grants[name].publish("ready", {"publisher": name})
        except BaseException as error:
            errors.append(error)
        finally:
            if name == "publisher_b":
                second_done.set()

    first = threading.Thread(target=publish, args=("publisher_a",), name="plugin-publisher-a")
    second = threading.Thread(target=publish, args=("publisher_b",), name="plugin-publisher-b")
    try:
        first.start()
        assert entered.wait(1)
        second.start()
        second_done.wait(0.1)
    finally:
        release.set()
        first.join(2)
        if second.ident is not None:
            second.join(2)
    try:
        assert not first.is_alive() and not second.is_alive()
        assert not errors
        history = [item.sequence for item in broker.events]
        live = [subscription.get(0).journal_sequence for _ in range(2)]
        assert live == history == [1, 2]
    finally:
        subscription.close()
        asyncio.run(broker.close())
        kernel.close()


def test_public_publishers_and_subscriber_churn_do_not_deadlock() -> None:
    broker, kernel, grants = _streams()
    subscription = grants["reader"].subscribe(capacity=1024)
    errors: list[BaseException] = []

    def publish(name: str) -> None:
        try:
            for index in range(200):
                grants[name].publish("ready", {"index": index})
        except BaseException as error:
            errors.append(error)

    def churn() -> None:
        try:
            for _ in range(200):
                grants["reader"].subscribe(capacity=1).close()
        except BaseException as error:
            errors.append(error)

    threads = [
        threading.Thread(target=publish, args=(name,), name=f"churn-{name}")
        for name in ("publisher_a", "publisher_b")
    ] + [threading.Thread(target=churn, name="event-subscription-churn")]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(3)
        assert all(not thread.is_alive() for thread in threads)
        assert not errors
        assert [subscription.get(0).journal_sequence for _ in range(400)] == list(range(1, 401))
    finally:
        subscription.close()
        asyncio.run(broker.close())
        kernel.close()
