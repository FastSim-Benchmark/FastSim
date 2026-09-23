"""FastSim command-line interface over the public compiler API."""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import platform
import sys
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

from fastsim.config.codecs import dump_config, load_config_file, write_config_file
from fastsim.config.project import load_project
from fastsim.config.user_settings import (
    UserSettings,
    UserSettingsError,
    effective_setting,
    load_user_settings,
    parse_registry_source,
)
from fastsim.diagnostics import ConfigCompileError, Diagnostic
from fastsim.plan import ExecutionPlan, FrozenDict, PlanLookupError, PlanWriteError, thaw
from fastsim.plan.documents import TextDocumentError, ensure_bounded_utf8_document
from fastsim.plan.immutable import _safe_type_name
from fastsim.plugins import InstalledPluginRegistry, PluginBinding, PluginContractError

from ._version import __version__
from .api import ApplicationState, RunOutputPolicy, open_plan
from .cli_outputs import OutputCommandError, add_outputs_parser, output_root, run_outputs
from .cli_server import add_server_parser, run_server
from .cli_settings import add_settings_parser, run_settings


def _doctor_payload() -> dict[str, Any]:
    return {
        "backend_integration": "unverified",
        "legacy_compatibility": False,
        "package_file": str(Path(__file__).resolve()),
        "product": "FastSim",
        "python": platform.python_version(),
        "repository_generation": "clean",
        "version": __version__,
    }


def _results_prefix(value: str) -> str:
    normalized = value.rstrip("/")
    if (
        len(value) > 1024
        or value.startswith("/")
        or any(c in value for c in "\\:%?#")
        or any(ord(c) <= 32 or ord(c) == 127 for c in value)
        or (normalized and any(not part or part.startswith(".") for part in normalized.split("/")))
    ):
        raise argparse.ArgumentTypeError("results prefix must be a relative directory without traversal or URI syntax")
    return normalized


def _add_context_options(parser: argparse.ArgumentParser, *, backend: bool = True) -> None:
    parser.add_argument("--project", type=Path, help="Explicit .fastsim/project.yaml")
    parser.add_argument("--registry", action="append", default=[], type=Path, help="Additional registry index")
    network = parser.add_mutually_exclusive_group()
    network.add_argument("--offline", action="store_true", help="Forbid remote downloads")
    network.add_argument("--online", action="store_true", help="Allow remote downloads for this command")
    parser.add_argument("--cache-root", type=Path, help="Override the deployment cache root")
    parser.add_argument("--network-timeout", type=_positive_finite_float, help="Override network timeout in seconds")
    if backend:
        parser.add_argument("--backend", help="Override the Run backend for this compilation")
        parser.add_argument(
            "--launch-profile",
            choices=("visible", "headless", "headless-physics"),
            help="Override the Run launch profile for this compilation",
        )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit stable JSON")


