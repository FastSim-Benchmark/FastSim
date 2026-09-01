from __future__ import annotations

import hashlib
from io import BytesIO
from pathlib import Path
from urllib.error import URLError

import pytest

from fastsim.assets import ResourceResolver, sanitize_uri
from fastsim.diagnostics import ConfigCompileError


def _code(error: ConfigCompileError) -> str:
    return error.diagnostics[0].code


class _Response:
    def __init__(self, payload: bytes, *, final_url: str = "https://assets.example/model.bin") -> None:
        self._stream = BytesIO(payload)
        self.headers = {"Content-Length": str(len(payload))}
        self._final_url = final_url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)

    def geturl(self) -> str:
        return self._final_url


def test_local_relative_resource_and_digest(component_world, tmp_path: Path) -> None:
    asset = tmp_path / "assets" / "cube.obj"
    asset.parent.mkdir()
    asset.write_bytes(b"cube")
    expected = hashlib.sha256(b"cube").hexdigest()
    resolved = component_world.resolver.resolve("assets/cube.obj", base_dir=tmp_path, expected_sha256=expected)
    assert resolved.local_path == asset
    assert resolved.sha256 == expected
    assert resolved.requested_uri == asset.resolve().as_uri()


def test_parent_and_symlink_escape_are_rejected(tmp_path: Path) -> None:
    trusted = tmp_path / "trusted"
    outside = tmp_path / "outside"
    trusted.mkdir()
    outside.mkdir()
    (outside / "secret.bin").write_bytes(b"secret")
    (trusted / "link.bin").symlink_to(outside / "secret.bin")
    resolver = ResourceResolver(trusted_roots=[trusted], cache_dir=trusted / "cache")
    for uri in ("../outside/secret.bin", "link.bin", str(outside / "secret.bin")):
        with pytest.raises(ConfigCompileError) as caught:
            resolver.resolve(uri, base_dir=trusted)
        assert _code(caught.value) == "RESOURCE_OUTSIDE_TRUSTED_ROOT"


def test_http_and_unpinned_https_are_rejected(component_world, tmp_path: Path) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.resolver.resolve("http://example.test/a", base_dir=tmp_path)
    assert _code(caught.value) == "INSECURE_RESOURCE_URI"
    with pytest.raises(ConfigCompileError) as caught:
        component_world.resolver.resolve("https://example.test/a", base_dir=tmp_path)
    assert _code(caught.value) == "REMOTE_DIGEST_REQUIRED"


def test_https_download_cache_and_offline(monkeypatch, tmp_path: Path) -> None:
    payload = b"remote model"
    expected = hashlib.sha256(payload).hexdigest()
    calls = 0

    def open_ok(*args, **kwargs):
        nonlocal calls
        calls += 1
        return _Response(payload)

    monkeypatch.setattr("urllib.request.urlopen", open_ok)
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")
    first = resolver.resolve(
        "https://assets.example/model.bin",
        base_dir=tmp_path,
        expected_sha256=expected,
    )
    second = resolver.resolve(
        "https://assets.example/model.bin",
        base_dir=tmp_path,
        expected_sha256=expected,
    )
    assert first.cache_hit is False
    assert second.cache_hit is True
    assert calls == 1
    offline = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)
    assert offline.resolve("https://assets.example/model.bin", base_dir=tmp_path, expected_sha256=expected).cache_hit


def test_https_digest_mismatch_leaves_no_cached_file(monkeypatch, tmp_path: Path) -> None:
    expected = hashlib.sha256(b"expected").hexdigest()
    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: _Response(b"tampered"))
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")
    with pytest.raises(ConfigCompileError) as caught:
        resolver.resolve("https://assets.example/model.bin", base_dir=tmp_path, expected_sha256=expected)
    assert _code(caught.value) == "RESOURCE_DIGEST_MISMATCH"
    assert not (tmp_path / "cache" / "sha256" / expected[:2] / expected).exists()


def test_offline_cache_miss_and_download_failure_are_typed(monkeypatch, tmp_path: Path) -> None:
    expected = "a" * 64
    offline = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)
    with pytest.raises(ConfigCompileError) as caught:
        offline.resolve("https://assets.example/model.bin", base_dir=tmp_path, expected_sha256=expected)
    assert _code(caught.value) == "OFFLINE_RESOURCE_MISS"
    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: (_ for _ in ()).throw(URLError("secret")))
    online = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")
    with pytest.raises(ConfigCompileError) as caught:
        online.resolve(
            "https://assets.example/model.bin",
            base_dir=tmp_path,
            expected_sha256=expected,
        )
    rendered = str(caught.value)
    assert _code(caught.value) == "RESOURCE_DOWNLOAD_FAILED"
    assert "secret" not in rendered


def test_sanitize_uri_removes_credentials_query_and_fragment() -> None:
    assert sanitize_uri("https://user:pass@example.test/a?token=x#fragment") == "https://example.test/a"
    assert sanitize_uri("https://user:pass@[2001:db8::1]:8443/a?token=x#fragment") == "https://[2001:db8::1]:8443/a"
    assert sanitize_uri("urn:fastsim:run?token=x#fragment") == "urn:fastsim:run"


def test_https_bearer_token_is_opt_in_and_scoped_to_exact_origin(monkeypatch, tmp_path: Path) -> None:
    payload = b"private registry"
    expected = hashlib.sha256(payload).hexdigest()
    observed = {}

    class Opener:
        def open(self, request, *, timeout):
            observed["authorization"] = request.get_header("Authorization")
            observed["timeout"] = timeout
            observed["url"] = request.full_url
            return _Response(payload, final_url=request.full_url)

    monkeypatch.setattr("urllib.request.build_opener", lambda handler: Opener())
    resolver = ResourceResolver(
        trusted_roots=[tmp_path],
        cache_dir=tmp_path / "cache",
        timeout_seconds=7.0,
        bearer_tokens_by_origin={"https://assets.example": "secret-token"},
    )
    resolved = resolver.resolve(
        "https://assets.example/private-index.yaml",
        base_dir=tmp_path,
        expected_sha256=expected,
    )
    assert resolved.cache_hit is False
    assert observed == {
        "authorization": "Bearer secret-token",
        "timeout": 7.0,
        "url": "https://assets.example/private-index.yaml",
    }


def test_https_bearer_token_is_not_sent_to_an_unconfigured_origin(monkeypatch, tmp_path: Path) -> None:
    payload = b"public asset"
    expected = hashlib.sha256(payload).hexdigest()
    observed = {}

    def open_ok(request, *, timeout):
        observed["authorization"] = request.get_header("Authorization")
        return _Response(payload, final_url=request.full_url)

    monkeypatch.setattr("urllib.request.urlopen", open_ok)
    resolver = ResourceResolver(
        trusted_roots=[tmp_path],
        cache_dir=tmp_path / "cache",
        bearer_tokens_by_origin={"https://registry.example": "secret-token"},
    )
    resolver.resolve(
        "https://assets.example/model.bin",
        base_dir=tmp_path,
        expected_sha256=expected,
    )
    assert observed["authorization"] is None
