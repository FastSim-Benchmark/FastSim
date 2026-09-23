"""CLI keeps deployment model bindings out of authored Run files."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from fastsim import cli
from fastsim.diagnostics import ConfigCompileError


def test_repeatable_model_flags_forward_normalized_bindings(monkeypatch):
    args = cli._parser().parse_args([
        'run', 'run.yaml', '--model-service', 'navigation=10.1.2.3:9000',
        '--model-service', 'grasp=https://model.example',
        '--model-token-env', 'grasp=GRASP_MODEL_TOKEN',
    ])
    seen = {}
    sentinel = object()
    def compile_file(path, **kwargs):
        seen.update(path=path, **kwargs)
        return SimpleNamespace(execution_plan=sentinel)
    monkeypatch.setattr(cli, '_compiler', lambda *a: SimpleNamespace(compile_file=compile_file))
    assert cli._compile_for_command(args) is sentinel
    assert seen['path'] == Path('run.yaml')
    assert seen['model_services'] == {
        'navigation': {'endpoint': 'http://10.1.2.3:9000'},
        'grasp': {'endpoint': 'https://model.example', 'token_env': 'GRASP_MODEL_TOKEN'},
    }


def test_legacy_cli_does_not_pass_new_keyword(monkeypatch):
    args = cli._parser().parse_args(['run', 'run.yaml'])
    seen = {}
    def compile_file(path, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(execution_plan='legacy')
    monkeypatch.setattr(cli, '_compiler', lambda *a: SimpleNamespace(compile_file=compile_file))
    assert cli._compile_for_command(args) == 'legacy'
    assert 'model_services' not in seen


def test_binding_uses_prepared_asset_source_path(monkeypatch):
    args = cli._parser().parse_args(['run', 'asset://run_configs/task.yaml', '--model-service', '127.0.0.1:9010'])
    # Asset preparation changes only the source path; launch flags must survive.
    args.run = Path('/tmp/prepared-assets/task.yaml')
    seen = {}
    def compile_file(path, **kwargs):
        seen.update(path=path, **kwargs)
        return SimpleNamespace(execution_plan='prepared')
    monkeypatch.setattr(cli, '_compiler', lambda *a: SimpleNamespace(compile_file=compile_file))
    assert cli._compile_for_command(args) == 'prepared'
    assert seen['path'] == args.run
    assert seen['model_services'] == {'*': {'endpoint': 'http://127.0.0.1:9010'}}


@pytest.mark.parametrize('flags', [
    ['--model-service', 'grasp=127.0.0.1:9010'],
    ['--model-token-env', 'grasp=GRASP_TOKEN'],
])
def test_locked_run_rejects_bindings_before_loading_config(monkeypatch, flags):
    args = cli._parser().parse_args(['run', 'run.yaml', '--lock', 'run.lock.yaml', *flags])
    monkeypatch.setattr(cli, '_compiler', lambda *a: pytest.fail('must not compile mutated lock'))
    with pytest.raises(ConfigCompileError) as exc:
        cli._compile_for_command(args)
    assert 'LOCK_MODEL_SERVICE_OVERRIDE_FORBIDDEN' in str(exc.value)


@pytest.mark.parametrize('flags', [
    ['--model-service', 'grasp=http://user:SECRET@model.example'],
    ['--model-service', 'grasp=http://model.example?token=SECRET'],
    ['--model-service', 'grasp=http://a', '--model-service', 'grasp=http://b'],
    ['--model-token-env', 'grasp=TOKEN'],
])
def test_invalid_binding_reports_config_error_without_secret(monkeypatch, flags):
    args = cli._parser().parse_args(['run', 'run.yaml', *flags])
    monkeypatch.setattr(cli, '_compiler', lambda *a: pytest.fail('invalid binding must fail before compile'))
    with pytest.raises(ConfigCompileError) as exc:
        cli._compile_for_command(args)
    assert 'MODEL_SERVICE_BINDING_INVALID' in str(exc.value)
    assert 'SECRET' not in str(exc.value)
