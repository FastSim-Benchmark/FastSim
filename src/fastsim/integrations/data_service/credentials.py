"""Private per-service operator credentials, never part of Run metadata."""

import hashlib
import json
import os
import stat
from pathlib import Path

from .client import AssetsError, atomic_json, normalize_service_url


def credential_path(service_url: str) -> Path:
    root = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "fastsim-assets" / "credentials"
    key = hashlib.sha256(normalize_service_url(service_url).encode()).hexdigest()
    return root / (key + ".json")


def _valid_token(token):
    if not isinstance(token, str) or not token or any(ord(c) <= 32 or ord(c) == 127 for c in token):
        raise AssetsError("A nonempty single-line access token is required")
    return token


def save_token(service_url: str, token: str) -> None:
    token = _valid_token(token)
    path = credential_path(service_url)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise AssetsError("Credential directory must be privately owned")
    path.parent.chmod(0o700)
    atomic_json(path, {"token": token})


def resolve_token(service_url: str, token: str | None = None) -> str:
    if token is not None:
        return _valid_token(token)
    if os.environ.get("FASTSIM_DATA_TOKEN"):
        return _valid_token(os.environ["FASTSIM_DATA_TOKEN"])
    path = credential_path(service_url)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return ""
    except OSError:
        raise AssetsError("Saved service credential is unavailable") from None
    try:
        with os.fdopen(descriptor) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise AssetsError("Saved service credential permissions must be private")
            return _valid_token(json.load(stream)["token"])
    except (OSError, ValueError, KeyError, TypeError):
        raise AssetsError("Saved service credential is invalid") from None
