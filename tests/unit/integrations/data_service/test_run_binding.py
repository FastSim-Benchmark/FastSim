import json
from types import SimpleNamespace

import httpx
import pytest

from fastsim.integrations.data_service import create_run_binding, normalize_results_prefix
from fastsim.integrations.data_service.client import AssetsClient, AssetsError


@pytest.mark.parametrize(
    "value",
    [
        "/abs",
        "..",
        "../a",
        "a/../b",
        "a/.x",
        ".internal",
        "a//b",
        "s3://bucket",
        "C:/a",
        "a\\b",
        "%2e%2e/a",
        "x?key=secret",
        "x#fragment",
        "x\n",
        "/",
    ],
)
def test_prefix_rejects_unsafe_values(value):
    with pytest.raises(AssetsError):
        normalize_results_prefix(value)


def test_binding_rejects_forged_write_prefix(monkeypatch):
    monkeypatch.setattr(
        AssetsClient,
        "request",
        lambda *args: {
            "job_id": "j1",
            "asset_library": "a",
            "result_library": "r",
            "token": "secret",
            "results_prefix": "batch",
            "write_prefix": "results/batch/j2/",
        },
    )
    with pytest.raises(AssetsError, match="inconsistent"):
        create_run_binding("127.0.0.1", results_prefix="batch")


def test_scoped_batch_retry_preserves_targets_and_does_not_reupload(tmp_path):
    from fastsim.integrations.data_service.outputs import upload_batch, upload_job

    root = tmp_path / "out"
    root.mkdir()
    paths = [root / "a.fsr", root / "b.fsr"]
    for path in paths:
        path.write_bytes(path.name.encode())
    session = {
        "output_root": str(root),
        "library_id": "r",
        "run_id": "job",
        "results_prefix": "batch/day",
        "write_prefix": "results/batch/day/job/",
    }
    uploads = []
    commits = []

    def handler(request):
        if request.url.host == "storage.test":
            assert "Authorization" not in request.headers
            uploads.append(request.url.path)
            return httpx.Response(200)
        assert request.headers["Authorization"] == "Bearer scoped-secret"
        body = json.loads(request.content)
        if request.url.path.endswith("/transfers"):
            assert all(f["path"].startswith(session["write_prefix"]) for f in body["files"])
            return httpx.Response(
                200,
                json={
                    "transfer_id": "t",
                    "files": [{**f, "url": "http://storage.test/" + f["path"]} for f in body["files"]],
                },
            )
        commits.append(body)
        return httpx.Response(503 if len(commits) == 1 else 200, json={})

    client = AssetsClient("http://api.test", token="scoped-secret")
    client.http.close()
    client.http = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(AssetsError):
        upload_batch(client, tmp_path / "journal", session, paths)
    upload_batch(client, tmp_path / "journal", session, paths)
    assert len(uploads) == 2 and len(commits) == 2
    assert set(commits[-1]["metadata"]["file_sha256"]) == {session["write_prefix"] + p.name for p in paths}
    assert "scoped-secret" not in next((tmp_path / "journal" / "batches").glob("*.json")).read_text()
    bad = {**session, "write_prefix": "results/other/job/"}
    with pytest.raises(AssetsError):
        upload_job(client, tmp_path / "other-journal", bad, paths[0])
    client.close()


def test_session_validates_prefix_before_spawning_and_persists_no_token(tmp_path, monkeypatch):
    from fastsim.integrations.data_service.outputs import ResultUploadSession

    monkeypatch.setenv("FASTSIM_ASSETS_CACHE", str(tmp_path / "cache"))
    calls = []
    monkeypatch.setattr(
        "fastsim.integrations.data_service.outputs.subprocess.Popen",
        lambda *a, **k: calls.append(k) or SimpleNamespace(pid=999999),
    )
    with pytest.raises(AssetsError):
        ResultUploadSession(
            "127.0.0.1",
            "r",
            tmp_path / "out",
            run_id="j",
            token="job-secret",
            results_prefix="batch",
            write_prefix="results/other/j/",
        )
    assert calls == [] and not (tmp_path / "out").exists()
    session = ResultUploadSession(
        "127.0.0.1",
        "r",
        tmp_path / "out",
        run_id="j",
        token="job-secret",
        results_prefix="batch",
        write_prefix="results/batch/j/",
    )
    metadata = (session.directory / "session.json").read_text()
    assert json.loads(metadata)["results_prefix"] == "batch"
    assert "job-secret" not in metadata
    with pytest.raises(AssetsError):
        ResultUploadSession(
            "127.0.0.1", "r", tmp_path / "out", run_id="j", token="job-secret", results_prefix="different"
        )


