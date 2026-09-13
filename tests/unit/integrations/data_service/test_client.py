import hashlib
import json

import httpx
import pytest

from fastsim.integrations.data_service.client import (
    AssetsClient,
    AssetsError,
    resolve_asset_references,
    safe_relative,
    secure_url,
)
from fastsim.integrations.data_service.outputs import upload_job


@pytest.mark.parametrize("path", ["../secret", "/root/a", "a/../b", "a//b", "a\\b", "s3:a", "./a"])
def test_path_escape_rejected(path):
    with pytest.raises(AssetsError):
        safe_relative(path)


@pytest.mark.parametrize(
    "url",
    [
        "host/a",
        "//host/a",
        "file:///a",
        "https://user:password@host/a",
        "https://host/a#secret",
        "https://@host/a",
        "http://host:99999/a",
        "http://host:0/a",
        "http://host\\evil/a",
        "http://host/\na",
    ],
)
def test_insecure_transfer_rejected(url):
    with pytest.raises(AssetsError):
        secure_url(url)


def test_signed_query_is_transport_only():
    assert secure_url("https://storage.test/a?X-Amz-Signature=abcd").endswith("abcd")


def test_explicit_asset_reference_fragment_and_escape(tmp_path):
    (tmp_path / "robot.yaml").write_text("a: 1")
    assert resolve_asset_references("asset://robot.yaml#arm", tmp_path) == str(tmp_path / "robot.yaml") + "#arm"
    assert resolve_asset_references("robot://demo/g2", tmp_path) == "robot://demo/g2"
    with pytest.raises(AssetsError):
        resolve_asset_references("asset://../secret", tmp_path)


def test_snapshot_direct_download_warm_no_reads_and_changed_cache_repair(tmp_path, monkeypatch):
    monkeypatch.setenv("FASTSIM_ASSETS_CACHE", str(tmp_path))
    content = b"verified asset"
    digest = hashlib.sha256(content).hexdigest()
    calls = []

    def handler(request):
        calls.append((request.url.host, request.method))
        if request.url.host == "api.test":
            assert request.headers["Authorization"] == "Bearer api-only"
            return httpx.Response(
                200,
                json={
                    "version": "v1",
                    "files": [
                        {
                            "path": "raw_assets/model.usd",
                            "sha256": digest,
                            "size": len(content),
                            "url": "https://storage.test/model?signature=secret",
                        }
                    ],
                },
            )
        assert "Authorization" not in request.headers
        return httpx.Response(200, content=content)

    client = AssetsClient("https://api.test", token="api-only")
    client.http.close()
    client.http = httpx.Client(transport=httpx.MockTransport(handler))
    cold = client.prepare("demo")
    warm = client.prepare("demo")
    assert cold.downloaded_bytes == len(content)
    assert warm.downloaded_bytes == 0 and warm.cached_files == 1
    assert calls.count(("storage.test", "GET")) == 1
    target = warm.root / "raw_assets/model.usd"
    target.chmod(0o600)
    target.write_bytes(b"corrupt contents")
    client.prepare("demo")
    assert target.read_bytes() == content
    assert calls.count(("storage.test", "GET")) == 2


def test_snapshot_bad_digest_never_publishes(tmp_path, monkeypatch):
    monkeypatch.setenv("FASTSIM_ASSETS_CACHE", str(tmp_path))

    def handler(request):
        if request.url.host == "api.test":
            return httpx.Response(
                200,
                json={
                    "version": "v1",
                    "files": [{"path": "a.usd", "sha256": "0" * 64, "size": 3, "url": "https://storage.test/a"}],
                },
            )
        return httpx.Response(200, content=b"bad")

    client = AssetsClient("https://api.test")
    client.http = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(AssetsError, match="integrity"):
        client.prepare("demo")
    assert not list(tmp_path.rglob("a.usd"))


def test_upload_commit_retry_does_not_reupload(tmp_path):
    root = tmp_path / "outputs"
    root.mkdir()
    artifact = root / "record.fsr"
    artifact.write_bytes(b"FSR test")
    session = {"output_root": str(root), "library_id": "results", "run_id": "run1"}
    directory = tmp_path / "journal"
    calls = []
    failed = False

    def handler(request):
        nonlocal failed
        calls.append((request.url.host, request.method))
        if request.url.host == "storage.test":
            assert request.content == b"FSR test"
            assert "Authorization" not in request.headers
            return httpx.Response(200)
        if request.url.path.endswith("/transfers"):
            return httpx.Response(
                200,
                json={
                    "transfer_id": "transfer1",
                    "files": [{"url": "https://storage.test/out?signature=secret", "method": "PUT"}],
                },
            )
        if not failed:
            failed = True
            return httpx.Response(503)
        return httpx.Response(200, json={"status": "committed"})

    client = AssetsClient("https://api.test", token="api-only")
    client.http = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(AssetsError):
        upload_job(client, directory, session, artifact)
    job = upload_job(client, directory, session, artifact)
    assert job["state"] == "committed"
    assert calls.count(("storage.test", "PUT")) == 1
    upload_job(client, directory, session, artifact)
    assert calls.count(("storage.test", "PUT")) == 1
    assert "signature" not in json.dumps(job)