def _run_source(value: str) -> Path | str:
    # Path would normalize asset:// to asset:/ before the data client sees it.
    return value if value.startswith("asset:") else Path(value)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fastsim")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command")
    doctor = commands.add_parser("doctor", help="Inspect this FastSim installation")
    doctor.add_argument("--json", action="store_true", dest="as_json")

    config = commands.add_parser("config", help="Compile and inspect FastSim Run configuration")
    config_commands = config.add_subparsers(dest="config_command", required=True)

    validate = config_commands.add_parser("validate", help="Validate and resolve a Run")
    validate.add_argument("run", type=Path)
    _add_context_options(validate)

    expand = config_commands.add_parser("expand", help="Print canonical effective configuration")
    expand.add_argument("run", type=Path)
    _add_context_options(expand)

    materialize = config_commands.add_parser(
        "materialize",
        help="Write runnable authoring with an inline Scenario",
    )
    materialize.add_argument("run", type=Path)
    materialize.add_argument("--output", type=Path, required=True)
    _add_context_options(materialize)

    explain = config_commands.add_parser("explain", help="Explain the origin of one effective field")
    explain.add_argument("run", type=Path)
    explain.add_argument("path")
    _add_context_options(explain)

    diff = config_commands.add_parser("diff", help="Compare two canonical effective configurations")
    diff.add_argument("before", type=Path)
    diff.add_argument("after", type=Path)
    _add_context_options(diff)

    lock = config_commands.add_parser("lock", help="Write a content-addressed Run lock")
    lock.add_argument("run", type=Path)
    lock.add_argument("--output", type=Path)
    _add_context_options(lock)

    verify = config_commands.add_parser("verify-lock", help="Verify lock and resource integrity")
    verify.add_argument("lock", type=Path)
    _add_context_options(verify, backend=False)

    convert = config_commands.add_parser("convert", help="Convert portable authoring YAML, JSON, or TOML")
    convert.add_argument("input", type=Path)
    convert.add_argument("--to", choices=("yaml", "json", "toml"), required=True)
    convert.add_argument("--output", type=Path)

    plugins = commands.add_parser("plugins", help="Inspect the plugins selected by a Run")
    plugin_commands = plugins.add_subparsers(dest="plugins_command", required=True)

    plugin_list = plugin_commands.add_parser("list", help="List locked plugin metadata without importing code")
    plugin_list.add_argument("run", type=Path)
    _add_context_options(plugin_list)

    plugin_inspect = plugin_commands.add_parser(
        "inspect",
        help="Inspect one compiled plugin instance without importing code",
    )
    plugin_inspect.add_argument("run", type=Path)
    plugin_inspect.add_argument("instance")
    _add_context_options(plugin_inspect)

    plugin_diagnose = plugin_commands.add_parser(
        "diagnose",
        help="Explicitly load and verify only the factories selected by a Run",
    )
    plugin_diagnose.add_argument("run", type=Path)
    _add_context_options(plugin_diagnose)

    run = commands.add_parser("run", help="Compile and run one FastSim application")
    run.add_argument("run", type=_run_source, help="Local Run YAML or asset:// path in the selected asset library")
    run.add_argument("--lock", type=Path, help="Verify and use this content-addressed Run lock")
    run.add_argument(
        "--checkpoint",
        type=Path,
        help="Restore a .fsc checkpoint after Runtime prepare and before plugins start",
    )
    run.add_argument(
        "--duration",
        type=_non_negative_finite_float,
        help="Stop cleanly after this many wall-clock seconds; omit to run until interrupted",
    )
    run.add_argument(
        "--timeout",
        type=_positive_finite_float,
        default=30.0,
        help="Lifecycle operation timeout in seconds (default: 30)",
    )
    run.add_argument(
        "--progress",
        action="store_true",
        help="Stream run state and simulation progress to stderr while the Run is active",
    )
    run.add_argument(
        "--backend-output",
        choices=("inherit", "quiet"),
        default="inherit",
        help="Backend output policy (default: inherit; quiet suppresses Isaac Lab stdout during the run)",
    )
    run.add_argument(
        "--output-root",
        type=Path,
        help="Trusted recording output directory (default: ./outputs when a plugin requests run.output)",
    )
    run.add_argument("--data-service", help="Data service address; uses its default assets and recording destination")
    run.add_argument("--model-service", action="append", default=[], metavar="[NAME=]URL", help="Bind a model plugin instance to a service; repeat for multiple models; overrides YAML endpoint")
    run.add_argument("--model-token-env", action="append", default=[], metavar="[NAME=]ENV", help="Environment variable containing a bound model service token; pair with --model-service")
    run.add_argument(
        "--results-prefix",
        type=_results_prefix,
        default="",
        help="Batch subdirectory beneath results/ (or local output root); each run stays isolated",
    )
    run.add_argument("--asset-library", help="Assets library ID, or a local library path without --data-service")
    run.add_argument("--result-library", help="Direct-storage destination library for finalized recordings")
    run.add_argument("--gpus", type=_gpu_ids, help="Visible GPU IDs, for example 0 or 0,1")
    _add_context_options(run)
    add_settings_parser(commands)
    add_outputs_parser(commands)
    add_server_parser(commands)
    return parser


def _compiler(args: argparse.Namespace, start: Path, *, require_project: bool = True):
    settings = _user_settings(args)
    configured_sources = effective_setting(settings, "registries.sources").value or ()
    local_sources: list[Path] = []
    remote_sources: list[tuple[str, str]] = []
    for raw_source in configured_sources:
        uri, digest, local = parse_registry_source(str(raw_source))
        if local is not None:
            local_sources.append(local)
        else:
            assert digest is not None
            remote_sources.append((uri, digest))

    cache = getattr(args, "cache_root", None)
    if cache is None:
        cache = effective_setting(settings, "paths.cache_root").value
    timeout = getattr(args, "network_timeout", None)
    if timeout is None:
        timeout = effective_setting(settings, "network.timeout_s").value
    if getattr(args, "offline", False):
        offline: bool | None = True
    elif getattr(args, "online", False):
        offline = False
    else:
        offline = None
    if offline is None:
        configured_offline = effective_setting(settings, "network.offline").value
        offline = None if configured_offline is None else bool(configured_offline)

    bearer_tokens: dict[str, str] = {}
    token_name = effective_setting(settings, "credentials.registry_token_env").value
    if remote_sources and token_name is not None:
        token = os.environ.get(str(token_name))
        if not token:
            raise UserSettingsError(
                "REGISTRY_TOKEN_UNAVAILABLE",
                f"configured token environment variable {token_name!r} is not set",
                path="credentials.registry_token_env",
            )
        for uri, _digest in remote_sources:
            parsed = urllib.parse.urlsplit(uri)
            origin = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
            bearer_tokens[origin] = token

    context = load_project(
        start,
        project_file=getattr(args, "project", None),
        extra_indexes=(*tuple(getattr(args, "registry", ())), *local_sources),
        offline_override=offline,
        default_cache_dir=cache,
        resolver_timeout_seconds=30.0 if timeout is None else float(timeout),
        bearer_tokens_by_origin=bearer_tokens,
        require_project=require_project,
    )
    for index, (uri, digest) in enumerate(remote_sources):
        context.registry.load_index_uri(
            uri,
            sha256=digest,
            resolver=context.resolver,
            base_dir=context.root,
            provider=f"user:{index}",
        )
    return context.compiler()


def _print_payload(payload: Any, *, as_json: bool) -> None:
    if as_json:
        output = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    else:
        output = yaml.safe_dump(payload, allow_unicode=True, sort_keys=True).rstrip()
    document_failure: TextDocumentError | None = None
    try:
        output = ensure_bounded_utf8_document(output)
    except TextDocumentError as exc:
        document_failure = exc
    if document_failure is not None:
        raise ConfigCompileError(
            [Diagnostic(code=document_failure.code, message=document_failure.message, actual=document_failure.actual)]
        )
    print(output)