def test_private_service_credentials_are_scoped_and_not_in_metadata(tmp_path, monkeypatch):
    from fastsim.integrations.data_service.credentials import credential_path, resolve_token, save_token

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("FASTSIM_DATA_TOKEN", raising=False)
    save_token("127.0.0.1:8090", "saved-test-token")
    path = credential_path("http://127.0.0.1:8090/")
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert resolve_token("127.0.0.1:8090") == "saved-test-token"
    assert resolve_token("127.0.0.1:8091") == ""
    monkeypatch.setenv("FASTSIM_DATA_TOKEN", "environment-test-token")
    assert resolve_token("127.0.0.1:8090") == "environment-test-token"
    assert resolve_token("127.0.0.1:8090", "explicit-test-token") == "explicit-test-token"
    monkeypatch.delenv("FASTSIM_DATA_TOKEN")
    path.chmod(0o644)
    with pytest.raises(AssetsError, match="private"):
        resolve_token("127.0.0.1:8090")


def test_cli_loopback_binding_uses_scoped_token_and_private_run_copy(tmp_path, monkeypatch):
    import hashlib
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    import yaml

    from fastsim.integrations.data_service import cli

    monkeypatch.setenv("FASTSIM_ASSETS_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("FASTSIM_DATA_TOKEN", "operator-test-token")
    calls = []
    files = {
        "project.yaml": b"component_index: components/index.yaml\n",
        "raw_assets/object.usd": b"fixture-asset",
        "components/index.yaml": b"components: {}\n",
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, value):
            data = value if isinstance(value, bytes) else json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers.get("Authorization"), payload))
            if self.path == "/api/v1/jobs":
                self.respond(
                    {
                        "job_id": "testjob",
                        "asset_library": "assets",
                        "result_library": "results",
                        "token": "scoped-test-token",
                        "results_prefix": "batch",
                        "write_prefix": "results/batch/testjob/",
                    }
                )
            else:
                assert self.path == "/api/v1/libraries/assets/resolve"
                self.respond(
                    {
                        "version": "fixture-v1",
                        "files": [
                            {
                                "path": path,
                                "sha256": hashlib.sha256(data).hexdigest(),
                                "size": len(data),
                                "url": f"http://127.0.0.1:{self.server.server_port}/storage/{path}",
                            }
                            for path, data in files.items()
                        ],
                    }
                )

        def do_GET(self):
            assert self.headers.get("Authorization") is None
            self.respond(files[self.path.removeprefix("/storage/")])

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    source = tmp_path / "run.yaml"
    source.write_text("scenario:\n  object:\n    uri: asset://raw_assets/object.usd\n")
    args = SimpleNamespace(run=source, data_service=f"127.0.0.1:{server.server_port}", results_prefix="batch/")
    try:
        report = cli.prepare_cli(args)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert calls[0] == ("/api/v1/jobs", "Bearer operator-test-token", {"results_prefix": "batch"})
    assert calls[1][1] == "Bearer scoped-test-token"
    assert args.asset_library == "assets" and args.result_library == "results"
    assert report["downloaded_bytes"] == sum(map(len, files.values()))
    assert args.project.read_bytes() == files["project.yaml"]
    run_text = args.run.read_text()
    assert "test-token" not in run_text
    assert source.read_text().endswith("asset://raw_assets/object.usd\n")
    assert (
        __import__("pathlib").Path(yaml.safe_load(run_text)["scenario"]["object"]["uri"]).read_bytes()
        == b"fixture-asset"
    )
    captured = {}
    monkeypatch.setattr(cli, "ResultUploadSession", lambda *a, **kw: captured.update(kw))
    cli.result_session(args, tmp_path / "out")
    assert captured["run_id"] == "testjob"
    assert captured["token"] == "scoped-test-token"
    assert captured["write_prefix"] == "results/batch/testjob/"
