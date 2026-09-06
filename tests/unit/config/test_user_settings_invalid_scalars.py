from __future__ import annotations

import json
from pathlib import Path

import pytest
import tomli_w

from fastsim import cli
from fastsim.config.user_settings import UserSettingsError, load_user_settings, replace_user_settings


@pytest.mark.parametrize("entry", ["replace", "load"])
@pytest.mark.parametrize("key,value,code", [
    ("cli.language", ["en"], "SETTING_LANGUAGE_INVALID"),
    ("cli.language", {}, "SETTING_LANGUAGE_INVALID"),
    ("cli.color", ["auto"], "SETTING_COLOR_INVALID"),
    ("cli.color", {}, "SETTING_COLOR_INVALID"),
    ("cli.output_format", ["json"], "SETTING_OUTPUT_FORMAT_INVALID"),
    ("cli.output_format", {}, "SETTING_OUTPUT_FORMAT_INVALID"),
    ("network.timeout_s", 10 ** 400, "SETTING_NUMBER_INVALID"),
    ("viewer.cache_limit_gb", 10 ** 400, "SETTING_NUMBER_INVALID"),
    ("server.default_url", "http://[invalid", "SETTING_SERVER_URL_INVALID"),
], ids=["language-list", "language-table", "color-list", "color-table", "format-list", "format-table",
        "timeout-overflow", "cache-limit-overflow", "url-syntax"])
def test_invalid_scalar_shapes_have_settings_errors_and_leave_accepted_state_usable(
    tmp_path: Path, entry: str, key: str, value: object, code: str
) -> None:
    selected = tmp_path / "accepted.toml"
    previous = replace_user_settings({"schema_version": 1, "cli": {"language": "en"}}, path=selected)
    before = selected.read_bytes()
    section, name = key.split(".")
    invalid = {"schema_version": 1, section: {name: value}}
    incoming = tmp_path / "incoming.toml"
    if entry == "load":
        incoming.write_text(tomli_w.dumps(invalid), encoding="utf-8")

    with pytest.raises(UserSettingsError) as caught:
        if entry == "replace":
            replace_user_settings(invalid, path=selected)
        else:
            load_user_settings(incoming)

    assert caught.value.code == code
    assert caught.value.path == key
    assert selected.read_bytes() == before
    assert load_user_settings(selected).values == previous.values
    repaired = replace_user_settings({"schema_version": 1, "cli": {"language": "zh-CN"}}, path=selected)
    assert repaired.get("cli.language") == "zh-CN"


def test_invalid_settings_cli_keeps_structured_error_type(tmp_path: Path, monkeypatch, capsys) -> None:
    incoming = tmp_path / "incoming.toml"
    incoming.write_text('schema_version = 1\n[cli]\nlanguage = ["en"]\n', encoding="utf-8")
    monkeypatch.setenv("FASTSIM_SETTINGS_FILE", str(incoming))
    assert cli.main(["settings", "validate", "--json"]) == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["error_type"] == "UserSettingsError"
    assert "SETTING_LANGUAGE_INVALID [cli.language]" in payload["message"]
