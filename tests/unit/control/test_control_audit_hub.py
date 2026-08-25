from __future__ import annotations

import pytest

import fastsim.control.audit as audit_module
from fastsim.control.audit import (
    ControlAuditEnvelope,
    ControlAuditGap,
    ControlAuditHub,
    ControlAuditOverloadPolicy,
)
from fastsim.control.contracts import ControlEvent, ControlEventKind
from fastsim.control.errors import ControlAuditOverflowError, ControlAuditSubscriptionClosedError


def _event(sequence: int) -> ControlEvent:
    return ControlEvent(
        sequence=sequence,
        kind=ControlEventKind.SESSION_HEARTBEAT,
        generation=1,
        sim_tick=sequence,
        sim_time_s=sequence / 60,
        received_monotonic_ns=1_000 + sequence,
        session_id="session-audit",
    )


def test_zero_subscribers_has_no_sequence_allocation_or_retention(monkeypatch: pytest.MonkeyPatch) -> None:
    allocations = 0

    def allocate() -> int:
        nonlocal allocations
        allocations += 1
        return allocations

    hub = ControlAuditHub(record_sequence_allocator=allocate)
    monkeypatch.setattr(
        audit_module,
        "_estimate_portable_bytes",
        lambda *_: pytest.fail("disabled audit path must not estimate or encode payloads"),
    )
    assert hub.publish_event(_event(1)) is None
    assert hub.subscriber_count == 0
    assert hub.published_count == 0
    assert allocations == 0


@pytest.mark.parametrize(
    "policy",
    [ControlAuditOverloadPolicy.DROP_OLDEST, ControlAuditOverloadPolicy.DROP_NEWEST],
)
def test_drop_policies_deliver_gap_before_later_survivor(policy: ControlAuditOverloadPolicy) -> None:
    next_record = 100

    def allocate() -> int:
        nonlocal next_record
        next_record += 1
        return next_record

    hub = ControlAuditHub(record_sequence_allocator=allocate)
    subscription = hub.subscribe(2, 4096, policy)
    hub.publish_event(_event(1))
    hub.publish_event(_event(2))
    hub.publish_event(_event(3))

    values = [subscription.get(0), subscription.get(0), subscription.get(0)]
    source_sequences = [
        value.first_source_sequence if isinstance(value, ControlAuditGap) else value.sequence for value in values
    ]
    assert source_sequences == [1, 2, 3]
    gap = next(value for value in values if isinstance(value, ControlAuditGap))
    assert gap.item_count == 1
    assert gap.first_record_sequence == gap.last_record_sequence
    assert subscription.dropped_items == 1
    assert subscription.dropped_bytes > 0
    assert subscription.queued_bytes == 0


def test_drop_newest_coalesces_only_adjacent_loss_ranges() -> None:
    hub = ControlAuditHub(record_sequence_allocator=iter(range(1, 20)).__next__)
    subscription = hub.subscribe(1, 4096, ControlAuditOverloadPolicy.DROP_NEWEST)
    hub.publish_event(_event(1))
    hub.publish_event(_event(2))
    hub.publish_event(_event(3))

    first = subscription.get(0)
    gap = subscription.get(0)
    assert isinstance(first, ControlAuditEnvelope)
    assert isinstance(gap, ControlAuditGap)
    assert (gap.first_source_sequence, gap.last_source_sequence, gap.item_count) == (2, 3, 2)
    assert (gap.first_record_sequence, gap.last_record_sequence) == (2, 3)


def test_fail_run_overflow_detaches_and_preserves_failure_after_queued_item() -> None:
    failures: list[ControlAuditOverflowError] = []
    hub = ControlAuditHub(failure_sink=failures.append)
    subscription = hub.subscribe(1, 4096, ControlAuditOverloadPolicy.FAIL_RUN)
    hub.publish_event(_event(1))
    hub.publish_event(_event(2))

    assert hub.subscriber_count == 0
    assert hub.fatal_error is not None
    assert len(failures) == 1
    assert subscription.failed
    assert isinstance(subscription.get(0), ControlAuditEnvelope)
    with pytest.raises(ControlAuditOverflowError, match="queue_full"):
        subscription.get(0)


def test_item_bound_is_enforced_without_serialization() -> None:
    hub = ControlAuditHub()
    subscription = hub.subscribe(1, 1, ControlAuditOverloadPolicy.DROP_NEWEST)
    hub.publish_event(_event(1))
    gap = subscription.get(0)
    assert isinstance(gap, ControlAuditGap)
    assert gap.reason == "audit.item_too_large.drop_newest"
    assert gap.byte_count > subscription.max_item_bytes


def test_subscription_close_revokes_fanout_and_hub_close_wakes_reader() -> None:
    hub = ControlAuditHub()
    first = hub.subscribe(2, 4096)
    first.close()
    assert hub.subscriber_count == 0
    before = hub.published_count
    assert hub.publish_event(_event(1)) is None
    assert hub.published_count == before
    with pytest.raises(ControlAuditSubscriptionClosedError):
        first.get(0)

    second = hub.subscribe(2, 4096)
    hub.publish_event(_event(2))
    hub.close()
    assert isinstance(second.get(0), ControlAuditEnvelope)
    with pytest.raises(ControlAuditSubscriptionClosedError):
        second.get(0)
    with pytest.raises(ControlAuditSubscriptionClosedError):
        hub.subscribe(1, 1024)
