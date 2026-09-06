from __future__ import annotations

import tempfile
from contextlib import suppress
from typing import BinaryIO

import pytest

from fastsim.runtime import ObservationError, RuntimeCommandError, RuntimeKernelError, RuntimeState

from .test_observation_hub import descriptor
from .test_runtime_ordering_and_cancellation import Backend, runtime_for


@pytest.mark.parametrize("error_type", [ValueError, KeyboardInterrupt])
@pytest.mark.parametrize("acquire_before_failure", [False, True])
@pytest.mark.parametrize("close_fails", [False, True])
def test_failed_provider_prepare_releases_partial_resources_in_reverse_order(
    error_type: type[BaseException],
    acquire_before_failure: bool,
    close_fails: bool,
) -> None:
    trace: list[str] = []
    resources: list[BinaryIO] = []

    class Provider:
        def __init__(self, name: str, fail: bool = False) -> None:
            self.name = name
            self.fail = fail
            self.descriptor = descriptor(name, dtype="float64")
            self.resource = None

        def prepare(self, context) -> None:
            trace.append(f"{self.name}.prepare")
            if self.fail and not acquire_before_failure:
                raise error_type("injected failure before acquisition")
            self.resource = tempfile.TemporaryFile()  # noqa: SIM115 - owned by provider.close.
            resources.append(self.resource)
            if self.fail:
                raise error_type("injected failure after acquiring a file")

        def sample(self, context) -> float:
            return 0.0

        def close(self) -> None:
            trace.append(f"{self.name}.close")
            if self.resource is not None:
                self.resource.close()
            if self.fail and close_fails:
                raise ValueError("secondary cleanup failure")

    runtime = runtime_for(Backend())
    for provider in (Provider("first"), Provider("failed", fail=True), Provider("untouched")):
        runtime.observations.register(provider)
    try:
        with pytest.raises(ObservationError if error_type is ValueError else RuntimeCommandError):
            runtime.prepare(1)
        assert runtime.wait_until_terminated(1).state is RuntimeState.FAILED
        assert runtime.failure_operation == "prepare"
        assert "injected failure" in str(runtime.failure)
        assert "secondary cleanup" not in str(runtime.failure)
        assert all(resource.closed for resource in resources), "provider prepare leaked an acquired file"
        assert trace == ["first.prepare", "failed.prepare", "failed.close", "first.close"]
        if close_fails:
            with pytest.raises(RuntimeKernelError):
                runtime.close(1)
        else:
            runtime.close(1)
        assert trace == ["first.prepare", "failed.prepare", "failed.close", "first.close"]
    finally:
        with suppress(RuntimeKernelError):
            runtime.close(1)
        for resource in resources:
            resource.close()


@pytest.mark.parametrize("error_type", [ValueError, KeyboardInterrupt])
def test_provider_close_failure_still_releases_earlier_owned_resources(error_type: type[BaseException]) -> None:
    trace: list[str] = []
    resources: list[BinaryIO] = []

    class Provider:
        def __init__(self, name: str, fail_close: bool = False) -> None:
            self.name = name
            self.fail_close = fail_close
            self.descriptor = descriptor(name, dtype="float64")
            self.resource = None

        def prepare(self, context) -> None:
            self.resource = tempfile.TemporaryFile()  # noqa: SIM115 - owned by provider.close.
            resources.append(self.resource)

        def sample(self, context) -> float:
            return 0.0

        def close(self) -> None:
            trace.append(f"{self.name}.close")
            self.resource.close()
            if self.fail_close:
                raise error_type("injected closer interruption")

    runtime = runtime_for(Backend())
    runtime.observations.register(Provider("first"))
    runtime.observations.register(Provider("failed", fail_close=True))
    try:
        runtime.prepare(1)
        with pytest.raises(RuntimeCommandError):
            runtime.close(1)
        assert runtime.wait_until_terminated(1).state is RuntimeState.FAILED
        assert all(resource.closed for resource in resources), "closer interruption skipped an earlier owned resource"
        assert trace == ["failed.close", "first.close"]
    finally:
        with suppress(RuntimeKernelError):
            runtime.close(1)
        for resource in resources:
            resource.close()
