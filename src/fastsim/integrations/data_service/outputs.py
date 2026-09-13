"""Durable direct result uploads, independent of Studio and the simulator loop."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from urllib.parse import quote

from .client import (
    AssetsClient,
    AssetsError,
    atomic_json,
    cache_root,
    normalize_results_prefix,
    normalize_service_url,
    result_write_prefix,
    secure_url,
)


class ResultUploadSession:
    def __init__(
        self,
        service_url: str,
        library_id: str,
        output_root: Path,
        *,
        run_id: str | None = None,
        token: str | None = None,
        results_prefix: str = "",
        write_prefix: str | None = None,
        asset_report: dict | None = None,
    ):
        self.run_id = run_id or uuid.uuid4().hex
        self.results_prefix = normalize_results_prefix(results_prefix)
        self.write_prefix = result_write_prefix(self.results_prefix, self.run_id)
        if write_prefix is not None and write_prefix != self.write_prefix:
            raise AssetsError("Result write prefix does not match the scoped job identity")
        from .client import safe_relative

        if safe_relative(self.run_id) != self.run_id or "/" in self.run_id:
            raise AssetsError("Invalid upload job identity")
        if token is not None and not token:
            raise AssetsError("A scoped job token cannot be empty")
        self.directory = cache_root() / "uploads" / self.run_id
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.output_root = output_root.resolve()
        if token is not None and (self.directory / "session.json").exists():
            existing = json.loads((self.directory / "session.json").read_text())
            if (
                existing["output_root"] != str(self.output_root)
                or existing.get("results_prefix", "") != self.results_prefix
                or existing["library_id"] != library_id
                or existing["service_url"] != normalize_service_url(service_url)
            ):
                raise AssetsError("This scoped job already belongs to another recording run; create a new job")
        self.output_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_json(
            self.directory / "session.json",
            {
                "service_url": normalize_service_url(service_url),
                "library_id": library_id,
                "output_root": str(self.output_root),
                "run_id": self.run_id,
                "results_prefix": self.results_prefix,
                "write_prefix": self.write_prefix,
                "owner_pid": os.getpid(),
                "scoped_token": token is not None,
                "assets": {"library_id": asset_report.get("library_id"), "version": asset_report.get("version")}
                if asset_report
                else None,
            },
        )
        if token is not None:
            atomic_json(self.directory / "credential.json", {"token": token})
        recover_uploads(exclude=self.directory)
        self.process = _spawn_worker(self.directory)

    def associate_run(self, run_id: str, *, plan_digest: str | None = None):
        if not isinstance(run_id, str) or not run_id or "/" in run_id or "\\" in run_id:
            raise AssetsError("Invalid simulation Run identity")
        session_file = self.directory / "session.json"
        session = json.loads(session_file.read_text())
        session["simulation_run_id"] = run_id
        if plan_digest is not None:
            session["plan_digest"] = plan_digest
        atomic_json(session_file, session)

    def finish(self, *, wait_seconds: float = 0):
        (self.directory / "closed").touch(mode=0o600)
        # Wake the detached worker without joining it on a simulation callback.
        try:
            import signal

            if (self.directory / "ready").exists():
                os.kill(self.process.pid, signal.SIGUSR1)
        except ProcessLookupError:
            pass
        if wait_seconds:
            with suppress(subprocess.TimeoutExpired):
                self.process.wait(timeout=wait_seconds)
        return self.status()

    def status(self):
        try:
            result = json.loads((self.directory / "status.json").read_text())
        except (OSError, ValueError):
            result = {"state": "pending"}
        return {"run_id": self.run_id, "journal": str(self.directory), **result}


def _job_token(directory, session):
    if not session.get("scoped_token"):
        return None
    try:
        credential = directory / "credential.json"
        if credential.is_symlink() or credential.stat().st_mode & 0o077:
            raise AssetsError("Job credential permissions must be private")
        token = json.loads(credential.read_text())["token"]
        if not isinstance(token, str) or not token:
            raise ValueError("empty credential")
        return token
    except (OSError, ValueError, KeyError):
        raise AssetsError("Scoped job credential is unavailable; global credentials cannot replace it") from None


def _refresh_job_credential(client, directory, session):
    """Renew only near expiry, with recoverable rotation and no per-file API calls."""
    if not session.get("scoped_token"):
        return
    credential_path = directory / "credential.json"
    credential = json.loads(credential_path.read_text())
    route = "jobs/" + quote(session["run_id"], safe="")
    client.token = credential["token"]
    # A previous response may have been lost after the server committed rotation.
    if credential.get("next_token"):
        client.token = credential["next_token"]
        try:
            job = client.request("GET", route)
        except AssetsError:
            client.token = credential["token"]
        else:
            credential = {"token": credential["next_token"], "expires_at": job["expires_at"]}
            atomic_json(credential_path, credential)
    if not credential.get("expires_at"):
        job = client.request("GET", route)
        credential["expires_at"] = job["expires_at"]
        atomic_json(credential_path, credential)
    if credential["expires_at"] - time.time() > 300:
        return
    import secrets

    proposed = credential.get("next_token") or ("faj_" + secrets.token_urlsafe(32))
    credential["next_token"] = proposed
    atomic_json(credential_path, credential)
    refreshed = client.request("POST", route + "/renew", {"ttl_seconds": 86400, "next_token": proposed})
    client.token = refreshed["token"]
    atomic_json(credential_path, {"token": refreshed["token"], "expires_at": refreshed["expires_at"]})


def _spawn_worker(directory):
    session = json.loads((directory / "session.json").read_text())
    token = _job_token(directory, session)
    environment = dict(os.environ)
    if token is not None:
        environment["FASTSIM_DATA_TOKEN"] = token
    return subprocess.Popen(
        [sys.executable, "-m", "fastsim.integrations.data_service.worker", str(directory)],
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def recover_uploads(*, exclude=None):
    """Resume unfinished journals after owner/service restart; duplicate workers lock out."""
    for session_file in (cache_root() / "uploads").glob("*/session.json"):
        directory = session_file.parent
        if directory == exclude:
            continue
        try:
            status = json.loads((directory / "status.json").read_text())
        except (OSError, ValueError):
            status = {}
        if status.get("state") not in {"complete", "no_artifacts"}:
            try:
                _spawn_worker(directory)
            except AssetsError as error:
                atomic_json(
                    directory / "status.json",
                    {"state": "authorization_required", "errors": [str(error)], "updated_at": time.time()},
                )


def _owner_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def finalized_files(root: Path):
    # Atomic .fsr publication is the native run.output commit boundary. Incomplete
    # temporary files are hidden and never match this suffix. Directory producers
    # must publish the final .fsr directory atomically after closing its children.
    for artifact in root.rglob("*.fsr"):
        if any(part.startswith(".") for part in artifact.relative_to(root).parts) or artifact.is_symlink():
            continue
        if artifact.is_file():
            yield artifact
        elif artifact.is_dir():
            for file in artifact.rglob("*"):
                if file.is_file() and not file.is_symlink():
                    yield file


def _session_write_prefix(session):
    expected = result_write_prefix(session.get("results_prefix", ""), session["run_id"])
    if session.get("write_prefix", expected) != expected:
        raise AssetsError("Result journal prefix does not match the scoped job identity")
    return expected


def upload_job(client: AssetsClient, directory: Path, session: dict, path: Path):
    relative = path.relative_to(Path(session["output_root"])).as_posix()
    identity = hashlib.sha256(relative.encode()).hexdigest()
    journal = directory / "jobs" / (identity + ".json")
    try:
        job = json.loads(journal.read_text())
    except (OSError, ValueError):
        stat = path.stat()
        job = {"path": relative, "size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "state": "pending", "attempts": 0}
    if job["state"] == "committed":
        return job
    if path.stat().st_size != job["size"] or path.stat().st_mtime_ns != job["mtime_ns"]:
        raise AssetsError("Finalized recording changed during upload")
    job["attempts"] += 1
    atomic_json(journal, job)
    target = _session_write_prefix(session) + relative
    endpoint = "libraries/" + quote(session["library_id"], safe="")
    if job["state"] != "uploaded":
        transfer = client.request(
            "POST",
            endpoint + "/transfers",
            {
                "operation": "upload",
                "run_id": session["run_id"],
                "idempotency_key": session["run_id"] + ":" + identity,
                "files": [{"path": target, "size": job["size"]}],
            },
        )
        item = transfer["files"][0]
        secure_url(item["url"])
        if item.get("multipart") and job["size"] >= 64 * 1024 * 1024:
            job = _multipart_upload(client, journal, job, path, endpoint, transfer, target)
        else:
            job = _single_upload(client, journal, job, path, item, transfer)
    client.request(
        "POST",
        endpoint + "/commit",
        {
            "transfer_id": job["transfer_id"],
            "metadata": {
                "run_id": session["run_id"],
                "simulation_run_id": session.get("simulation_run_id"),
                "assets": session.get("assets"),
                "plan_digest": session.get("plan_digest"),
                "file_sha256": {target: job["sha256"]},
            },
        },
    )
    job["state"] = "committed"
    atomic_json(journal, job)
    return job


def _single_upload(client, journal, job, path, item, transfer):
    secure_url(item["url"])
    digest = hashlib.sha256()

    def chunks():
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                yield chunk

    started = time.monotonic()
    headers = dict(item.get("headers") or {})
    headers["Content-Length"] = str(job["size"])
    try:
        response = client.http.request(item.get("method", "PUT"), item["url"], headers=headers, content=chunks())
    except Exception as error:
        raise AssetsError(f"Direct result upload failed ({type(error).__name__})") from None
    if response.status_code >= 300:
        raise AssetsError(f"Direct result upload failed (HTTP {response.status_code})")
    job.update(
        state="uploaded",
        transfer_id=transfer["transfer_id"],
        sha256=digest.hexdigest(),
        transfer_seconds=time.monotonic() - started,
    )
    atomic_json(journal, job)
    return job


def _multipart_upload(client, journal, job, path, endpoint, transfer, target):
    part_size = 16 * 1024 * 1024
    count = (job["size"] + part_size - 1) // part_size
    completed = job.setdefault("parts", {})
    missing = [number for number in range(1, count + 1) if str(number) not in completed]
    route = endpoint + "/transfers/" + quote(transfer["transfer_id"], safe="")
    signed = client.request("POST", route + "/multipart", {"path": target, "parts": missing})
    signatures = {part["part_number"]: part for part in signed["parts"]}
    digest = hashlib.sha256()
    started = time.monotonic()

    def send_part(number, chunk):
        part = signatures[number]
        secure_url(part["url"])
        try:
            response = client.http.put(part["url"], content=chunk, headers=part.get("headers") or {})
        except Exception as error:
            raise AssetsError(f"Direct multipart upload failed ({type(error).__name__})") from None
        if response.status_code >= 300 or not response.headers.get("etag"):
            raise AssetsError(f"Direct multipart upload failed (HTTP {response.status_code})")
        return number, response.headers["etag"]

    def record(future):
        number, etag = future.result()
        completed[str(number)] = etag
        job["transfer_id"] = transfer["transfer_id"]
        atomic_json(journal, job)

    with ThreadPoolExecutor(max_workers=4) as executor, path.open("rb") as stream:
        pending = []
        for number in range(1, count + 1):
            chunk = stream.read(part_size)
            digest.update(chunk)
            if str(number) in completed:
                continue
            pending.append(executor.submit(send_part, number, chunk))
            if len(pending) >= 4:
                record(pending.pop(0))
        for future in pending:
            record(future)
    client.request(
        "POST",
        route + "/multipart/complete",
        {
            "path": target,
            "parts": [
                {"part_number": int(number), "etag": etag}
                for number, etag in sorted(completed.items(), key=lambda item: int(item[0]))
            ],
        },
    )
    job.update(
        state="uploaded",
        transfer_id=transfer["transfer_id"],
        sha256=digest.hexdigest(),
        transfer_seconds=time.monotonic() - started,
    )
    atomic_json(journal, job)
    return job


def upload_batch(client, directory, session, paths):
    """Authorize all newly committed files once, transfer directly, then commit once."""
    paths = sorted(paths)
    if not paths:
        return []
    root = Path(session["output_root"])
    descriptions = [
        {"path": path.relative_to(root).as_posix(), "size": path.stat().st_size, "mtime_ns": path.stat().st_mtime_ns}
        for path in paths
    ]
    batch_id = hashlib.sha256(json.dumps(descriptions, sort_keys=True).encode()).hexdigest()
    journal = directory / "batches" / (batch_id + ".json")
    try:
        batch = json.loads(journal.read_text())
    except (OSError, ValueError):
        batch = {"state": "pending", "files": [{**item, "state": "pending"} for item in descriptions]}
    if batch["state"] == "committed":
        return batch["files"]
    endpoint = "libraries/" + quote(session["library_id"], safe="")
    targets = [_session_write_prefix(session) + item["path"] for item in descriptions]
    if batch["state"] != "uploaded":
        transfer = client.request(
            "POST",
            endpoint + "/transfers",
            {
                "operation": "upload",
                "run_id": session["run_id"],
                "idempotency_key": session["run_id"] + ":" + batch_id,
                "files": [
                    {"path": target, "size": item["size"]} for target, item in zip(targets, descriptions, strict=False)
                ],
            },
        )
        plans = {item["path"]: item for item in transfer["files"]}
        batch["transfer_id"] = transfer["transfer_id"]
        atomic_json(journal, batch)
        for path, job, target in zip(paths, batch["files"], targets, strict=False):
            if job["state"] == "uploaded":
                continue
            item = plans[target]
            file_journal = directory / "parts" / (hashlib.sha256(target.encode()).hexdigest() + ".json")
            try:
                previous = json.loads(file_journal.read_text())
                if previous.get("transfer_id") == transfer["transfer_id"]:
                    job.update(previous)
            except (OSError, ValueError):
                pass
            if job["state"] != "uploaded":
                if item.get("multipart") and job["size"] >= 64 * 1024 * 1024:
                    _multipart_upload(client, file_journal, job, path, endpoint, transfer, target)
                else:
                    _single_upload(client, file_journal, job, path, item, transfer)
            atomic_json(journal, batch)
        batch["state"] = "uploaded"
        atomic_json(journal, batch)
    client.request(
        "POST",
        endpoint + "/commit",
        {
            "transfer_id": batch["transfer_id"],
            "metadata": {
                "run_id": session["run_id"],
                "simulation_run_id": session.get("simulation_run_id"),
                "assets": session.get("assets"),
                "plan_digest": session.get("plan_digest"),
                "file_sha256": {target: job["sha256"] for target, job in zip(targets, batch["files"], strict=False)},
            },
        },
    )
    batch["state"] = "committed"
    for job in batch["files"]:
        job["state"] = "committed"
    atomic_json(journal, batch)
    return batch["files"]


class _SignalWakeup:
    """Signal handlers only assign a flag; normal code polls it within 50 ms.

    threading.Event.set acquires a non-reentrant lock and can deadlock when a
    signal interrupts Event.wait/clear, or another signal interrupts set itself.
    This worker receives signals on its main thread, so no thread lock is needed.
    """

    def __init__(self):
        self.pending = False

    def set(self):
        self.pending = True

    def clear(self):
        self.pending = False

    def wait(self, timeout):
        deadline = time.monotonic() + timeout
        while not self.pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.05, remaining))


def work(directory: Path):
    import fcntl
    import signal

    wake = _SignalWakeup()
    signal.signal(signal.SIGUSR1, lambda *_: wake.set())
    directory = directory.resolve()
    lock = (directory / "worker.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    (directory / "ready").touch(mode=0o600)
    session = json.loads((directory / "session.json").read_text())
    client = AssetsClient(session["service_url"], token=_job_token(directory, session))
    root = Path(session["output_root"])
    retry = 1
    committed = {}
    for batch_file in (directory / "batches").glob("*.json"):
        try:
            batch = json.loads(batch_file.read_text())
            if batch["state"] == "committed":
                committed.update({item["path"]: item for item in batch["files"]})
        except (OSError, ValueError, KeyError):
            pass
    try:
        while True:
            session = json.loads((directory / "session.json").read_text())
            if session.get("scoped_token"):
                client.token = _job_token(directory, session)
            jobs = list(committed.values())
            errors = []
            try:
                _refresh_job_credential(client, directory, session)
                pending = []
                for path in finalized_files(root):
                    relative = path.relative_to(root).as_posix()
                    if relative not in committed:
                        pending.append(path)
                    elif (
                        path.stat().st_size != committed[relative]["size"]
                        or path.stat().st_mtime_ns != committed[relative]["mtime_ns"]
                    ):
                        raise AssetsError("Finalized recording changed after upload")
                uploaded = upload_batch(client, directory, session, pending)
                committed.update({item["path"]: item for item in uploaded})
                jobs = list(committed.values())
            except Exception as error:
                # Do not persist transport exception strings, which can contain signatures.
                errors.append(str(error) if isinstance(error, AssetsError) else type(error).__name__)
            closed = (directory / "closed").exists() or not _owner_alive(session["owner_pid"])
            state = (
                (
                    "authorization_required"
                    if any("HTTP 401" in error or "HTTP 403" in error for error in errors)
                    else "retrying"
                )
                if errors
                else (("complete" if jobs else "no_artifacts") if closed else "watching")
            )
            atomic_json(
                directory / "status.json", {"state": state, "files": jobs, "errors": errors, "updated_at": time.time()}
            )
            if closed and not errors:
                return
            retry = min(retry * 2, 60) if errors else 1
            wake.wait(retry)
            wake.clear()
    finally:
        client.close()
        lock.close()
