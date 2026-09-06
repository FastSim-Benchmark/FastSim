from __future__ import annotations

import threading

from fastsim.runtime import RuntimeEvent, RuntimeEventKind

from .test_runtime_ordering_and_cancellation import Backend, runtime_for


def test_live_event_stream_preserves_sequence_across_publishers() -> None:
    runtime = runtime_for(Backend())
    runtime.prepare(1)
    subscription = runtime.subscribe_events()
    original_publish = subscription._publish
    first_entered = threading.Event()
    release_first = threading.Event()
    second_finished = threading.Event()
    errors: list[BaseException] = []

    def publish(event: RuntimeEvent) -> None:
        if event.details.get("publisher") == "first":
            first_entered.set()
            assert release_first.wait(2)
        original_publish(event)

    subscription._publish = publish

    def producer(name: str) -> None:
        try:
            runtime.publish_application_event(RuntimeEventKind.FINALIZER_RESULT, {"publisher": name})
        except BaseException as error:
            errors.append(error)
        finally:
            if name == "second":
                second_finished.set()

    first = threading.Thread(target=producer, args=("first",), name="event-first")
    second = threading.Thread(target=producer, args=("second",), name="event-second")
    try:
        first.start()
        assert first_entered.wait(1)
        second.start()
        # The later publisher must wait behind the already allocated event.
        # This wait also forces reversed publication on the unfixed kernel.
        second_finished.wait(0.1)
    finally:
        release_first.set()
        first.join(2)
        second.join(2)
    try:
        assert not first.is_alive() and not second.is_alive()
        assert not errors
        events = [subscription.get(1), subscription.get(1)]
        assert [event.sequence for event in events] == sorted(event.sequence for event in events)
        assert [event.details["publisher"] for event in events] == ["first", "second"]
    finally:
        subscription.close()
        runtime.close(1)


def test_event_publishers_and_subscription_close_do_not_deadlock() -> None:
    runtime = runtime_for(Backend())
    runtime.prepare(1)
    ordered = runtime.subscribe_events(capacity=1200)
    errors: list[BaseException] = []
    start = threading.Barrier(5)

    def producer() -> None:
        try:
            start.wait(2)
            for index in range(250):
                runtime.publish_application_event(RuntimeEventKind.FINALIZER_RESULT, {"index": index})
        except BaseException as error:
            errors.append(error)

    def subscriber() -> None:
        try:
            start.wait(2)
            for _ in range(250):
                subscription = runtime.subscribe_events(capacity=2)
                subscription.close()
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=producer, name=f"publisher-{index}") for index in range(3)]
    threads.append(threading.Thread(target=subscriber, name="subscription-churn"))
    try:
        for thread in threads:
            thread.start()
        start.wait(2)
        for thread in threads:
            thread.join(3)
        assert all(not thread.is_alive() for thread in threads)
        assert not errors
        sequences = [ordered.get(1).sequence for _ in range(750)]
        assert sequences == sorted(set(sequences))
        assert ordered.dropped == 0
    finally:
        ordered.close()
        runtime.close(1)
