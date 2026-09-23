"""Deployment-time model bindings, independent of model and simulator packages."""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_ENV = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _name(value: object) -> str:
    if not isinstance(value, str) or (value != "*" and (len(value) > 128 or not _NAME.fullmatch(value))):
        raise ValueError("model service binding name must be a plugin instance name or '*' for a single model")
    return value


def _endpoint(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise ValueError("model service endpoint must be a non-empty address of at most 4096 characters")
    if (any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
            or any(char in value for char in "\\?#")):
        raise ValueError("model service endpoint contains invalid characters")
    candidate = value if "://" in value else "http://" + value
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
        valid = (parsed.scheme in {"http", "https", "ws", "wss"} and parsed.hostname
                 and parsed.username is None and parsed.password is None
                 and not parsed.query and not parsed.fragment and (port is None or port > 0)
                 and not parsed.netloc.endswith(":")
                 and not any(char in parsed.hostname for char in "=%@"))
    except (ValueError, UnicodeError):
        valid = False
    if not valid:
        raise ValueError(
            "model service endpoint requires HTTP(S) or WS(S), a valid host/port, "
            "and no credentials, query or fragment"
        )
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def normalize_model_services(value: Mapping[str, str | Mapping[str, str]] | None) -> dict[str, dict[str, str]]:
    """Validate and copy named bindings. Errors never echo potentially secret URLs."""
    if value is None:
        return {}
    if not isinstance(value, Mapping) or len(value) > 64:
        raise ValueError("model services must be a mapping containing at most 64 bindings")
    result: dict[str, dict[str, str]] = {}
    for key, entry in value.items():
        name = _name(key)
        if isinstance(entry, str):
            entry = {"endpoint": entry}
        if not isinstance(entry, Mapping) or set(entry) - {"endpoint", "token_env"}:
            raise ValueError("model service binding accepts only endpoint and optional token_env")
        item = {"endpoint": _endpoint(entry.get("endpoint"))}
        if "token_env" in entry:
            token_env = entry["token_env"]
            if not isinstance(token_env, str) or len(token_env) > 256 or not _ENV.fullmatch(token_env):
                raise ValueError("model service token_env must name an environment variable, not contain a token")
            item["token_env"] = token_env
        result[name] = item
    if "*" in result and len(result) != 1:
        raise ValueError("a bare model service binding cannot be combined with named bindings")
    return result


def _arguments(values: Sequence[str] | None, *, description: str) -> dict[str, str]:
    if values is None:
        return {}
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence) or len(values) > 64:
        raise ValueError(f"{description} must contain at most 64 arguments")
    result: dict[str, str] = {}
    for value in values:
        if not isinstance(value, str):
            raise ValueError(f"{description} arguments must be text")
        # '=' inside an address path is legal; only NAME=... identifies a named argument.
        prefix, separator, suffix = value.partition("=")
        if separator and (_NAME.fullmatch(prefix) or prefix == "*"):
            name, content = _name(prefix), suffix
        else:
            name, content = "*", value
        if name in result:
            raise ValueError(f"{description} contains a duplicate binding")
        result[name] = content
    return result


def parse_model_service_arguments(
    values: Sequence[str] | None, token_env_values: Sequence[str] | None = None,
) -> dict[str, dict[str, str]]:
    endpoints = _arguments(values, description="model service")
    tokens = _arguments(token_env_values, description="model token environment")
    if set(tokens) - set(endpoints):
        raise ValueError("every model token environment argument requires a matching model service binding")
    return normalize_model_services({
        name: {"endpoint": endpoint, **({"token_env": tokens[name]} if name in tokens else {})}
        for name, endpoint in endpoints.items()
    })