def _run_config(args: argparse.Namespace) -> int:
    command = args.config_command
    if command == "convert":
        parsed = load_config_file(args.input)
        if args.output is None:
            print(dump_config(parsed.data, config_format=args.to), end="")
        else:
            written = write_config_file(args.output, parsed.data, config_format=args.to)
            print(written)
        return 0
    if command == "verify-lock":
        compiler = _compiler(args, args.lock, require_project=False)
        verification = compiler.verify_lock(args.lock)
        _print_payload(verification.to_dict(), as_json=args.as_json)
        return 0 if verification.valid else 2

    start = args.before if command == "diff" else args.run
    compiler = _compiler(args, start)
    backend = getattr(args, "backend", None)
    launch_profile = getattr(args, "launch_profile", None)
    if command == "diff":
        before = compiler.compile_file(
            args.before,
            backend_override=backend,
            launch_profile_override=launch_profile,
        )
        after = compiler.compile_file(
            args.after,
            backend_override=backend,
            launch_profile_override=launch_profile,
        )
        entries = [entry.to_dict() for entry in before.diff(after)]
        _print_payload({"differences": entries, "ok": True}, as_json=args.as_json)
        return 0

    if command == "materialize":
        materialized = compiler.materialize_file(
            args.run,
            backend_override=backend,
            launch_profile_override=launch_profile,
        )
        written = write_config_file(args.output, materialized)
        _print_payload(
            {
                "ok": True,
                "output": str(written),
                "schema": materialized.get("schema"),
            },
            as_json=args.as_json,
        )
        return 0

    compiled = compiler.compile_file(
        args.run,
        backend_override=backend,
        launch_profile_override=launch_profile,
    )
    if command == "validate":
        _print_payload(
            {
                "backend": compiled.execution_plan.backend,
                "ok": True,
                "plan_digest": compiled.execution_plan.digest,
                "source": compiled.source,
            },
            as_json=args.as_json,
        )
    elif command == "expand":
        payload = thaw(compiled.effective)
        _print_payload(payload, as_json=args.as_json)
    elif command == "explain":
        try:
            payload = compiled.explain(args.path).to_dict()
        except PlanLookupError as exc:
            raise ConfigCompileError([Diagnostic(code=exc.code, message=exc.message, path=exc.path)]) from exc
        except (KeyError, IndexError) as exc:
            raise ConfigCompileError(
                [Diagnostic(code="EXPLAIN_PATH_NOT_FOUND", message="effective path does not exist", path=args.path)]
            ) from exc
        _print_payload(payload, as_json=args.as_json)
    elif command == "lock":
        output = args.output or args.run.with_suffix(".lock")
        try:
            written = compiled.write_lock(output)
        except PlanWriteError as exc:
            raise ConfigCompileError([Diagnostic(code=exc.code, message=exc.message, path=exc.path)]) from exc
        _print_payload(
            {
                "lock": str(written),
                "lock_digest": compiled.lock_dict()["lock_digest"],
                "ok": True,
                "plan_digest": compiled.execution_plan.digest,
            },
            as_json=args.as_json,
        )
    else:  # pragma: no cover - argparse prevents this branch
        raise AssertionError(command)
    return 0


def _compile_for_command(args: argparse.Namespace) -> ExecutionPlan:
    backend = getattr(args, "backend", None)
    launch_profile = getattr(args, "launch_profile", None)
    model_service = getattr(args, "model_service", None)
    model_token_env = getattr(args, "model_token_env", None)
    lock = getattr(args, "lock", None)
    if lock is not None:
        diagnostics: list[Diagnostic] = []
        if backend is not None:
            diagnostics.append(
                Diagnostic(
                    code="LOCK_BACKEND_OVERRIDE_FORBIDDEN",
                    message="--backend cannot override a locked Run",
                    path="backend",
                )
            )
        if launch_profile is not None:
            diagnostics.append(
                Diagnostic(
                    code="LOCK_LAUNCH_PROFILE_OVERRIDE_FORBIDDEN",
                    message="--launch-profile cannot override a locked Run",
                    path="runtime.launch_profile",
                )
            )
        if model_service or model_token_env:
            diagnostics.append(
                Diagnostic(
                    code="LOCK_MODEL_SERVICE_OVERRIDE_FORBIDDEN",
                    message="model service bindings cannot override a locked Run; compile an unlocked Run instead",
                    path="plugins",
                )
            )
        if diagnostics:
            raise ConfigCompileError(diagnostics)
        compiler = _compiler(args, args.run)
        return compiler.compile_locked(args.run, lock).execution_plan
    compile_options: dict[str, Any] = {}
    if model_service or model_token_env:
        from fastsim.config.model_services import parse_model_service_arguments

        try:
            compile_options["model_services"] = parse_model_service_arguments(model_service, model_token_env)
        except ValueError as error:
            raise ConfigCompileError([
                Diagnostic(code="MODEL_SERVICE_BINDING_INVALID", message=str(error), path="plugins")
            ]) from None
    compiler = _compiler(args, args.run)
    return compiler.compile_file(
        args.run,
        backend_override=backend,
        launch_profile_override=launch_profile,
        **compile_options,
    ).execution_plan


