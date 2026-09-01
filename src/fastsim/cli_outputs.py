"""Bounded operator commands for FastSim output artifacts."""

from __future__ import annotations

import argparse
import concurrent.futures
import math
import os
import shutil
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastsim.config.user_settings import UserSettings, effective_setting

_MAX_SCAN_FILES = 100_000
_MAX_SCAN_DEPTH = 16


class OutputCommandError(ValueError):
    """Stable operator error for unsafe or unavailable output operations."""


@dataclass(frozen=True, slots=True)
class OutputArtifact:
    path: Path
    relative_path: str
    status: str
    size_bytes: int
    modified_unix_s: float

    def to_dict(self) -> dict[str, object]:
        return {
            "modified_unix_s": self.modified_unix_s,
            "path": str(self.path),
            "relative_path": self.relative_path,
            "size_bytes": self.size_bytes,
            "status": self.status,
        }


def add_outputs_parser(commands: argparse._SubParsersAction) -> None:
    outputs = commands.add_parser("outputs", help="Discover, inspect, verify, open, and clean Run outputs")
    outputs.add_argument("--output-root", type=Path, help="Override the output root for this command")
    subcommands = outputs.add_subparsers(dest="outputs_command", required=True)

    root = subcommands.add_parser("root", help="Show the effective output root")
    _json(root)

    listing = subcommands.add_parser("list", help="List bounded FSR artifacts under the output root")
    listing.add_argument("--status", choices=("all", "complete", "incomplete"), default="all")
    listing.add_argument("--sort", choices=("newest", "oldest", "name", "size"), default="newest")
    listing.add_argument("--limit", type=_bounded_limit, default=100)
    listing.add_argument("--verify", action="store_true", help="Validate returned complete FSR files")
    listing.add_argument("--workers", type=_worker_count, help="Workers used only with --verify")
    _json(listing)

    stats = subcommands.add_parser("stats", help="Summarize output count, size, and filesystem capacity")
    _json(stats)

    inspect = subcommands.add_parser("inspect", help="Inspect one FSR using the optional FSR Viewer")
    inspect.add_argument("target")
    inspect.add_argument("--gap-limit", type=_non_negative_integer, default=100)
    _json(inspect)

    verify = subcommands.add_parser("verify", help="Validate one FSR without starting a simulator")
    verify.add_argument("target")
    _json(verify)

    open_command = subcommands.add_parser("open", help="Open one FSR in the optional browser Viewer")
    open_command.add_argument("target")
    open_command.add_argument("--host", default="127.0.0.1")
    open_command.add_argument("--port", type=_port, default=0)
    open_command.add_argument("--no-browser", action="store_true")
    open_command.add_argument("--rebuild-cache", action="store_true")
    open_command.add_argument("--no-prepare-cache", action="store_true")
    open_command.add_argument("--cache-dir", type=Path, help="Override the prepared-frame cache root")
    open_command.add_argument("--cache-limit-gb", type=_positive_float, help="Override the Viewer cache limit")
    open_command.add_argument("--workers", type=_worker_count, help="Override Viewer cache preparation workers")
    _json(open_command)

    remove = subcommands.add_parser("remove", help="Remove one exact output artifact")
    remove.add_argument("target")
    remove.add_argument("--yes", action="store_true", help="Confirm removal of this exact file")
    _json(remove)

    clean = subcommands.add_parser("clean", help="Remove abandoned .incomplete artifacts only")
    clean.add_argument("--older-than-hours", type=_non_negative_float, default=24.0)
    clean.add_argument("--yes", action="store_true", help="Confirm removal of matching incomplete files")
    _json(clean)


def output_root(args: argparse.Namespace, settings: UserSettings) -> tuple[Path, str]:
    explicit = getattr(args, "output_root", None)
    if explicit is not None:
        return explicit.expanduser().resolve(strict=False), "command_line"
    resolved = effective_setting(settings, "outputs.root")
    if resolved.value is not None:
        return Path(str(resolved.value)).resolve(strict=False), resolved.source
    return (Path.cwd() / "outputs").resolve(strict=False), "default"


