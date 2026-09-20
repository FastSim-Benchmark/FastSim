import json
from types import SimpleNamespace

from fastsim import cli
from fastsim.api.snapshots import ApplicationState


def test_progress_is_opt_in():
    assert not cli._parser().parse_args(['run', 'run.yaml']).progress
    assert cli._parser().parse_args(['run', 'run.yaml', '--progress']).progress


def test_progress_keeps_json_stdout_clean_and_reports_waiting(monkeypatch, capsys):
    states = iter([ApplicationState.RUNNING, ApplicationState.RUNNING, ApplicationState.STOPPED])
    def snapshot(state):
        return SimpleNamespace(state=state, runtime=SimpleNamespace(tick=12, sim_time_seconds=0.2),
                               failures=(), plugins=None)
    class Run:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def start(self, timeout=None): return snapshot(ApplicationState.RUNNING)
        def snapshot(self): return snapshot(next(states, ApplicationState.CLOSED))
    monkeypatch.setattr(cli, '_compile_for_command', lambda args: SimpleNamespace(digest='abc', plugins={}))
    monkeypatch.setattr(cli, 'open_plan', lambda *args, **kwargs: Run())
    monkeypatch.setattr(cli.time, 'sleep', lambda seconds: None)
    clock = iter(range(100))
    monkeypatch.setattr(cli.time, 'monotonic', lambda: float(next(clock)))
    assert cli.main(['run', 'run.yaml', '--progress', '--json']) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)['ok']
    assert output.err.count('state=running') >= 2
    assert 'state=stopped' in output.err
    assert 'state=closed' in output.err
    assert 'tick=12' in output.err
    assert 'Preparing assets' in output.err


def test_progress_prints_failure(capsys):
    cli._print_run_progress(SimpleNamespace(state=ApplicationState.FAILED,
        runtime=SimpleNamespace(tick=1, sim_time_seconds=0.1),
        failures=(SimpleNamespace(error_type='ValueError', message='no path'),)))
    assert 'ValueError: no path' in capsys.readouterr().err