def _run_plugins(args: argparse.Namespace) -> int:
    plan = _compile_for_command(args)
    records = tuple(_plugin_record(plan, instance) for instance in sorted(plan.plugins))
    command = args.plugins_command
    if command == "list":
        payload: dict[str, Any] = {
            "ok": True,
            "plan_digest": plan.digest,
            "plugins": records,
        }
    elif command == "inspect":
        matching = tuple(record for record in records if record["instance"] == args.instance)
        if not matching:
            available = ", ".join(record["instance"] for record in records) or "<none>"
            raise PluginContractError(f"unknown compiled plugin instance {args.instance!r}; available: {available}")
        payload = {
            "ok": True,
            "plan_digest": plan.digest,
            "plugin": matching[0],
        }
    elif command == "diagnose":
        registry = InstalledPluginRegistry()
        registry.load_selected(plan)
        diagnosed: list[dict[str, Any]] = []
        for record in records:
            binding = PluginBinding.from_plan(plan, record["instance"])
            installed = registry.resolve(binding)
            diagnosed.append(
                {
                    **record,
                    "installed": {
                        "api_version": installed.api_version,
                        "distribution": installed.distribution,
                        "distribution_version": installed.distribution_version,
                        "entry_point": installed.entry_point,
                        "value": installed.entry_point_value,
                    },
                    "status": "pass",
                }
            )
        payload = {
            "ok": True,
            "plan_digest": plan.digest,
            "plugins": diagnosed,
        }
    else:  # pragma: no cover - argparse prevents this branch
        raise AssertionError(command)
    _print_payload(payload, as_json=args.as_json)
    return 0


def _plugin_record(plan: ExecutionPlan, instance: str) -> dict[str, Any]:
    binding = PluginBinding.from_plan(plan, instance)
    components = tuple(
        component
        for component in plan.components
        if component.kind == "plugin"
        and component.identity == binding.plugin_id
        and component.version == binding.plugin_version
        and component.variant == binding.variant
        and component.manifest_sha256 == binding.manifest_sha256
    )
    if len(components) != 1:
        raise PluginContractError(f"compiled plugin instance {instance!r} must join exactly one locked component")
    plugin_semantics = components[0].semantics.get("plugin")
    runtime = plugin_semantics.get("runtime") if isinstance(plugin_semantics, FrozenDict) else None
    if not isinstance(runtime, FrozenDict):
        raise PluginContractError(f"compiled plugin instance {instance!r} has no locked runtime provenance")
    return {
        "access": thaw(binding.access),
        "bindings": thaw(binding.bindings),
        "component": {
            "identity": binding.plugin_id,
            "manifest_sha256": binding.manifest_sha256,
            "variant": binding.variant,
            "version": binding.plugin_version,
        },
        "instance": binding.instance,
        "role": binding.role,
        "runtime": thaw(runtime),
        "session": thaw(binding.session),
    }


