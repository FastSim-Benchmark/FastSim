"""Subprocess signal tests: a failed assertion must not hang the pytest runner."""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[4] / "src"


def child(script, *args, timeout=5):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SOURCE) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script), *map(str, args)],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_old_event_signal_lock_deadlock_is_deterministic():
    with pytest.raises(subprocess.TimeoutExpired):
        child(
            """
            import os, signal, threading
            wake = threading.Event()
            signal.signal(signal.SIGUSR1, lambda *_: wake.set())
            with wake._cond:
                os.kill(os.getpid(), signal.SIGUSR1)
            raise AssertionError('Event handler unexpectedly returned')
        """,
            timeout=0.4,
        )


def test_signal_during_wait_sleep_and_repeated_signal_never_takes_thread_lock():
    result = child("""
        import os, signal, threading, time
        from fastsim.integrations.data_service import outputs
        wake = outputs._SignalWakeup()
        signal.signal(signal.SIGUSR1, lambda *_: wake.set())
        lock = threading.Lock()
        original_sleep = time.sleep
        calls = []
        def interrupted_sleep(seconds):
            calls.append(seconds)
            with lock:
                for _ in range(100):
                    os.kill(os.getpid(), signal.SIGUSR1)
            original_sleep(seconds)
        outputs.time.sleep = interrupted_sleep
        started = time.monotonic()
        wake.wait(60)
        assert wake.pending and calls and max(calls) <= 0.05
        assert time.monotonic() - started < 0.5
        wake.clear()
        assert not wake.pending
    """)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("fail_first", [False, True])
def test_repeated_finish_during_worker_wait_publishes_complete(tmp_path, fail_first):
    result = child(
        """
        import json, os, signal, sys, threading
        from pathlib import Path
        from types import SimpleNamespace
        from fastsim.integrations.data_service import outputs
        directory = Path(sys.argv[1]); directory.mkdir(exist_ok=True)
        root = directory / 'out'; root.mkdir()
        artifact = root / 'record.fsr'; artifact.write_bytes(b'FSR fixture')
        outputs.atomic_json(directory / 'session.json', {
            'service_url': 'https://unused.test', 'library_id': 'results',
            'output_root': str(root), 'run_id': 'owned-job', 'owner_pid': os.getpid()})
        class Client:
            def __init__(self, *args, **kwargs): pass
            def close(self): pass
        outputs.AssetsClient = Client
        calls = []
        def upload(client, directory, session, paths):
            calls.append(len(paths))
            if sys.argv[2] == 'True' and len(calls) == 1:
                raise outputs.AssetsError('retryable metadata commit failure')
            return [{'path': p.relative_to(root).as_posix(), 'size': p.stat().st_size,
                     'mtime_ns': p.stat().st_mtime_ns, 'state': 'committed', 'sha256': 'a'*64}
                    for p in paths]
        outputs.upload_batch = upload
        session = outputs.ResultUploadSession.__new__(outputs.ResultUploadSession)
        session.directory = directory; session.run_id = 'owned-job'
        session.process = SimpleNamespace(pid=os.getpid())
        original_wait = outputs._SignalWakeup.wait
        observed = []
        def finish_during_wait(self, timeout):
            observed.append(json.loads((directory / 'status.json').read_text())['state'])
            # Deterministic signal delivery while ordinary thread synchronization
            # is active; finish follows the Server's actual duplicate-close path.
            with threading.Lock():
                session.finish()
                session.finish()
            original_wait(self, timeout)
        outputs._SignalWakeup.wait = finish_during_wait
        outputs.work(directory)
        status = session.status()
        assert observed == (['retrying'] if sys.argv[2] == 'True' else ['watching']), observed
        assert status['state'] == 'complete' and status['errors'] == []
        assert len(status['files']) == 1 and status['files'][0]['state'] == 'committed'
        assert len(calls) == 2
    """,
        tmp_path,
        fail_first,
    )
    assert result.returncode == 0, result.stderr


def test_worker_parent_death_and_empty_close_semantics(tmp_path):
    result = child(
        """
        import json, os, sys
        from pathlib import Path
        from fastsim.integrations.data_service import outputs
        root = Path(sys.argv[1]); out = root / 'out'; out.mkdir()
        outputs.atomic_json(root / 'session.json', {
            'service_url': 'https://unused.test', 'library_id': 'results',
            'output_root': str(out), 'run_id': 'owned-job', 'owner_pid': 2147483647})
        class Client:
            def __init__(self, *args, **kwargs): pass
            def close(self): pass
        outputs.AssetsClient = Client
        outputs.work(root)
        status = json.loads((root / 'status.json').read_text())
        assert status['state'] == 'no_artifacts' and status['errors'] == []
    """,
        tmp_path,
    )
    assert result.returncode == 0, result.stderr


def test_detached_worker_entrypoint_is_shipped_in_core(tmp_path, monkeypatch):
    import json

    from fastsim.integrations.data_service.outputs import _spawn_worker, atomic_json

    monkeypatch.setenv("PYTHONPATH", str(SOURCE))
    monkeypatch.delenv("FASTSIM_DATA_TOKEN", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    out = tmp_path / "out"
    out.mkdir()
    atomic_json(
        tmp_path / "session.json",
        {
            "service_url": "http://127.0.0.1:1",
            "library_id": "results",
            "output_root": str(out),
            "run_id": "entrypoint-test",
            "owner_pid": os.getpid(),
        },
    )
    (tmp_path / "closed").touch()
    process = _spawn_worker(tmp_path)
    try:
        assert process.wait(timeout=10) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
    assert json.loads((tmp_path / "status.json").read_text())["state"] == "no_artifacts"