def run_outputs(args: argparse.Namespace, settings: UserSettings) -> tuple[dict[str, Any] | None, int]:
    root, source = output_root(args, settings)
    command = args.outputs_command
    if command == "root":
        return {"exists": root.is_dir(), "ok": True, "root": str(root), "source": source}, 0
    if command == "open":
        target = _resolve_target(root, args.target)
        return None, _open_viewer(target, args, settings)
    if command in {"inspect", "verify"}:
        target = _resolve_target(root, args.target)
        summary = _inspect_fsr(target, gap_limit=getattr(args, "gap_limit", 0))
        if command == "inspect":
            return summary | {"ok": True, "path": str(target)}, 0
        return {
            "completion": summary.get("integrity", {}).get("completion"),
            "file": summary.get("file"),
            "integrity": summary.get("integrity"),
            "ok": True,
            "path": str(target),
        }, 0
    if command == "remove":
        if not args.yes:
            raise OutputCommandError("outputs remove requires --yes because it removes one exact artifact")
        target = _resolve_target(root, args.target, allow_incomplete=True)
        size = target.stat().st_size
        target.unlink()
        return {"ok": True, "path": str(target), "removed": True, "size_bytes": size}, 0

    artifacts = _scan_outputs(root)
    if command == "list":
        filtered = (
            artifacts if args.status == "all" else tuple(item for item in artifacts if item.status == args.status)
        )
        total_selected = len(filtered)
        filtered = _sort_artifacts(filtered, args.sort)[: args.limit]
        records = [item.to_dict() for item in filtered]
        if args.verify:
            workers = args.workers or _max_workers(settings)
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
                results = executor.map(_verify_artifact, (item.path for item in filtered))
                for record, verification in zip(records, results, strict=True):
                    record["verification"] = verification
        return {
            "artifacts": records,
            "count": len(records),
            "ok": True,
            "root": str(root),
            "root_source": source,
            "truncated": total_selected > len(filtered),
        }, 0
    if command == "stats":
        complete = tuple(item for item in artifacts if item.status == "complete")
        incomplete = tuple(item for item in artifacts if item.status == "incomplete")
        capacity = shutil.disk_usage(root if root.exists() else _nearest_existing_parent(root))
        return {
            "artifacts": {
                "complete": len(complete),
                "incomplete": len(incomplete),
                "total": len(artifacts),
            },
            "bytes": {
                "complete": sum(item.size_bytes for item in complete),
                "incomplete": sum(item.size_bytes for item in incomplete),
                "total": sum(item.size_bytes for item in artifacts),
            },
            "filesystem": {"free": capacity.free, "total": capacity.total, "used": capacity.used},
            "ok": True,
            "root": str(root),
            "root_source": source,
        }, 0
    if command == "clean":
        matching = tuple(
            item
            for item in artifacts
            if item.status == "incomplete" and time.time() - item.modified_unix_s >= args.older_than_hours * 3600.0
        )
        if matching and not args.yes:
            raise OutputCommandError(
                f"outputs clean matched {len(matching)} incomplete artifact(s); repeat with --yes to remove them"
            )
        for item in matching:
            item.path.unlink()
        return {
            "ok": True,
            "removed": len(matching),
            "removed_bytes": sum(item.size_bytes for item in matching),
            "root": str(root),
        }, 0
    raise AssertionError(command)


def _scan_outputs(root: Path) -> tuple[OutputArtifact, ...]:
    if not os.path.lexists(root):
        return ()
    metadata = root.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise OutputCommandError(f"output root must be a non-symlink directory: {root}")
    result: list[OutputArtifact] = []
    visited = 0
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        directory, depth = stack.pop()
        try:
            entries = tuple(os.scandir(directory))
        except OSError as error:
            raise OutputCommandError(f"output directory cannot be read: {directory}: {error}") from error
        for entry in entries:
            visited += 1
            if visited > _MAX_SCAN_FILES:
                raise OutputCommandError(f"output scan exceeds the {_MAX_SCAN_FILES} entry safety limit")
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                if depth < _MAX_SCAN_DEPTH:
                    stack.append((Path(entry.path), depth + 1))
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
            status = _artifact_status(entry.name)
            if status is None:
                continue
            item_stat = entry.stat(follow_symlinks=False)
            path = Path(entry.path).resolve(strict=True)
            result.append(
                OutputArtifact(
                    path=path,
                    relative_path=path.relative_to(root).as_posix(),
                    status=status,
                    size_bytes=item_stat.st_size,
                    modified_unix_s=item_stat.st_mtime,
                )
            )
    return tuple(result)


def _artifact_status(name: str) -> str | None:
    if name.endswith(".fsr"):
        return "complete"
    if name.endswith(".incomplete"):
        return "incomplete"
    return None


def _sort_artifacts(artifacts: tuple[OutputArtifact, ...], mode: str) -> tuple[OutputArtifact, ...]:
    if mode == "newest":
        return tuple(sorted(artifacts, key=lambda item: (-item.modified_unix_s, item.relative_path)))
    if mode == "oldest":
        return tuple(sorted(artifacts, key=lambda item: (item.modified_unix_s, item.relative_path)))
    if mode == "size":
        return tuple(sorted(artifacts, key=lambda item: (-item.size_bytes, item.relative_path)))
    return tuple(sorted(artifacts, key=lambda item: item.relative_path))