def _run_application(args: argparse.Namespace) -> int:
    reporter = _TerminalProgress(
        enabled=args.progress,
        duration=args.duration,
        backend_quiet=args.backend_output == "quiet",
    )
    if args.progress:
        reporter.message("Preparing assets and compiling configuration")
    asset_report = None
    upload_session = None
    # Keep the optional network integration entirely absent from ordinary local runs.
    bind_requested = isinstance(args.run, str) and args.run.startswith("asset:")
    bind_requested = bind_requested or any(
        getattr(args, key, None) for key in ("data_service", "asset_library", "result_library")
    )
    if not bind_requested and args.run.is_file():
        bind_requested = "asset://" in args.run.read_text(encoding="utf-8")
    if bind_requested:
        from fastsim.integrations.data_service.cli import prepare_cli

        args._asset_progress = reporter.asset_event if args.progress else None
        asset_report = prepare_cli(args)
        if args.progress and asset_report is not None:
            reporter.asset_summary(asset_report)
    if getattr(args, "result_library", None) or getattr(args, "results_prefix", ""):
        import uuid

        base = _cli_output_root(args)
        if not getattr(args, "result_library", None):
            base = base / args.results_prefix
        args.output_root = base / ("data-" + uuid.uuid4().hex)
    plan = _compile_for_command(args)
    timeout = args.timeout
    duration = args.duration
    output_policy = _cli_output_policy(args, plan)
    output_root = None if output_policy is None else str(_cli_output_root(args).resolve())
    interrupted = False
    final_state = ApplicationState.NEW
    terminal_state: ApplicationState | None = None
    failures: list[dict[str, object]] = []
    started_at = time.monotonic()
    last_progress_at = 0.0
    last_progress_state = None
    run = None
    if getattr(args, "result_library", None) and output_root is not None:
        from fastsim.integrations.data_service.cli import result_session

        upload_session = result_session(args, Path(output_root), asset_report=asset_report)
    backend_stdout = None
    backend_stdout_fd = None
    backend_stderr_fd = None
    backend_devnull_fd = None
    if args.backend_output == "quiet":
        # Isaac Lab/Kit often writes from native code, bypassing Python's
        # sys.stdout object. Redirect the underlying stdout descriptor for the
        # complete open/start/run lifetime. Restore it before the final payload
        # is printed, so FastSim's result remains visible.
        sys.stdout.flush()
        backend_stdout = sys.stdout
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
        backend_stdout_fd = os.dup(1)
        backend_stderr_fd = os.dup(2)
        backend_devnull_fd = os.open(os.devnull, os.O_WRONLY)
        os.dup2(backend_devnull_fd, 1)
        os.dup2(backend_devnull_fd, 2)
    try:
        open_options: dict[str, object] = {"timeout": timeout}
        if args.checkpoint is not None:
            open_options["checkpoint"] = args.checkpoint
        if output_policy is not None:
            open_options["output_policy"] = output_policy
        if args.progress:
            reporter.message("Opening simulator and starting plugins")
        with open_plan(plan, **open_options) as run:
            if upload_session is not None:
                upload_session.associate_run(run.run_id, plan_digest=plan.digest)
            snapshot = reporter.wait_for(
                lambda: run.start(timeout=timeout),
                "Starting simulator and plugins",
            )
            final_state = snapshot.state
            started_at = time.monotonic()
            if args.progress:
                reporter.begin(snapshot)
                last_progress_at = started_at
                last_progress_state = snapshot.state
            while final_state not in {
                ApplicationState.FAILED,
                ApplicationState.STOPPED,
                ApplicationState.CLOSED,
            }:
                if duration is not None and time.monotonic() - started_at >= duration:
                    break
                wait_seconds = 0.1
                if duration is not None:
                    wait_seconds = min(wait_seconds, max(0.0, duration - (time.monotonic() - started_at)))
                if wait_seconds > 0.0:
                    time.sleep(wait_seconds)
                snapshot = run.snapshot()
                final_state = snapshot.state
                if args.progress:
                    now = time.monotonic()
                    if (
                        snapshot.state is not last_progress_state
                        or now - last_progress_at >= 1.0
                    ):
                        reporter.update(snapshot)
                        last_progress_at = now
                        last_progress_state = snapshot.state
            failures = _run_failure_details(snapshot)
    except KeyboardInterrupt:
        interrupted = True
    finally:
        if backend_stdout is not None:
            sys.stdout.close()
            sys.stdout = backend_stdout
        if backend_stdout_fd is not None:
            os.dup2(backend_stdout_fd, 1)
            os.close(backend_stdout_fd)
        if backend_stderr_fd is not None:
            os.dup2(backend_stderr_fd, 2)
            os.close(backend_stderr_fd)
        if backend_devnull_fd is not None:
            os.close(backend_devnull_fd)
        if output_policy is not None:
            output_policy.close()
        if upload_session is not None:
            upload_session.finish(wait_seconds=30)
    if run is not None:
        terminal_snapshot = run.snapshot()
        terminal_state = terminal_snapshot.state
        for failure in _run_failure_details(terminal_snapshot):
            if failure not in failures:
                failures.append(failure)
        if args.progress:
            reporter.finish(terminal_snapshot)
    payload = {
        "elapsed_wall_seconds": max(0.0, time.monotonic() - started_at),
        "interrupted": interrupted,
        "ok": not interrupted and final_state is not ApplicationState.FAILED,
        "output_root": output_root,
        "plan_digest": plan.digest,
        "state": final_state.value,
        "terminal_state": None if terminal_state is None else terminal_state.value,
    }
    if failures:
        payload["failures"] = failures
    if asset_report is not None:
        payload["assets"] = asset_report
    if upload_session is not None:
        payload["result_upload"] = upload_session.status()
        if payload["result_upload"]["state"] != "complete":
            payload["ok"] = False
    if args.progress and not args.as_json:
        _print_run_result(payload)
    else:
        _print_payload(payload, as_json=args.as_json)
    if interrupted:
        return 130
    return 3 if not payload["ok"] else 0


def _run_failure_details(snapshot) -> list[dict[str, object]]:
    """Preserve public failure facts across cleanup without dumping private bindings."""

    failures = [
        {"source": "application", "operation": failure.operation,
         "error_type": failure.error_type, "message": failure.message, "fatal": failure.fatal}
        for failure in getattr(snapshot, "failures", ())
    ]
    plugins = getattr(snapshot, "plugins", None)
    if plugins is not None:
        failures.extend(
            {"source": "plugin", "instance": failure.instance, "phase": failure.phase.value,
             "error_type": failure.error_type, "message": failure.message, "fatal": failure.fatal}
            for failure in plugins.failures
        )
    return failures


