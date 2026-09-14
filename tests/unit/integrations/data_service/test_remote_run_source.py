import hashlib
from types import SimpleNamespace

import httpx
import pytest
import yaml

from fastsim.integrations.data_service import cli
from fastsim.integrations.data_service.client import AssetsClient, AssetsError, bind_assets


@pytest.fixture
def remote_library(tmp_path, monkeypatch):
    monkeypatch.setenv("FASTSIM_ASSETS_CACHE", str(tmp_path / "cache"))
    files = {
        "project.yaml": b"schema: fastsim-project/1\n",
        "run_configs/1e.yaml": b"name: from-service\nsolver: asset://components/solver.yaml#arm\n",
        "components/solver.yaml": b"config: {}\n",
    }
    transfers = []

    def handler(request):
        if request.url.host == "api.test":
            assert request.headers["Authorization"] == "Bearer test-token"
            return httpx.Response(
                200,
                json={
                    "version": "v1",
                    "files": [
                        {
                            "path": path,
                            "size": len(body),
                            "sha256": hashlib.sha256(body).hexdigest(),
                            "url": "https://storage.test/" + path,
                        }
                        for path, body in files.items()
                    ],
                },
            )
        assert "Authorization" not in request.headers
        transfers.append(request.url.path)
        return httpx.Response(200, content=files[request.url.path.lstrip("/")])

    original = AssetsClient.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.http.close()
        self.http = httpx.Client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(AssetsClient, "__init__", init)
    return transfers


def test_service_run_uses_verified_snapshot_and_existing_cache(remote_library):
    options = dict(service_url="https://api.test", asset_library="demo", token="test-token")
    run, project, report = bind_assets("asset://run_configs/1e.yaml", **options)
    value = yaml.safe_load(run.read_text())
    assert value["name"] == "from-service"
    assert value["solver"] == str(project.parent / "components/solver.yaml") + "#arm"
    assert report["run_source"] == "asset://run_configs/1e.yaml"
    assert report["version"] == "v1"
    assert len(remote_library) == 3
    second, _, cached = bind_assets("asset://run_configs/1e.yaml", **options)
    assert second != run and second.read_bytes() == run.read_bytes()
    assert cached["downloaded_bytes"] == 0 and len(remote_library) == 3


def test_missing_service_run_does_not_fall_back_to_local_file(remote_library, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "missing.yaml").write_text("name: local\n")
    with pytest.raises(AssetsError, match="not found in the selected asset library"):
        bind_assets("asset://missing.yaml", service_url="https://api.test", asset_library="demo", token="test-token")


@pytest.mark.parametrize(
    "source",
    [
        "asset://../outside.yaml",
        "asset:///tmp/a.yaml",
        "asset://a//b.yaml",
        "asset://run.yaml#section",
        "asset://run.yaml?token=secret",
        "asset:/run.yaml",
    ],
)
def test_invalid_run_reference_rejected_before_job_creation(source, monkeypatch):
    monkeypatch.setattr(cli, "create_run_binding", lambda *a, **k: pytest.fail("invalid path reached network"))
    args = SimpleNamespace(run=source, data_service="api.test", lock=None, result_library=None)
    with pytest.raises(AssetsError):
        cli.prepare_cli(args)


def test_run_reference_requires_explicit_library(monkeypatch):
    monkeypatch.setattr(cli, "create_run_binding", lambda *a, **k: pytest.fail("missing context reached network"))
    with pytest.raises(AssetsError, match="requires --data-service"):
        cli.prepare_cli(SimpleNamespace(run="asset://run.yaml", data_service=None))


def test_local_source_and_explicit_local_library_keep_working(tmp_path, monkeypatch):
    monkeypatch.setenv("FASTSIM_ASSETS_CACHE", str(tmp_path / "cache"))
    library = tmp_path / "library"
    library.mkdir()
    source = library / "run.yaml"
    source.write_text("name: local\n")
    options = dict(service_url=None, asset_library=str(library))
    local, _, _ = bind_assets(source, **options)
    referenced, _, _ = bind_assets("asset://run.yaml", **options)
    assert local.read_bytes() == referenced.read_bytes() == source.read_bytes()
    outside = tmp_path / "outside.yaml"
    outside.write_text("name: outside\n")
    (library / "escape.yaml").symlink_to(outside)
    with pytest.raises(AssetsError, match="escapes"):
        bind_assets("asset://escape.yaml", **options)


def test_remote_cli_uses_job_credentials_and_replaces_entry_path(monkeypatch, tmp_path):
    source = "asset://run_configs/1e.yaml"
    binding = {
        "service_url": "http://api.test",
        "asset_library": "demo",
        "result_library": "results",
        "job_token": "job-token",
    }
    monkeypatch.setattr(cli, "create_run_binding", lambda *a, **k: binding)
    called = []

    def bind(path, **kwargs):
        called.append((path, kwargs))
        return tmp_path / "bound.yaml", tmp_path / "project.yaml", {"run_source": source}

    monkeypatch.setattr(cli, "bind_assets", bind)
    args = SimpleNamespace(run=source, data_service="api.test")
    assert cli.prepare_cli(args)["run_source"] == source
    assert called[0][0] == source and called[0][1]["token"] == "job-token"
    assert args.run == tmp_path / "bound.yaml"
    assert args.project == tmp_path / "project.yaml" and args.result_library == "results"
