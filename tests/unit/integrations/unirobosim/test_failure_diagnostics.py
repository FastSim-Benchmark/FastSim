from __future__ import annotations

import gc
import weakref

import pytest

from fastsim.integrations.unirobosim._failure_diagnostics import render_failure_detail


class ProviderError(Exception):
    pass


def test_native_remote_traceback_survives_custom_cause_and_python_chain():
    native = RuntimeError(
        'ValueError during apply_render_state: bad particle buffer\n'
        'Traceback (most recent call last):\n  File "native.py", line 42\n'
        'ValueError: buffer shape mismatch'
    )
    outer = ProviderError('Isaac Lab native operation failed')
    outer.cause = native
    outer.__cause__ = native
    detail = render_failure_detail(outer)
    assert 'Isaac Lab native operation failed' in detail
    assert 'ValueError: buffer shape mismatch' in detail
    assert detail.count('RuntimeError:') == 1
    assert type(detail) is str


@pytest.mark.parametrize('message', [
    'native worker disconnected during apply_render_state; exitcode=-9',
    'timed out after 120s during apply_render_state',
])
def test_transport_failures_remain_distinguishable(message):
    outer = ProviderError('Isaac Lab native operation failed')
    outer.__cause__ = RuntimeError(message)
    assert message in render_failure_detail(outer)


def test_context_and_cycles_are_bounded():
    a, b = ProviderError('first'), ProviderError('second')
    a.__context__, b.__context__ = b, a
    detail = render_failure_detail(a)
    assert detail.count('ProviderError: first') == 1
    assert detail.count('ProviderError: second') == 1
    current = a
    for _ in range(30):
        child = ProviderError('long' * 1500)
        current.__cause__ = child
        current = child
    assert len(render_failure_detail(a)) <= 4096


def test_long_native_message_keeps_final_exception():
    error = RuntimeError('remote operation\n' + 'x' * 8000 + '\nRuntimeError: native root cause')
    detail = render_failure_detail(error)
    assert 'remote operation' in detail
    assert 'RuntimeError: native root cause' in detail
    assert len(detail) <= 4096


def test_hostile_exception_formatting_and_cause_property_do_not_replace_failure():
    class Hostile(Exception):
        def __str__(self):
            raise RuntimeError('bad str')

        @property
        def cause(self):
            raise RuntimeError('bad cause')

    assert '<unprintable exception>' in render_failure_detail(Hostile())


def test_diagnostic_does_not_retain_exception_objects():
    outer = ProviderError('outer')
    inner = ProviderError('inner')
    ref = weakref.ref(inner)
    outer.cause = inner
    detail = render_failure_detail(outer)
    del outer, inner
    gc.collect()
    assert ref() is None
    assert 'inner' in detail


def test_credentials_are_redacted_from_remote_worker_message():
    detail = render_failure_detail(RuntimeError(
        'Authorization: Bearer credential123 token=secret456 '
        '"password": "pw789" https://user:pass@example.org/native.py'
    ))
    for secret in ('credential123', 'secret456', 'pw789', 'user:pass'):
        assert secret not in detail
    assert 'example.org/native.py' in detail


@pytest.mark.parametrize('padding', ['', 'remote traceback line\n' * 400])
def test_render_apply_failure_propagates_native_detail_without_retry_or_tick(padding):
    from tests.unit.integrations.unirobosim.test_mounted_camera_extrinsics import probe
    from fastsim.runtime import (
        ArticulationRenderState, RecordedRenderStateEnvelope,
        RuntimeInvariantError, RuntimeSnapshot, RuntimeState,
    )

    adapter, _ = probe()
    calls = []
    error = ProviderError('Isaac Lab native operation failed')
    native = RuntimeError(padding + 'ValueError: original Native particle buffer failure')
    error.__cause__ = native
    error.cause = native

    def fail(frame):
        calls.append(frame)
        raise error

    adapter._world.apply_render_state = fail
    context = RuntimeSnapshot('target', RuntimeState.READY, 0, 0.0, 0.0, 1)
    articulation = ArticulationRenderState(
        'robots.robot', ('joint',), (0.0,), (0.0,), ('rad',), ('rad/s',),
    )
    frame = RecordedRenderStateEnvelope(1, None, 'source', 1, 1, 1.0, (articulation,), (), (), 100)
    before = adapter._world.tick
    with pytest.raises(RuntimeInvariantError, match='original Native particle buffer failure') as caught:
        adapter._apply_recorded_render_state(frame, context, 1)
    assert len(calls) == 1
    assert adapter._world.tick == before
    assert adapter._render_state_revision == 0
    assert error.__cause__ is None
    assert error.__traceback__ is None
    assert caught.value.__suppress_context__ is True
    assert len(str(caught.value)) <= 4096