class _TerminalProgress:
    """Rich terminal reporting kept entirely on stderr and optional."""

    def __init__(self, *, enabled: bool, duration: float | None, backend_quiet: bool = False) -> None:
        self.enabled = enabled
        self.duration = duration
        self._backend_quiet = backend_quiet
        self.console = None
        self._last_line_at = 0.0
        self._last_state = None
        self._last_snapshot = None
        self._asset_started = None
        self._asset_bytes = 0
        self._started_at = time.monotonic()
        self._last_plugins_signature = None
        if enabled:
            try:
                from rich.console import Console
            except ImportError:
                return
            if backend_quiet:
                self.console = Console(
                    file=os.fdopen(os.dup(2), "w", buffering=1, encoding="utf-8"),
                    soft_wrap=True,
                    force_terminal=sys.stderr.isatty(),
                )
            else:
                self.console = Console(stderr=True, soft_wrap=True)

    def message(self, text: str) -> None:
        if not self.enabled:
            return
        elapsed = time.monotonic() - self._started_at
        formatted = f"[+{elapsed:.1f}s] {text}"
        if self.console is None:
            print(f"[fastsim] {formatted}", file=sys.stderr, flush=True)
        else:
            self.console.print(f"[bold cyan]FastSim[/bold cyan] [dim]+{elapsed:.1f}s[/dim] {text}")

    def asset_event(self, event: dict) -> None:
        if not self.enabled:
            return
        kind = event.get("event")
        if kind == "resolved":
            self._asset_started = time.monotonic()
            self._asset_bytes = 0
            size = _format_bytes(event.get("bytes", 0))
            source = "cache snapshot" if event.get("cached_snapshot") else "remote snapshot"
            self.message(f"Assets resolved from {source}: {event.get('files', 0)} files, {size}")
        elif kind == "cache":
            self.message(
                f"Asset cache checked: {event.get('cached_files', 0)} hit, "
                f"{event.get('pending_files', 0)} to fetch"
            )
        elif kind == "downloaded":
            self._asset_bytes += int(event.get("bytes", 0) or 0)
            elapsed = max(0.001, time.monotonic() - (self._asset_started or time.monotonic()))
            rate = _format_bytes(self._asset_bytes / elapsed) + "/s"
            self.message(
                f"Asset fetched: {event.get('path', '')} ({_format_bytes(event.get('bytes', 0))}) "
                f"total={_format_bytes(self._asset_bytes)} rate={rate}"
            )

    def asset_summary(self, report: dict) -> None:
        if not self.enabled or self.console is None:
            return
        from rich.table import Table
        from rich.panel import Panel

        table = Table(show_header=False, box=None, pad_edge=False)
        table.add_column("Field", style="cyan", no_wrap=True)
        table.add_column("Value")
        table.add_row("Source", "remote data service" if report.get("version") else "local asset library")
        table.add_row("Library", str(report.get("library_id") or "local"))
        if report.get("version"):
            table.add_row("Snapshot", str(report["version"]))
        table.add_row("Cache hits", str(report.get("cached_files", 0)))
        table.add_row("Downloaded", _format_bytes(report.get("downloaded_bytes", 0)))
        seconds = float(report.get("download_seconds", 0) or 0)
        rate = _format_bytes(float(report.get("downloaded_bytes", 0) or 0) / seconds) + "/s" if seconds else "n/a"
        table.add_row("Download time / rate", f"{seconds:.2f} s / {rate}")
        table.add_row("Asset preparation", f"{float(report.get('prepare_seconds', 0) or 0):.2f} s")
        self.console.print(Panel(table, title="Assets", border_style="blue", expand=False))

    def wait_for(self, operation, label: str):
        if not self.enabled or self.console is None:
            return operation()
        result = []
        error = []

        def worker() -> None:
            try:
                result.append(operation())
            except BaseException as exc:
                error.append(exc)

        thread = threading.Thread(target=worker, name="fastsim-cli-operation", daemon=True)
        started = time.monotonic()
        if self.console.is_terminal and self._backend_quiet:
            with self.console.status(
                f"[bold yellow]{label}[/bold yellow] 0.0s", spinner="dots", refresh_per_second=10
            ) as status:
                thread.start()
                while thread.is_alive():
                    status.update(
                        f"[bold yellow]{label}[/bold yellow] "
                        f"[cyan]{time.monotonic() - started:.1f}s[/cyan]"
                    )
                    thread.join(0.1)
        elif self.console.is_terminal:
            from fastsim._terminal_live import terminal_status

            with terminal_status(self.console, label) as status:
                thread.start()
                while thread.is_alive():
                    status.update(f"{label}  [cyan]{time.monotonic() - started:.1f}s[/cyan]")
                    thread.join(0.1)
        else:
            thread.start()
            self.message(f"{label} (waiting)")
            last_report = started
            while thread.is_alive():
                now = time.monotonic()
                if now - last_report >= 5:
                    self.message(f"{label} {now - started:.1f}s")
                    last_report = now
                thread.join(0.2)
        if error:
            raise error[0]
        return result[0]

    def begin(self, snapshot) -> None:
        if not self.enabled:
            return
        if self.console is None:
            _print_run_progress(snapshot)
            return
        self.message("Run started")
        self.update(snapshot)

    def update(self, snapshot) -> None:
        if not self.enabled:
            return
        now = time.monotonic()
        plugins = snapshot.plugins
        plugin_signature = None if plugins is None else tuple(
            (p.instance, p.state.value, p.active_task_count, p.failure.message if p.failure else "")
            for p in plugins.instances
        )
        plugin_changed = plugin_signature != self._last_plugins_signature
        if snapshot.state == self._last_state and now - self._last_line_at < 30 and not plugin_changed:
            return
        self._last_state = snapshot.state
        self._last_line_at = now
        self._last_snapshot = snapshot
        runtime = snapshot.runtime
        if self.console is None:
            _print_run_progress(snapshot)
            return
        description = f"{snapshot.state.value}  sim={runtime.sim_time_seconds:.3f}s  tick={runtime.tick}"
        wall = max(0.0, now - self._started_at)
        self.message(f"{description}  wall={wall:.1f}s")
        if plugins is not None and plugin_changed:
            self._last_plugins_signature = plugin_signature
            rows = _plugin_activity_rows(plugins)
            if rows:
                from rich.box import SIMPLE_HEAD
                from rich.table import Table

                table = Table(
                    title="Plugin runtime activity | background tasks",
                    box=SIMPLE_HEAD,
                    pad_edge=False,
                    header_style="bold cyan",
                )
                table.add_column("Plugin", no_wrap=True)
                table.add_column("Purpose", overflow="fold")
                table.add_column("Lifecycle", no_wrap=True)
                table.add_column("Runtime tasks", justify="right")
                table.add_column("Status", overflow="fold")
                for instance, detail in rows:
                    state = instance.state.value
                    state_style = {
                        "failed": "bold red",
                        "degraded": "yellow",
                        "started": "green",
                        "running": "green",
                    }.get(state, "")
                    table.add_row(
                        instance.instance,
                        _plugin_purpose(instance),
                        f"[{state_style}]{state}[/{state_style}]" if state_style else state,
                        f"{instance.active_task_count} runtime task"
                        + ("" if instance.active_task_count == 1 else "s"),
                        f"error: {detail}" if detail else "working" if instance.active_task_count else "ready",
                    )
                self.console.print(table)

    def finish(self, snapshot) -> None:
        if not self.enabled:
            return
        self.update(snapshot)
        if self.console is not None:
            from rich.table import Table
            from rich.text import Text

            table = Table(title="FastSim run summary", show_header=False)
            table.add_column("Field", style="cyan")
            table.add_column("Value")
            table.add_row("State", snapshot.state.value)
            table.add_row("Simulation time", f"{snapshot.runtime.sim_time_seconds:.3f} s")
            table.add_row("Ticks", str(snapshot.runtime.tick))
            for failure in snapshot.failures:
                table.add_row("Failure", Text(f"{failure.error_type}: {failure.message}", style="red"))
            self.console.print(table)


