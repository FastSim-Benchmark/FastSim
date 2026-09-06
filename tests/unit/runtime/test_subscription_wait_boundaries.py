from __future__ import annotations

import threading

import pytest

from fastsim.runtime import RuntimeEventSubscription, SubscriptionOverflowPolicy
from fastsim.runtime.fluid_recording import FluidAuditSubscription
from fastsim.runtime.media import MediaSubscription
from fastsim.runtime.render_state import RenderStateSubscription


def subscription_for(kind: str):
    if kind == "media":
        return MediaSubscription(1, SubscriptionOverflowPolicy.DROP_OLDEST)
    if kind == "fluid":
        return FluidAuditSubscription(1, lambda subscription: None)
    if kind == "render":
        return RenderStateSubscription(1, 30.0, lambda subscription: None)
    return RuntimeEventSubscription(1)


@pytest.mark.parametrize("kind", ["media", "fluid", "render", "event"])
@pytest.mark.parametrize(
    "timeout",
    [float("nan"), float("inf"), threading.TIMEOUT_MAX * 2, 10**1000],
    ids=["nan", "inf", "platform-overflow", "huge-int"],
)
def test_subscription_rejects_unrepresentable_waits_without_blocking(kind: str, timeout: float) -> None:
    subscription = subscription_for(kind)
    outcomes: list[BaseException] = []

    def get() -> None:
        try:
            subscription.get(timeout)
        except BaseException as error:
            outcomes.append(error)

    reader = threading.Thread(target=get, name=f"invalid-timeout-{kind}")
    try:
        reader.start()
        reader.join(0.2)
        completed = not reader.is_alive()
    finally:
        subscription.close()
        reader.join(1)
    assert not reader.is_alive()
    assert completed, "invalid timeout entered a nonterminating subscription wait"
    assert len(outcomes) == 1 and isinstance(outcomes[0], ValueError), outcomes


@pytest.mark.parametrize("kind", ["media", "fluid", "render", "event"])
def test_subscription_zero_timeout_polls_and_close_wakes_indefinite_wait(kind: str) -> None:
    subscription = subscription_for(kind)
    with pytest.raises(TimeoutError):
        subscription.get(0)
    outcomes: list[BaseException] = []

    def get() -> None:
        try:
            subscription.get(None)
        except BaseException as error:
            outcomes.append(error)

    reader = threading.Thread(target=get, name=f"close-wakes-{kind}")
    reader.start()
    subscription.close()
    reader.join(1)
    assert not reader.is_alive()
    assert len(outcomes) == 1 and isinstance(outcomes[0], RuntimeError)
