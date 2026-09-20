"""Metadata-only API access and parallel direct storage transfers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import ssl
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlsplit

import httpx
import yaml


class AssetsError(RuntimeError):
    """Sanitized data-binding failure; never includes signed URLs or credentials."""


def safe_relative(value: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\0" in value:
        raise AssetsError("Invalid asset path")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts) or PurePosixPath(value).is_absolute() or ":" in parts[0]:
        raise AssetsError("Asset path escapes its library")
    return value


def secure_url(value: str) -> str:
    """Validate an explicit transport URL without altering signed query bytes."""
    message = "Data and storage endpoints must use credential-free HTTP or HTTPS URLs"
    if not isinstance(value, str) or any(ord(char) <= 32 or ord(char) == 127 for char in value) or "\\" in value:
        raise AssetsError(message)
    try:
        parsed = urlsplit(value)
        port = parsed.port
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or port == 0
        ):
            raise ValueError
    except ValueError:
        raise AssetsError(message) from None
    return value


def normalize_service_url(value: str) -> str:
    """Bare service addresses use HTTP; explicitly requested HTTPS stays HTTPS."""
    if not isinstance(value, str):
        raise AssetsError("Invalid data service address")
    value = value.strip()
    if "://" not in value:
        # Brackets are required when an IPv6 literal also specifies a port.
        import ipaddress

        with suppress(ValueError):
            value = "[" + str(ipaddress.IPv6Address(value)) + "]"
        value = "http://" + value
    value = secure_url(value)
    if urlsplit(value).query:
        raise AssetsError("Service URL cannot contain a query")
    return value.rstrip("/")


def normalize_results_prefix(value: str) -> str:
    """Normalize a relative batch path beneath results; never decode path syntax."""
    if not isinstance(value, str) or len(value) > 1024:
        raise AssetsError("Results prefix must be a relative path of at most 1024 characters")
    if value == "":
        return ""
    if any(ord(char) <= 32 or ord(char) == 127 for char in value) or any(
        char in value for char in ("\\", ":", "%", "?", "#")
    ):
        raise AssetsError("Invalid results prefix")
    value = value.rstrip("/")
    if not value or any(not part or part.startswith(".") for part in value.split("/")):
        raise AssetsError("Results prefix must be relative without reserved dot segments")
    return value


def result_write_prefix(results_prefix: str, run_id: str) -> str:
    prefix = normalize_results_prefix(results_prefix)
    if not isinstance(run_id, str) or not run_id or normalize_results_prefix(run_id) != run_id or "/" in run_id:
        raise AssetsError("Invalid upload job identity")
    return "results/" + (prefix + "/" if prefix else "") + run_id + "/"


def create_run_binding(
    service_url: str,
    *,
    asset_library: str | None = None,
    result_library: str | None = None,
    results_prefix: str = "",
    token: str | None = None,
) -> dict:
    prefix = normalize_results_prefix(results_prefix)
    client = AssetsClient(service_url, token=token)
    try:
        body = {"results_prefix": prefix}
        if asset_library is not None:
            body["asset_library"] = asset_library
        if result_library is not None:
            body["result_library"] = result_library
        job = client.request("POST", "jobs", body)
        try:
            expected = result_write_prefix(prefix, job["job_id"]) if job["result_library"] else None
            if (
                job.get("results_prefix", "") != prefix
                or job["write_prefix"] != expected
                or not job["asset_library"]
                or not isinstance(job["token"], str)
                or not job["token"]
                or (asset_library is not None and job["asset_library"] != asset_library)
                or (result_library is not None and job["result_library"] != result_library)
            ):
                raise ValueError
            return {
                "service_url": client.service_url,
                "asset_library": job["asset_library"],
                "result_library": job["result_library"],
                "results_prefix": prefix,
                "job_id": job["job_id"],
                "job_token": job["token"],
                "write_prefix": expected,
            }
        except (KeyError, TypeError, ValueError):
            raise AssetsError("Data service returned an inconsistent run binding") from None
    finally:
        client.close()


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, tmp = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def cache_root() -> Path:
    return Path(os.environ.get("FASTSIM_ASSETS_CACHE", "~/.cache/fastsim/assets-service")).expanduser()


@dataclass(frozen=True)
class PreparedAssets:
    root: Path
    version: str
    library_id: str
    downloaded_bytes: int
    cached_files: int
    elapsed_seconds: float
    resolve_seconds: float = 0.0
    cache_check_seconds: float = 0.0
    download_seconds: float = 0.0


class AssetsClient:
    def __init__(
        self, service_url: str, *, token: str | None = None, workers: int = 8, transfer_network: str | None = None
    ):
        if transfer_network not in (None, "external", "internal"):
            raise AssetsError("Unsupported transfer network")
        self.transfer_network = transfer_network
        self.service_url = normalize_service_url(service_url)
        self.workers = max(1, min(workers, 32))
        from .credentials import resolve_token

        self.token = resolve_token(self.service_url, token)
        context = ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE"))
        self.http = httpx.Client(
            verify=context,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(120, connect=15),
            limits=httpx.Limits(max_connections=self.workers + 2),
        )

    def close(self):
        self.http.close()

    def request(self, method: str, path: str, body=None):
        try:
            headers = {"Authorization": "Bearer " + self.token} if self.token else {}
            if self.transfer_network is not None:
                headers["X-FastSim-Transfer-Network"] = self.transfer_network
            response = self.http.request(method, self.service_url + "/api/v1/" + path, json=body, headers=headers)
            if response.status_code >= 300:
                raise AssetsError(f"Data service request failed (HTTP {response.status_code})")
            return response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise AssetsError(f"Data service unavailable ({type(error).__name__})") from None

    def prepare(self, library_id: str, *, version: str | None = None, progress=None) -> PreparedAssets:
        started = time.monotonic()
        scope = hashlib.sha256((self.service_url + "\0" + library_id).encode()).hexdigest()
        scope_root = cache_root() / "libraries" / scope
        scope_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        import fcntl

        with (scope_root / "prepare.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._prepare_locked(library_id, version, scope_root, started, progress)

    def _prepare_locked(self, library_id, version, scope_root, started, progress=None):
        latest_path = scope_root / "inventory.json"
        try:
            inventory = json.loads(latest_path.read_text())
        except (OSError, ValueError):
            inventory = {}
        body = {"version": version} if version else {}
        if inventory.get("version") and (version is None or version == inventory["version"]):
            body["known_version"] = inventory["version"]
        resolving = time.monotonic()
        snapshot = self.request("POST", f"libraries/{quote(library_id, safe='')}/resolve", body)
        resolve_seconds = time.monotonic() - resolving
        unchanged = snapshot.get("unchanged", False)
        version = str(snapshot["version"])
        files = inventory["files"] if unchanged else snapshot["files"]
        if progress:
            progress({"event": "resolved", "files": len(files), "bytes": sum(item["size"] for item in files), "cached_snapshot": unchanged})
        root = scope_root / hashlib.sha256(version.encode()).hexdigest() / "assets_lib"
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        records_path = root.parent / "verified.json"
        try:
            records = json.loads(records_path.read_text())
        except (OSError, ValueError):
            records = {}
        checking = time.monotonic()
        seen = set()
        directories = {root}
        pending = []
        cached = 0
        for item in files:
            path = safe_relative(item["path"])
            if path in seen:
                raise AssetsError("Duplicate snapshot path")
            seen.add(path)
            if not re.fullmatch("[0-9a-f]{64}", item["sha256"]) or type(item["size"]) is not int or item["size"] < 0:
                raise AssetsError("Invalid asset integrity metadata")
            target = root / path
            parent = target.parent
            while parent not in directories:
                directories.add(parent)
                parent = parent.parent
            record = records.get(path)
            try:
                stat = target.lstat()
                import stat as stat_module

                if not stat_module.S_ISREG(stat.st_mode):
                    raise AssetsError("Cache asset must be a regular file")
                identity = [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino]
                if (
                    record
                    and record["sha256"] == item["sha256"]
                    and record["identity"] == identity
                    and stat.st_size == item["size"]
                ):
                    cached += 1
                    continue
            except FileNotFoundError:
                pass
            pending.append(item)
        # Validate each parent once, instead of resolving every ancestor 721 times.
        # Private cache roots and a snapshot lock serialize all client writers.
        for directory in sorted(directories, key=lambda path: len(path.parts)):
            if directory.is_symlink():
                raise AssetsError("Cache directories cannot be symlinks")
            directory.mkdir(exist_ok=True, mode=0o700)
        cache_check_seconds = time.monotonic() - checking
        if progress:
            progress({"event": "cache", "files": len(files), "cached_files": cached, "pending_files": len(pending)})
        if pending and unchanged:
            resolving = time.monotonic()
            snapshot = self.request("POST", f"libraries/{quote(library_id, safe='')}/resolve", {"version": version})
            resolve_seconds += time.monotonic() - resolving
            plans = {item["path"]: item for item in snapshot["files"]}
            pending = [plans[item["path"]] for item in pending]
        downloading = time.monotonic()

        def fetch(item):
            secure_url(item["url"])
            target = root / item["path"]
            partial = target.parent / ("." + target.name + ".partial")
            if partial.is_symlink():
                raise AssetsError("Cache partial cannot be a symlink")
            digest = hashlib.sha256()
            size = 0
            transferred = 0
            if partial.exists():
                with partial.open("rb") as previous:
                    while chunk := previous.read(1024 * 1024):
                        size += len(chunk)
                        digest.update(chunk)
                if size >= item["size"]:
                    partial.unlink()
                    size = 0
                    digest = hashlib.sha256()
            headers = dict(item.get("headers") or {})
            if size:
                headers["Range"] = f"bytes={size}-"
            try:
                with self.http.stream("GET", item["url"], headers=headers) as response:
                    if response.status_code not in (200, 206):
                        raise AssetsError(f"Direct asset download failed (HTTP {response.status_code})")
                    if response.status_code == 206:
                        if not size or not response.headers.get("Content-Range", "").startswith(f"bytes {size}-"):
                            raise AssetsError("Invalid storage resume range")
                    else:
                        size = 0
                        digest = hashlib.sha256()
                    with partial.open("ab" if size else "wb") as stream:
                        for chunk in response.iter_bytes(1024 * 1024):
                            size += len(chunk)
                            transferred += len(chunk)
                            if size > item["size"]:
                                raise AssetsError("Asset exceeds declared size")
                            stream.write(chunk)
                            digest.update(chunk)
                if size != item["size"] or digest.hexdigest() != item["sha256"]:
                    partial.unlink(missing_ok=True)
                    raise AssetsError("Asset integrity check failed")
                os.chmod(partial, 0o444)
                os.replace(partial, target)
                stat = target.stat()
                record = {
                    "sha256": item["sha256"],
                    "identity": [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino],
                }
                if progress:
                    progress({"event": "downloaded", "path": item["path"], "bytes": item["size"]})
                return item["path"], record, transferred
            except httpx.HTTPError as error:
                raise AssetsError(f"Direct storage unavailable ({type(error).__name__})") from None

        if pending:
            with ThreadPoolExecutor(max_workers=self.workers) as executor:
                results = list(executor.map(fetch, pending))
            records.update({path: record for path, record, _ in results})
            atomic_json(records_path, records)
        else:
            results = []
        download_seconds = time.monotonic() - downloading
        if not unchanged:
            atomic_json(
                latest_path,
                {
                    "version": version,
                    "files": [{key: item[key] for key in ("path", "size", "sha256")} for item in files],
                },
            )
        return PreparedAssets(
            root,
            version,
            library_id,
            sum(item[2] for item in results),
            cached,
            time.monotonic() - started,
            resolve_seconds,
            cache_check_seconds,
            download_seconds,
        )


def resolve_asset_references(value, root: Path):
    """Resolve explicit library-relative references, preserving YAML fragment selectors."""
    if isinstance(value, dict):
        return {key: resolve_asset_references(item, root) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_asset_references(item, root) for item in value]
    if isinstance(value, str) and value.startswith("asset://"):
        path, separator, fragment = value[len("asset://") :].partition("#")
        target = (root / safe_relative(path)).resolve(strict=True)
        if not target.is_relative_to(root.resolve()):
            raise AssetsError("Asset reference escapes its library")
        return str(target) + (separator + fragment if separator else "")
    return value


def asset_run_reference(source: Path | str) -> str | None:
    """Recognize explicit library-relative Run sources without Path normalization."""
    if not isinstance(source, str) or not source.startswith("asset:"):
        return None
    if not source.startswith("asset://") or "?" in source or "#" in source:
        raise AssetsError("Run asset reference must be asset://relative/path.yaml without a query or fragment")
    return safe_relative(source[len("asset://") :])


def bind_assets(
    config_path: Path | str,
    *,
    service_url: str | None,
    asset_library: str | None,
    project_file: Path | None = None,
    config_text: str | None = None,
    token: str | None = None,
    progress=None,
):
    """Prepare an immutable library and a private Run copy for the normal compiler."""
    started = time.monotonic()
    prepared = None
    reference = asset_run_reference(config_path)
    if reference is not None and not (service_url or asset_library or project_file):
        raise AssetsError("An asset:// Run requires --data-service or an explicit local asset library")
    if reference is None:
        config_path = Path(config_path)
    if service_url:
        if not asset_library:
            raise AssetsError("An asset library is required with a data service")
        client = AssetsClient(service_url, token=token)
        try:
            prepared = client.prepare(asset_library, progress=progress)
        finally:
            client.close()
        root = prepared.root
        project_file = root / "project.yaml"
    else:
        root = (
            Path(asset_library).expanduser().resolve()
            if asset_library
            else (project_file.parent if project_file else config_path.parent / "assets_lib").resolve()
        )
    if reference is not None:
        try:
            config_path = (root / reference).resolve(strict=True)
        except (FileNotFoundError, NotADirectoryError):
            raise AssetsError(f"Run configuration not found in the selected asset library: {reference}") from None
        if not config_path.is_relative_to(root.resolve()):
            raise AssetsError("Run configuration escapes its asset library")
        if not config_path.is_file():
            raise AssetsError(f"Run configuration is not a file: {reference}")
    text = config_path.read_text(encoding="utf-8") if config_text is None else config_text
    value = resolve_asset_references(yaml.safe_load(text), root)
    # Keep remote Run copies alongside their immutable snapshot in the trusted cache.
    run_dir = root.parent / ".runs" if prepared else cache_root() / "local-runs"
    run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    run_path = run_dir / (uuid.uuid4().hex + ".yaml")
    run_path.write_text(yaml.safe_dump(value, sort_keys=False))
    run_path.chmod(0o600)
    report = {
        "library_id": asset_library,
        "version": prepared.version if prepared else None,
        "downloaded_bytes": prepared.downloaded_bytes if prepared else 0,
        "cached_files": prepared.cached_files if prepared else 0,
        "prepare_seconds": time.monotonic() - started,
        "resolve_seconds": prepared.resolve_seconds if prepared else 0,
        "cache_check_seconds": prepared.cache_check_seconds if prepared else 0,
        "download_seconds": prepared.download_seconds if prepared else 0,
    }
    if reference is not None:
        report["run_source"] = "asset://" + reference
    return run_path, project_file, report