def _print_run_progress(snapshot) -> None:
    runtime = snapshot.runtime
    line = f"[fastsim] state={snapshot.state.value} sim_time={runtime.sim_time_seconds:.3f}s tick={runtime.tick}"
    if snapshot.failures:
        failure = snapshot.failures[-1]
        line += f" failure={failure.error_type}: {failure.message}"
    print(line, file=sys.stderr, flush=True)


def _plugin_activity_rows(plugins) -> list[tuple[object, str]]:
    """Return only plugin rows that carry live work or actionable information."""

    rows = []
    for instance in plugins.instances:
        detail = instance.failure.message.strip() if instance.failure and instance.failure.message else ""
        state = instance.state.value
        if state in {"closed", "stopped"} and instance.active_task_count == 0 and not detail:
            continue
        rows.append((instance, detail))
    return rows


def _plugin_purpose(instance: object) -> str:
    """Give first-party plugin names an operator-facing description."""

    name = str(getattr(instance, "instance", "")).lower()
    purposes = (
        ("mission-evaluation", "evaluating mission results"),
        ("mission", "executing tasks and motions"),
        ("record", "recording simulation output"),
        ("replay", "replaying recorded data"),
        ("model", "serving model operations"),
        ("server", "serving control requests"),
    )
    for key, purpose in purposes:
        if key in name:
            return purpose
    role = getattr(instance, "role", None)
    return f"{role} plugin" if role else "plugin work"


def _format_bytes(value: object) -> str:
    size = float(value or 0)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.1f} {unit}"
        size /= 1024


def _print_run_result(payload: dict) -> None:
    from rich.console import Console, Group
    from rich.panel import Panel
    from rich.table import Table

    console = Console()
    upload = payload.get("result_upload") or {}
    upload_state = str(upload.get("state", ""))
    simulation_state = str(payload.get("state", "unknown"))
    interrupted = bool(payload.get("interrupted"))
    simulation_failed = interrupted or simulation_state == "failed"
    if simulation_failed:
        overall = "simulation failed" if not interrupted else "interrupted"
        title = "FastSim run failed"
        border_style = "red"
    elif upload and upload_state != "complete":
        overall = f"simulation finished; upload {upload_state or 'pending'}"
        title = "FastSim run finished | upload pending"
        border_style = "yellow"
    else:
        overall = "simulation finished"
        title = "FastSim run complete"
        border_style = "green"
    if simulation_failed:
        simulation = "failed"
    elif simulation_state in {"stopped", "closed"}:
        simulation = "stopped normally"
    else:
        simulation = simulation_state

    summary = Table(show_header=False, box=None, pad_edge=False)
    summary.add_column("Field", style="cyan", no_wrap=True)
    summary.add_column("Value")
    summary.add_row("Overall", overall)
    summary.add_row("Simulation", simulation)
    for key, label in (
        ("terminal_state", "Terminal"),
        ("elapsed_wall_seconds", "Wall time"),
        ("output_root", "Output"),
    ):
        value = payload.get(key)
        if key == "elapsed_wall_seconds" and value is not None:
            value = f"{float(value):.1f} s"
        summary.add_row(label, str(value))
    runtime = Table(show_header=False, box=None, pad_edge=False)
    runtime.add_column("Field", style="cyan", no_wrap=True)
    runtime.add_column("Value")
    runtime.add_row("Plan", str(payload.get("plan_digest")))
    assets = payload.get("assets")
    if assets:
        runtime.add_row(
            "Assets",
            f"{assets.get('cached_files', 0)} cache hits, "
            f"{_format_bytes(assets.get('downloaded_bytes', 0))} downloaded",
        )
    if upload:
        upload_label = upload_state or "unknown"
        if upload_state == "watching":
            upload_label = "watching | data service has not confirmed completion"
        elif upload_state != "complete":
            upload_label = f"{upload_label} | incomplete"
        runtime.add_row("Result upload", upload_label)
    console.print(Panel(Group(summary, runtime), title=title, border_style=border_style, expand=False))


def _cli_output_policy(args: argparse.Namespace, plan: ExecutionPlan) -> RunOutputPolicy | None:
    """Create the local CLI deployment policy only when the Plan requests output."""

    if not _plan_requests_run_output(plan):
        return None
    root = _cli_output_root(args)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return RunOutputPolicy(root, preserve_incomplete=True)


