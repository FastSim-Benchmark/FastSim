from __future__ import annotations

import pytest

from fastsim.runtime import (
    EncodedMediaDescriptor,
    EncodedMediaPayload,
    MediaHub,
    SubscriptionOverflowPolicy,
)


def _descriptor(alias: str = "front") -> EncodedMediaDescriptor:
    return EncodedMediaDescriptor(
        alias=alias,
        source_channel=f"cameras.{alias}.rgb",
        entity_id=f"sensors.{alias}",
        width_px=1280,
        height_px=720,
        media_type="image/jpeg",
        encoding="jpeg",
        quality=92,
        color_space="srgb",
        chroma_subsampling="4:4:4",
        calibration_digest="a" * 64,
        required=True,
        attributes={"projection_model": "pinhole"},
    )


def _payload(descriptor: EncodedMediaDescriptor, suffix: bytes = b"frame") -> EncodedMediaPayload:
    return EncodedMediaPayload(descriptor, b"\xff\xd8\xff" + suffix)


def test_media_hub_preserves_locked_descriptor_and_ordered_history() -> None:
    descriptor = _descriptor()
    sequence = iter(range(101, 200))
    hub = MediaHub(
        "run-1",
        (descriptor,),
        history_capacity=4,
        record_sequence_allocator=lambda: next(sequence),
    )
    hub.begin_generation(1)
    first = hub.publish(
        generation=1,
        sim_tick=0,
        sim_time_s=0.0,
        payloads=(_payload(descriptor, b"0"),),
        captured_monotonic_ns=1,
    )[0]
    second = hub.publish(
        generation=1,
        sim_tick=2,
        sim_time_s=2 / 60,
        payloads=(_payload(descriptor, b"2"),),
        captured_monotonic_ns=2,
    )[0]

    assert (first.media_sequence, first.record_sequence) == (1, 101)
    assert (second.media_sequence, second.record_sequence) == (2, 102)
    replay = hub.subscribe(capacity=4, replay_history=True, from_record_sequence=101)
    assert replay.get(0).payload.endswith(b"0")
    assert replay.get(0).payload.endswith(b"2")


def test_media_subscription_overflow_is_bounded() -> None:
    descriptor = _descriptor()
    hub = MediaHub("run-1", (descriptor,))
    hub.begin_generation(1)
    subscription = hub.subscribe(capacity=1, overflow=SubscriptionOverflowPolicy.DROP_OLDEST)

    hub.publish(generation=1, sim_tick=0, sim_time_s=0.0, payloads=(_payload(descriptor, b"0"),))
    hub.publish(generation=1, sim_tick=1, sim_time_s=1 / 60, payloads=(_payload(descriptor, b"1"),))

    assert subscription.dropped == 1
    assert subscription.get(0).payload.endswith(b"1")


def test_media_publication_rejects_unlocked_or_wrong_generation_payloads() -> None:
    descriptor = _descriptor()
    hub = MediaHub("run-1", (descriptor,))
    hub.begin_generation(1)

    with pytest.raises(ValueError, match="active generation"):
        hub.publish(generation=2, sim_tick=0, sim_time_s=0.0, payloads=(_payload(descriptor),))
    with pytest.raises(ValueError, match="locked demand"):
        hub.publish(generation=1, sim_tick=0, sim_time_s=0.0, payloads=(_payload(_descriptor("rear")),))
