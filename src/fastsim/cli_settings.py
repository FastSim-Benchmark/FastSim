"""CLI boundary for optional per-user FastSim deployment settings."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from fastsim.config.codecs import load_config_file, write_config_file
from fastsim.config.user_settings import (
    SETTING_DESCRIPTORS,
    UserSettings,
    effective_setting,
    load_user_settings,
    replace_user_settings,
    reset_user_settings,
    set_user_setting,
    unset_user_setting,
    user_settings_path,
)


def add_settings_parser(commands: argparse._SubParsersAction) -> None:
    settings = commands.add_parser("settings", help="Manage optional per-user deployment preferences")
    settings.add_argument(
        "--file",
        type=Path,
        help="Use an explicit settings file (default: platform user configuration path)",
    )
    subcommands = settings.add_subparsers(dest="settings_command", required=True)

    path = subcommands.add_parser("path", help="Print the settings path without creating it")
    _json(path)

    listing = subcommands.add_parser("list", help="List stored or effective settings")
    listing.add_argument("--effective", action="store_true", help="Include environment overrides and unset keys")
    _json(listing)

    get = subcommands.add_parser("get", help="Read one effective setting")
    get.add_argument("key", choices=tuple(SETTING_DESCRIPTORS))
    get.add_argument("--stored", action="store_true", help="Ignore environment overrides")
    _json(get)

    describe = subcommands.add_parser("describe", help="Describe available settings without changing them")
    describe.add_argument("key", nargs="?", choices=tuple(SETTING_DESCRIPTORS))
    _json(describe)

    set_command = subcommands.add_parser("set", help="Persist one validated setting")
    set_command.add_argument("key", choices=tuple(SETTING_DESCRIPTORS))
    set_command.add_argument("value", nargs="+")
    _json(set_command)

    unset = subcommands.add_parser("unset", help="Remove one persisted setting")
    unset.add_argument("key", choices=tuple(SETTING_DESCRIPTORS))
    _json(unset)

    validate = subcommands.add_parser("validate", help="Validate the settings file without changing it")
    _json(validate)

    export = subcommands.add_parser("export", help="Export portable settings as YAML, JSON, or TOML")
    export.add_argument("--output", type=Path)
    export.add_argument("--to", choices=("yaml", "json", "toml"), default="toml")
    _json(export)

    import_command = subcommands.add_parser("import", help="Import portable settings from YAML, JSON, or TOML")
    import_command.add_argument("input", type=Path)
    import_command.add_argument("--replace", action="store_true", help="Replace rather than merge stored values")
    _json(import_command)

    reset = subcommands.add_parser("reset", help="Remove the optional user settings file")
    reset.add_argument("--yes", action="store_true", help="Confirm removal of the exact settings file")
    _json(reset)


def run_settings(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    selected = (
        user_settings_path() if args.file is None else Path(os.path.abspath(os.path.expanduser(os.fspath(args.file))))
    )
    command = args.settings_command
    if command == "path":
        return {"exists": os.path.lexists(selected), "ok": True, "path": str(selected)}, 0
    if command == "describe":
        keys = (args.key,) if args.key else tuple(SETTING_DESCRIPTORS)
        return {
            "ok": True,
            "settings": [_descriptor_payload(key) for key in keys],
        }, 0
    if command == "set":
        settings = set_user_setting(args.key, tuple(args.value), path=selected)
        return _setting_payload(settings, args.key, effective=False) | {"ok": True, "updated": True}, 0
    if command == "unset":
        settings, removed = unset_user_setting(args.key, path=selected)
        return {
            "key": args.key,
            "ok": True,
            "path": str(settings.path),
            "removed": removed,
        }, 0
    if command == "reset":
        if not args.yes:
            raise ValueError("settings reset requires --yes because it removes the exact user settings file")
        removed = reset_user_settings(path=selected)
        return {"ok": True, "path": str(selected), "removed": removed}, 0
    if command == "import":
        parsed = load_config_file(args.input)
        current = load_user_settings(selected)
        incoming = parsed.data
        if not args.replace:
            merged = current.to_nested_dict()
            for section, value in incoming.items():
                if section == "schema_version":
                    merged[section] = value
                elif isinstance(value, dict) and isinstance(current_section := merged.get(section), dict):
                    merged[section] = {**current_section, **value}
                else:
                    merged[section] = value
            incoming = merged
        settings = replace_user_settings(incoming, path=selected)
        return {
            "imported": str(args.input.resolve(strict=False)),
            "keys": sorted(settings.values),
            "ok": True,
            "path": str(settings.path),
        }, 0

    settings = load_user_settings(selected)
    if command == "validate":
        return {
            "exists": settings.exists,
            "keys": sorted(settings.values),
            "ok": True,
            "path": str(settings.path),
        }, 0
    if command == "get":
        return _setting_payload(settings, args.key, effective=not args.stored) | {"ok": True}, 0
    if command == "list":
        keys = tuple(SETTING_DESCRIPTORS) if args.effective else tuple(sorted(settings.values))
        entries = [_setting_payload(settings, key, effective=args.effective) for key in keys]
        return {
            "exists": settings.exists,
            "ok": True,
            "path": str(settings.path),
            "settings": entries,
        }, 0
    if command == "export":
        document = settings.to_nested_dict()
        if args.output is not None:
            written = write_config_file(args.output, document, config_format=args.to)
            return {"format": args.to, "ok": True, "output": str(written)}, 0
        return document, 0
    raise AssertionError(command)


def _setting_payload(settings: UserSettings, key: str, *, effective: bool) -> dict[str, Any]:
    if effective:
        resolved = effective_setting(settings, key)
        value = resolved.value
        source = resolved.source
    else:
        value = settings.values.get(key)
        source = "user_config" if key in settings.values else "unset"
    return {
        "configured": key in settings.values,
        "key": key,
        "source": source,
        "value": _portable(value),
    }


def _descriptor_payload(key: str) -> dict[str, object]:
    descriptor = SETTING_DESCRIPTORS[key]
    return {
        "description": descriptor.description,
        "environment": descriptor.environment,
        "key": descriptor.key,
        "value_kind": descriptor.value_kind,
    }


def _portable(value: object) -> object:
    return list(value) if isinstance(value, tuple) else value


def _json(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit stable JSON")


__all__ = ("add_settings_parser", "run_settings")