def _cli_output_root(args: argparse.Namespace) -> Path:
    root, _source = output_root(args, _user_settings(args))
    return root


def _plan_requests_run_output(plan: ExecutionPlan) -> bool:
    for plugin in plan.plugins.values():
        requirements = plugin.get("requirements")
        if isinstance(requirements, FrozenDict) and "run.output" in requirements.get("services", ()):
            return True
    return False


def _non_negative_finite_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise argparse.ArgumentTypeError("value must be finite and non-negative")
    return result


def _positive_finite_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result) or result <= 0.0:
        raise argparse.ArgumentTypeError("value must be finite and positive")
    return result


def _gpu_ids(value: str) -> tuple[int, ...]:
    try:
        values = tuple(int(item) for item in value.split(","))
    except ValueError as error:
        raise argparse.ArgumentTypeError("GPU IDs must be comma-separated non-negative integers") from error
    if not values or len(set(values)) != len(values) or any(item < 0 or item > 4095 for item in values):
        raise argparse.ArgumentTypeError("GPU IDs must be unique integers in [0,4095]")
    return values


def _user_settings(args: argparse.Namespace) -> UserSettings:
    selected = getattr(args, "_user_settings", None)
    if isinstance(selected, UserSettings):
        return selected
    selected = load_user_settings()
    args._user_settings = selected
    return selected


def _prepare_operator_environment(args: argparse.Namespace, settings: UserSettings) -> None:
    """Apply only explicitly configured deployment preferences before runtime imports."""

    log_level = effective_setting(settings, "cli.log_level").value
    if log_level is not None:
        logging.basicConfig(level=getattr(logging, str(log_level).upper()))
    language = effective_setting(settings, "cli.language").value
    if language is not None:
        os.environ.setdefault("LANGUAGE", str(language))
    temporary = effective_setting(settings, "paths.temp_root").value
    if temporary is not None:
        temporary_path = Path(str(temporary))
        temporary_path.mkdir(mode=0o700, parents=True, exist_ok=True)
        tempfile.tempdir = str(temporary_path)
    color = effective_setting(settings, "cli.color").value
    if color == "never":
        os.environ.setdefault("NO_COLOR", "1")
    elif color == "always":
        os.environ.setdefault("FORCE_COLOR", "1")
    if args.command == "run":
        selected_gpus = getattr(args, "gpus", None)
        if selected_gpus is None and "CUDA_VISIBLE_DEVICES" not in os.environ:
            selected_gpus = effective_setting(settings, "compute.gpu_ids").value
        if selected_gpus is not None:
            os.environ["CUDA_VISIBLE_DEVICES"] = ",".join(str(item) for item in selected_gpus)


def _portable_cli_error(error: Exception) -> dict[str, object]:
    actual_type = type(error)
    error_type = _safe_type_name(actual_type)
    for known_type, known_name in (
        (PluginContractError, "PluginContractError"),
        (PlanLookupError, "PlanLookupError"),
        (PlanWriteError, "PlanWriteError"),
        (UserSettingsError, "UserSettingsError"),
        (OutputCommandError, "OutputCommandError"),
    ):
        if actual_type is known_type:
            error_type = known_name
            break
    try:
        message = str.__str__(str(error))
    except BaseException:
        message = "<unprintable exception>"
    return {
        "error_type": error_type[:128],
        "message": message[:4096],
        "ok": False,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return a process exit code."""

    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "settings":
            payload, code = run_settings(args)
            if args.settings_command != "path":
                selected_settings = load_user_settings(args.file)
                if effective_setting(selected_settings, "cli.output_format").value == "json":
                    args.as_json = True
            _print_payload(payload, as_json=args.as_json)
            return code
        settings = _user_settings(args)
        configured_format = effective_setting(settings, "cli.output_format").value
        if configured_format == "json":
            args.as_json = True
        _prepare_operator_environment(args, settings)
        if args.command == "doctor":
            payload = _doctor_payload()
            payload["settings_file"] = str(settings.path)
            payload["settings_present"] = settings.exists
            if args.as_json:
                print(json.dumps(payload, sort_keys=True))
            else:
                for key, value in sorted(payload.items()):
                    print(f"{key}: {value}")
            return 0
        if args.command == "config":
            return _run_config(args)
        if args.command == "plugins":
            return _run_plugins(args)
        if args.command == "run":
            return _run_application(args)
        if args.command == "outputs":
            payload, code = run_outputs(args, settings)
            if payload is not None:
                _print_payload(payload, as_json=args.as_json)
            return code
        if args.command == "server":
            payload, code = run_server(args, settings)
            _print_payload(payload, as_json=args.as_json)
            return code
        parser.print_help()
        return 0
    except ConfigCompileError as exc:
        if getattr(args, "as_json", False):
            print(json.dumps(exc.to_dict(), ensure_ascii=False, sort_keys=True))
        else:
            print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        payload = _portable_cli_error(exc)
        if getattr(args, "as_json", False):
            print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        else:
            if args.command == "run":
                try:
                    from fastsim._terminal_error import render_error
                    render_error(payload)
                except ImportError:
                    print(f"{payload['error_type']}: {payload['message']}", file=sys.stderr)
            else:
                print(f"{payload['error_type']}: {payload['message']}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
