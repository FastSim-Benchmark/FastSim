"""Real loopback HTTP exercises the metadata/direct-byte transport boundary."""

import hashlib
import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest

from fastsim.integrations.data_service.client import AssetsClient, AssetsError, normalize_service_url, secure_url
from fastsim.integrations.data_service.outputs import upload_batch, upload_job


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("192.168.0.36:8443", "http://192.168.0.36:8443"),
        (" 127.0.0.1:8000/ ", "http://127.0.0.1:8000"),
        ("localhost:8000/api-root/", "http://localhost:8000/api-root"),
        ("[::1]:8000", "http://[::1]:8000"),
        ("::1", "http://[::1]"),
        ("https://assets.test:8443/", "https://assets.test:8443"),
    ],
)
def test_service_address_defaults_to_http_only_when_scheme_absent(address, expected):
    assert normalize_service_url(address) == expected


@pytest.mark.parametrize(
    "address",
    [
        "",
        "//host",
        "ftp://host",
        "http:host",
        "user:pass@host",
        "http://host?token=secret",
        "http://host/#fragment",
        "host:bad",
        "host/a\nb",
        "https://host:99999",
    ],
)
def test_invalid_service_addresses_rejected(address):
    with pytest.raises(AssetsError):
        normalize_service_url(address)


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_signed_storage_url_preserved_exactly(scheme):
    url = f"{scheme}://127.0.0.1:9000/a%2Fb?signature=A%2Bb%2fc&part=1&part=2"
    assert secure_url(url) == url


@contextmanager
def server(handler):
    instance = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"127.0.0.1:{instance.server_port}"
    finally:
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=5)


class QuietHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, body, status=200):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_real_http_assets_and_recording_are_direct_and_credentials_stay_at_api(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("FASTSIM_ASSETS_CACHE", str(tmp_path / "cache"))
    asset = b"asset bytes\0" * 1000
    recording = b"final recording\0" * 1000
    received = []
    metadata = []
    signature = "?signature=a%2Bb%2fc&part=1&part=2"

    class Storage(QuietHandler):
        def do_GET(self):
            received.append((self.command, self.path, self.headers.get("Authorization"), b""))
            self.respond(asset)

        def do_PUT(self):
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.command, self.path, self.headers.get("Authorization"), payload))
            self.respond(b"")

    with server(Storage) as storage_address:

        class Metadata(QuietHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                metadata.append((self.path, self.headers.get("Authorization"), body))
                if self.path.endswith("/resolve"):
                    self.respond(
                        {
                            "version": "http-v1",
                            "files": [
                                {
                                    "path": "raw_assets/model.usd",
                                    "size": len(asset),
                                    "sha256": hashlib.sha256(asset).hexdigest(),
                                    "url": "http://" + storage_address + "/asset" + signature,
                                }
                            ],
                        }
                    )
                elif self.path.endswith("/transfers"):
                    self.respond(
                        {
                            "transfer_id": "t1",
                            "files": [
                                {
                                    "path": item["path"],
                                    "url": "http://" + storage_address + "/record" + signature,
                                    "method": "PUT",
                                }
                                for item in body["files"]
                            ],
                        }
                    )
                else:
                    self.respond({"status": "committed"})

        with server(Metadata) as service_address:
            client = AssetsClient(service_address, token="api-only-token")
            try:
                prepared = client.prepare("assets")
                assert (prepared.root / "raw_assets/model.usd").read_bytes() == asset
                assert client.prepare("assets").downloaded_bytes == 0
                output = tmp_path / "outputs"
                output.mkdir()
                path = output / "record.fsr"
                path.write_bytes(recording)
                session = {"output_root": str(output), "library_id": "results", "run_id": "run1"}
                job = upload_job(client, tmp_path / "journal", session, path)
                assert job["state"] == "committed"
                assert job["sha256"] == hashlib.sha256(recording).hexdigest()
                assert upload_batch(client, tmp_path / "batch", session, [path])[0]["state"] == "committed"
            finally:
                client.close()

    assert len(received) == 3  # one cold download and two distinct upload paths
    assert all(authorization is None for _, _, authorization, _ in received)
    assert all(path.endswith(signature) for _, path, _, _ in received)
    assert all(payload == recording for method, _, _, payload in received if method == "PUT")
    assert all(authorization == "Bearer api-only-token" for _, authorization, _ in metadata)
    assert all(recording not in json.dumps(body).encode() for _, _, body in metadata)


def test_explicit_https_redirect_does_not_downgrade_or_forward_credentials():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(307, headers={"Location": "http://127.0.0.1/redirected"})

    client = AssetsClient("https://assets.test", token="api-secret")
    client.http.close()
    client.http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    try:
        with pytest.raises(AssetsError, match="HTTP 307"):
            client.request("GET", "libraries")
        assert calls == ["https://assets.test/api/v1/libraries"]
    finally:
        client.close()


def test_upload_worker_persists_normalized_bare_service_address(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fastsim.integrations.data_service.outputs import ResultUploadSession

    monkeypatch.setenv("FASTSIM_ASSETS_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr("fastsim.integrations.data_service.outputs.recover_uploads", lambda **kwargs: None)
    monkeypatch.setattr(
        "fastsim.integrations.data_service.outputs._spawn_worker", lambda directory: SimpleNamespace(pid=0)
    )
    session = ResultUploadSession("192.168.0.36:8000", "results", tmp_path / "out")
    persisted = json.loads((session.directory / "session.json").read_text())
    assert persisted["service_url"] == "http://192.168.0.36:8000"


@pytest.mark.parametrize("url", ["127.0.0.1:9000/file", "http://user:password@storage/file", "file:///tmp/file"])
def test_batch_upload_validates_storage_url_before_any_transfer(tmp_path, url):
    path = tmp_path / "record.fsr"
    path.write_bytes(b"record")
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "transfer_id": "t1",
                "files": [
                    {
                        "path": "results/run1/record.fsr",
                        "url": url,
                        "method": "PUT",
                    }
                ],
            },
        )

    client = AssetsClient("http://api.test")
    client.http.close()
    client.http = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(AssetsError):
            upload_batch(
                client,
                tmp_path / "journal",
                {"output_root": str(tmp_path), "library_id": "results", "run_id": "run1"},
                [path],
            )
        assert calls == ["http://api.test/api/v1/libraries/results/transfers"]
    finally:
        client.close()


def test_api_and_direct_storage_ignore_ambient_proxy_without_no_proxy(monkeypatch):
    proxy_requests = []
    direct_requests = []

    class Proxy(QuietHandler):
        def do_GET(self):
            proxy_requests.append(self.path)
            self.respond(b"ambient proxy must not receive data traffic", status=502)

    class Direct(QuietHandler):
        def do_GET(self):
            direct_requests.append((self.path, self.headers.get("Authorization")))
            self.respond({"libraries": []} if self.path.startswith("/api/") else b"file-bytes")

    with server(Proxy) as proxy, server(Direct) as endpoint:
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.setenv(name, "http://" + proxy)
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(name, raising=False)
        client = AssetsClient(endpoint, token="scoped-only-at-api")
        try:
            assert client.request("GET", "libraries") == {"libraries": []}
            assert client.http.get("http://" + endpoint + "/native-object").content == b"file-bytes"
        finally:
            client.close()
    assert proxy_requests == []
    assert direct_requests == [("/api/v1/libraries", "Bearer scoped-only-at-api"), ("/native-object", None)]
