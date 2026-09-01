from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from fastsim.config.user_settings import (
    SETTING_DESCRIPTORS,
    UserSettingsError,
    effective_setting,
    load_user_settings,
    replace_user_settings,
    reset_user_settings,
    set_user_setting,
    unset_user_setting,
    user_settings_path,
)


def test_absent_settings_are_canonical_and_read_only(tmp_path: Path, monkeypatch) -> None:
    selected = tmp_path / "missing" / "config.toml"
    monkeypatch.setenv("FASTSIM_SETTINGS_FILE", str(selected))

    assert user_settings_path() == selected.resolve(strict=False)
    settings = load_user_settings()
    assert settings.exists is False
    assert dict(settings.values) == {}
    assert effective_setting(settings, "outputs.root").value is None
    assert effective_setting(settings, "outputs.root").source == "default"
    assert not selected.exists()
    assert not selected.parent.exists()


def test_every_supported_setting_round_trips_and_file_is_private(tmp_path: Path) -> None:
    selected = tmp_path / "private" / "config.toml"
    values = {
        "outputs.root": (str(tmp_path / "outputs"),),
        "paths.cache_root": (str(tmp_path / "cache"),),
        "paths.temp_root": (str(tmp_path / "temporary"),),
        "registries.sources": (str(tmp_path / "registry.yaml"),),
        "network.offline": ("true",),
        "network.timeout_s": ("12.5",),
        "cli.language": ("zh-CN",),
        "cli.color": ("never",),
        "cli.output_format": ("json",),
        "cli.log_level": ("warning",),
        "compute.gpu_ids": ("0", "2"),
        "compute.max_workers": ("6",),
        "server.default_url": ("http://127.0.0.1:8010",),
        "viewer.cache_root": (str(tmp_path / "viewer"),),
        "viewer.cache_limit_gb": ("8",),
        "credentials.registry_token_env": ("FASTSIM_PRIVATE_REGISTRY_TOKEN",),
    }
    assert set(values) == set(SETTING_DESCRIPTORS)
    for key, raw in values.items():
        set_user_setting(key, raw, path=selected)

    settings = load_user_settings(selected)
    assert settings.exists
    assert set(settings.values) == set(SETTING_DESCRIPTORS)
    assert settings.values["compute.gpu_ids"] == (0, 2)
    assert settings.values["network.offline"] is True
    assert settings.values["network.timeout_s"] == 12.5
    assert stat_mode(selected) == 0o600
    assert stat_mode(selected.parent) == 0o700

    settings, removed = unset_user_setting("cli.language", path=selected)
    assert removed and "cli.language" not in settings.values
    assert reset_user_settings(path=selected)
    assert not selected.exists()
    assert not reset_user_settings(path=selected)


def test_environment_override_wins_without_mutating_file(tmp_path: Path) -> None:
    selected = tmp_path / "config.toml"
    stored = set_user_setting("network.offline", ("false",), path=selected)
    before = selected.read_bytes()

    resolved = effective_setting(stored, "network.offline", environ={"FASTSIM_OFFLINE": "true"})

    assert resolved.value is True
    assert resolved.source == "environment:FASTSIM_OFFLINE"
    assert selected.read_bytes() == before


def test_settings_reject_unknown_fields_malformed_documents_and_symlinks(tmp_path: Path) -> None:
    malformed = tmp_path / "malformed.toml"
    malformed.write_text("schema_version = 1\n[unknown]\nvalue = 1\n", encoding="utf-8")
    with pytest.raises(UserSettingsError, match="SETTINGS_SECTION_UNKNOWN"):
        load_user_settings(malformed)

    invalid = tmp_path / "invalid.toml"
    invalid.write_text("schema_version = 2\n", encoding="utf-8")
    with pytest.raises(UserSettingsError, match="SETTINGS_SCHEMA_UNSUPPORTED"):
        load_user_settings(invalid)

    symlink = tmp_path / "symlink.toml"
    symlink.symlink_to(invalid)
    with pytest.raises(UserSettingsError, match="SETTINGS_FILE_UNSAFE"):
        load_user_settings(symlink)


def test_remote_registry_requires_pinned_digest_and_never_stores_token(tmp_path: Path) -> None:
    selected = tmp_path / "config.toml"
    with pytest.raises(UserSettingsError, match="REGISTRY_DIGEST_REQUIRED"):
        set_user_setting("registries.sources", ("https://registry.example/index.yaml",), path=selected)

    digest = "a" * 64
    settings = set_user_setting(
        "registries.sources",
        (f"https://registry.example/index.yaml#sha256={digest}",),
        path=selected,
    )
    set_user_setting("credentials.registry_token_env", ("REGISTRY_TOKEN",), path=selected)
    assert settings.values["registries.sources"] == (f"https://registry.example/index.yaml#sha256={digest}",)
    assert b"REGISTRY_TOKEN" in selected.read_bytes()
    assert b"secret-value" not in selected.read_bytes()

    remote = effective_setting(
        settings,
        "registries.sources",
        environ={"FASTSIM_REGISTRIES": f"https://registry.example/index.yaml#sha256={digest}"},
    )
    assert remote.value == (f"https://registry.example/index.yaml#sha256={digest}",)

    multiple = effective_setting(
        settings,
        "registries.sources",
        environ={"FASTSIM_REGISTRIES": json.dumps([str(tmp_path / "one.yaml"), str(tmp_path / "two.yaml")])},
    )
    assert multiple.value == (str(tmp_path / "one.yaml"), str(tmp_path / "two.yaml"))


def test_replace_accepts_portable_nested_document(tmp_path: Path) -> None:
    selected = tmp_path / "config.toml"
    settings = replace_user_settings(
        {"schema_version": 1, "outputs": {"root": "relative-output"}, "compute": {"max_workers": 3}},
        path=selected,
    )
    assert settings.values["outputs.root"] == str((tmp_path / "relative-output").resolve())
    assert settings.values["compute.max_workers"] == 3


def stat_mode(path: Path) -> int:
    return os.stat(path, follow_symlinks=False).st_mode & 0o777