def test_download_retries_range_from_partial(tmp_path, monkeypatch):
    monkeypatch.setenv("FASTSIM_ASSETS_CACHE", str(tmp_path))
    content = b"a" * (1024 * 1024) + b"b" * 64
    digest = hashlib.sha256(content).hexdigest()
    downloads = 0

    class BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            yield content[: 1024 * 1024]
            raise httpx.ReadError("interrupted")

    def handler(request):
        nonlocal downloads
        if request.url.host == "api.test":
            return httpx.Response(
                200,
                json={
                    "version": "v1",
                    "files": [
                        {"path": "a.usd", "sha256": digest, "size": len(content), "url": "https://storage.test/a"}
                    ],
                },
            )
        downloads += 1
        if downloads == 1:
            return httpx.Response(200, stream=BrokenStream())
        assert request.headers["range"] == "bytes=1048576-"
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes 1048576-{len(content) - 1}/{len(content)}"},
            content=content[1024 * 1024 :],
        )

    client = AssetsClient("https://api.test")
    client.http = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(AssetsError, match="storage unavailable"):
        client.prepare("demo")
    prepared = client.prepare("demo")
    assert (prepared.root / "a.usd").read_bytes() == content


def test_multipart_upload_resume_retains_completed_parts(tmp_path):
    from fastsim.integrations.data_service.outputs import _multipart_upload

    path = tmp_path / "large.fsr"
    content = b"x" * (16 * 1024 * 1024) + b"y" * 64
    path.write_bytes(content)
    job = {"size": len(content), "state": "pending"}
    transfer = {"transfer_id": "t1"}
    calls = []
    fail = True

    def handler(request):
        nonlocal fail
        if request.url.path.endswith("/multipart"):
            numbers = json.loads(request.content)["parts"]
            return httpx.Response(
                200, json={"parts": [{"part_number": n, "url": f"https://storage.test/{n}"} for n in numbers]}
            )
        if request.url.host == "storage.test":
            number = int(request.url.path[1:])
            calls.append(number)
            if number == 2 and fail:
                fail = False
                return httpx.Response(503)
            return httpx.Response(200, headers={"ETag": f'"part{number}"'})
        return httpx.Response(200, json={"status": "complete"})

    client = AssetsClient("https://api.test")
    client.http = httpx.Client(transport=httpx.MockTransport(handler))
    journal = tmp_path / "job.json"
    with pytest.raises(AssetsError):
        _multipart_upload(client, journal, job, path, "libraries/results", transfer, "results/run/large.fsr")
    persisted = json.loads(journal.read_text())
    result = _multipart_upload(client, journal, persisted, path, "libraries/results", transfer, "results/run/large.fsr")
    assert result["state"] == "uploaded"
    assert result["sha256"] == hashlib.sha256(content).hexdigest()
    assert calls.count(1) == 1
    assert calls.count(2) == 2


def test_empty_upload_worker_exits_cleanly_when_closed_immediately(tmp_path, monkeypatch):
    from fastsim.integrations.data_service.outputs import ResultUploadSession

    monkeypatch.setenv("FASTSIM_ASSETS_CACHE", str(tmp_path / "cache"))
    session = ResultUploadSession("https://api.test", "results", tmp_path / "out")
    result = session.finish(wait_seconds=5)
    assert result["state"] == "no_artifacts"
    assert result["files"] == []


def test_batch_upload_uses_one_authorization_and_commit(tmp_path):
    from fastsim.integrations.data_service.outputs import upload_batch

    root = tmp_path / "out"
    root.mkdir()
    paths = [root / "a.fsr", root / "b.fsr"]
    for path in paths:
        path.write_bytes(path.name.encode())
    session = {"output_root": str(root), "library_id": "results", "run_id": "run1"}
    api_calls = []

    def handler(request):
        if request.url.host == "api.test":
            api_calls.append(request.url.path)
            if request.url.path.endswith("/transfers"):
                files = json.loads(request.content)["files"]
                assert len(files) == 2
                return httpx.Response(
                    200,
                    json={
                        "transfer_id": "t1",
                        "files": [
                            {"path": item["path"], "url": "https://storage.test/" + item["path"], "method": "PUT"}
                            for item in files
                        ],
                    },
                )
            return httpx.Response(200, json={"status": "committed"})
        return httpx.Response(200)

    client = AssetsClient("https://api.test")
    client.http = httpx.Client(transport=httpx.MockTransport(handler))
    jobs = upload_batch(client, tmp_path / "journal", session, paths)
    assert len(jobs) == 2 and all(job["state"] == "committed" for job in jobs)
    assert len(api_calls) == 2
    upload_batch(client, tmp_path / "journal", session, paths)
    assert len(api_calls) == 2