def _resolve_target(root: Path, raw: str, *, allow_incomplete: bool = False) -> Path:
    if not raw or "\x00" in raw:
        raise OutputCommandError("output target must be a non-empty path")
    candidate = Path(raw).expanduser()
    relative_input = not candidate.is_absolute()
    if relative_input:
        candidate = root / candidate
    candidate = Path(os.path.abspath(candidate))
    if relative_input and (
        not candidate.is_relative_to(root) or not candidate.parent.resolve(strict=False).is_relative_to(root)
    ):
        raise OutputCommandError("relative output target must remain under the selected output root")
    if not os.path.lexists(candidate):
        matches = tuple(item.path for item in _scan_outputs(root) if item.path.name == raw)
        if len(matches) == 1:
            candidate = matches[0]
        elif len(matches) > 1:
            raise OutputCommandError(f"output target is ambiguous under {root}: {raw}")
        else:
            raise OutputCommandError(f"output artifact does not exist: {candidate}")
    metadata = candidate.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise OutputCommandError(f"output target must be a regular non-symlink file: {candidate}")
    status = _artifact_status(candidate.name)
    if status != "complete" and not (allow_incomplete and status == "incomplete"):
        raise OutputCommandError(f"output target is not a supported FSR artifact: {candidate}")
    return candidate.resolve(strict=True)


def _inspect_fsr(path: Path, *, gap_limit: int) -> dict[str, Any]:
    document_type = _viewer_document_type()
    with document_type.open(path) as document:
        result = document.inspect(gap_detail_limit=gap_limit)
    if not isinstance(result, dict):
        raise OutputCommandError("FSR Viewer returned an invalid inspection result")
    return result


def _verify_artifact(path: Path) -> dict[str, object]:
    if _artifact_status(path.name) != "complete":
        return {"ok": False, "reason": "incomplete"}
    try:
        summary = _inspect_fsr(path, gap_limit=0)
    except Exception as error:
        return {"error": str(error)[:1024], "ok": False}
    integrity = summary.get("integrity", {})
    return {"completion": integrity.get("completion"), "ok": True}


def _viewer_document_type():
    try:
        from fastsim_fsr_viewer.document import FSRDocument
    except ImportError as error:
        raise OutputCommandError(
            "FSR inspection requires the optional FastSim FSR Viewer; install fastsim-fsr-viewer"
        ) from error
    return FSRDocument


def _open_viewer(path: Path, args: argparse.Namespace, settings: UserSettings) -> int:
    try:
        from fastsim_fsr_viewer.cli import main as viewer_main
    except ImportError as error:
        raise OutputCommandError(
            "opening an FSR requires the optional FastSim FSR Viewer; install fastsim-fsr-viewer"
        ) from error
    arguments = ["serve", str(path), "--host", args.host, "--port", str(args.port)]
    if args.no_browser:
        arguments.append("--no-browser")
    if args.rebuild_cache:
        arguments.append("--rebuild-cache")
    if args.no_prepare_cache:
        arguments.append("--no-prepare-cache")
    cache = args.cache_dir
    if cache is None:
        cache = effective_setting(settings, "viewer.cache_root").value
    if cache is not None:
        arguments.extend(("--cache-dir", str(cache)))
    workers = args.workers or _max_workers(settings)
    arguments.extend(("--cache-workers", str(min(workers, 32))))
    limit = args.cache_limit_gb
    if limit is None:
        limit = effective_setting(settings, "viewer.cache_limit_gb").value
    if limit is not None:
        arguments.extend(("--cache-max-bytes", str(round(float(limit) * (1 << 30)))))
    return int(viewer_main(arguments))


def _max_workers(settings: UserSettings) -> int:
    resolved = effective_setting(settings, "compute.max_workers")
    if type(resolved.value) is int:
        return resolved.value
    return min(32, max(1, os.cpu_count() or 1))


def _nearest_existing_parent(path: Path) -> Path:
    candidate = path
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return candidate


def _bounded_limit(value: str) -> int:
    parsed = int(value)
    if not 1 <= parsed <= 10_000:
        raise argparse.ArgumentTypeError("value must be in [1,10000]")
    return parsed


def _non_negative_integer(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("value must be non-negative")
    return parsed


def _non_negative_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0.0:
        raise argparse.ArgumentTypeError("value must be finite and non-negative")
    return parsed


def _port(value: str) -> int:
    parsed = int(value)
    if not 0 <= parsed <= 65535:
        raise argparse.ArgumentTypeError("port must be in [0,65535]")
    return parsed


def _worker_count(value: str) -> int:
    parsed = int(value)
    if not 1 <= parsed <= 256:
        raise argparse.ArgumentTypeError("worker count must be in [1,256]")
    return parsed


def _positive_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0.0:
        raise argparse.ArgumentTypeError("value must be finite and positive")
    return parsed


def _json(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit stable JSON")


__all__ = ("OutputCommandError", "add_outputs_parser", "output_root", "run_outputs")
