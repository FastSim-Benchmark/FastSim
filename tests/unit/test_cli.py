from __future__ import annotations

import json

from fastsim.cli import main


def test_doctor_json_identifies_clean_repository(capsys) -> None:
    assert main(["doctor", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["product"] == "FastSim"
    assert payload["repository_generation"] == "clean"
    assert payload["legacy_compatibility"] is False
    assert payload["backend_integration"] == "unverified"


def test_default_cli_returns_help(capsys) -> None:
    assert main([]) == 0
    assert "usage: fastsim" in capsys.readouterr().out
