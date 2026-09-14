import sys
from pathlib import Path
from types import ModuleType

import pytest

from fastsim import cli


def test_run_parser_preserves_asset_reference_and_local_paths():
    source = "asset://run_configs/1e.yaml"
    assert cli._parser().parse_args(["run", source, "--data-service", "host:8003"]).run == source
    assert cli._parser().parse_args(["run", "1e.yaml"]).run == Path("1e.yaml")


def test_remote_run_binds_before_compilation(monkeypatch, tmp_path):
    source = "asset://run_configs/1e.yaml"
    bound = tmp_path / "bound.yaml"
    calls = []
    module = ModuleType("fastsim.integrations.data_service.cli")

    def prepare(args):
        calls.append(args.run)
        args.run = bound
        return {"run_source": source}

    module.prepare_cli = prepare
    monkeypatch.setitem(sys.modules, "fastsim.integrations.data_service.cli", module)

    def compile(args):
        assert calls == [source] and args.run == bound
        raise RuntimeError("compile reached without opening simulator")

    monkeypatch.setattr(cli, "_compile_for_command", compile)
    args = cli._parser().parse_args(["run", source, "--data-service", "host:8003"])
    with pytest.raises(RuntimeError, match="compile reached"):
        cli._run_application(args)