def test_conditional_resolve_warm_and_missing_cache_repair(tmp_path, monkeypatch):
    monkeypatch.setenv("FASTSIM_ASSETS_CACHE", str(tmp_path))
    content = b"asset"
    digest = hashlib.sha256(content).hexdigest()
    requests = []

    def handler(request):
        if request.url.host == "api.test":
            body = json.loads(request.content)
            requests.append(body)
            if body.get("known_version") == "v1":
                return httpx.Response(200, json={"version": "v1", "unchanged": True, "files": []})
            return httpx.Response(
                200,
                json={
                    "version": "v1",
                    "files": [
                        {
                            "path": "a.usd",
                            "sha256": digest,
                            "size": len(content),
                            "url": "https://storage.test/a?signature=private",
                        }
                    ],
                },
            )
        return httpx.Response(200, content=content)

    client = AssetsClient("https://api.test")
    client.http = httpx.Client(transport=httpx.MockTransport(handler))
    first = client.prepare("demo")
    second = client.prepare("demo")
    assert requests[-1] == {"known_version": "v1"}
    assert second.cached_files == 1 and second.downloaded_bytes == 0
    (first.root / "a.usd").unlink()
    repaired = client.prepare("demo")
    assert requests[-2:] == [{"known_version": "v1"}, {"version": "v1"}]
    assert repaired.downloaded_bytes == len(content)
    inventory = next(tmp_path.rglob("inventory.json")).read_text()
    assert "signature" not in inventory and "url" not in inventory


def test_job_token_private_persistence_and_child_environment(tmp_path, monkeypatch):
    import os
    from types import SimpleNamespace

    from fastsim.integrations.data_service.outputs import ResultUploadSession

    monkeypatch.setenv("FASTSIM_ASSETS_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("FASTSIM_DATA_TOKEN", "operator-secret")
    calls = []

    def spawn(*args, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(pid=999999)

    monkeypatch.setattr("fastsim.integrations.data_service.outputs.subprocess.Popen", spawn)
    session = ResultUploadSession("https://api.test", "results", tmp_path / "out", run_id="job1", token="scoped-secret")
    assert calls[0]["env"]["FASTSIM_DATA_TOKEN"] == "scoped-secret"
    assert os.environ["FASTSIM_DATA_TOKEN"] == "operator-secret"
    credential = session.directory / "credential.json"
    assert credential.stat().st_mode & 0o777 == 0o600
    assert json.loads(credential.read_text())["token"] == "scoped-secret"
    assert "scoped-secret" not in (session.directory / "session.json").read_text()
    assert "scoped-secret" not in json.dumps(session.status())


def test_missing_scoped_credential_cannot_fall_back_to_global(tmp_path, monkeypatch):
    from fastsim.integrations.data_service.outputs import _job_token

    monkeypatch.setenv("FASTSIM_DATA_TOKEN", "operator-secret")
    with pytest.raises(AssetsError, match="global credentials cannot replace"):
        _job_token(tmp_path, {"scoped_token": True})


def test_job_renewal_recovers_when_response_is_lost(tmp_path):
    import time

    from fastsim.integrations.data_service.client import atomic_json
    from fastsim.integrations.data_service.outputs import _refresh_job_credential

    active_token = "old-scoped-token"
    expiry = time.time() + 10
    posts = 0

    def handler(request):
        nonlocal active_token, expiry, posts
        assert request.headers["Authorization"] == "Bearer " + active_token
        if request.method == "POST":
            posts += 1
            body = json.loads(request.content)
            active_token = body["next_token"]
            expiry = time.time() + 86400
            raise httpx.ReadError("response lost after committed rotation")
        return httpx.Response(200, json={"job_id": "job1", "expires_at": expiry})

    client = AssetsClient("https://api.test", token=active_token)
    client.http = httpx.Client(transport=httpx.MockTransport(handler))
    credential = tmp_path / "credential.json"
    atomic_json(credential, {"token": active_token, "expires_at": expiry})
    session = {"scoped_token": True, "run_id": "job1"}
    with pytest.raises(AssetsError):
        _refresh_job_credential(client, tmp_path, session)
    assert json.loads(credential.read_text())["next_token"] == active_token
    _refresh_job_credential(client, tmp_path, session)
    assert json.loads(credential.read_text())["token"] == active_token
    assert "next_token" not in json.loads(credential.read_text())
    assert posts == 1
