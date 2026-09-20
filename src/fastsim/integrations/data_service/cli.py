"""Adapters called by FastSim's standard CLI; no simulator lifecycle duplication."""

from pathlib import Path

from .client import AssetsError, asset_run_reference, bind_assets, create_run_binding, normalize_results_prefix
from .outputs import ResultUploadSession


def prepare_cli(args):
    if getattr(args, "lock", None) is not None:
        raise AssetsError("Asset binding must be compiled before creating a Run lock; a local lock cannot be rebound")
    if getattr(args, "result_library", None) and not getattr(args, "data_service", None):
        raise AssetsError("A result library requires --data-service")
    reference = asset_run_reference(args.run)
    if reference is not None and not any(
        getattr(args, key, None) for key in ("data_service", "asset_library", "project")
    ):
        raise AssetsError("An asset:// Run requires --data-service or an explicit local asset library")
    prefix = normalize_results_prefix(getattr(args, "results_prefix", "") or "")
    binding = None
    if getattr(args, "data_service", None):
        binding = create_run_binding(
            args.data_service,
            asset_library=getattr(args, "asset_library", None),
            result_library=getattr(args, "result_library", None),
            results_prefix=prefix,
        )
        args._data_binding = binding
        args.data_service = binding["service_url"]
        args.asset_library = binding["asset_library"]
        args.result_library = binding["result_library"]
    run_path, project_file, report = bind_assets(
        args.run,
        service_url=getattr(args, "data_service", None),
        asset_library=getattr(args, "asset_library", None),
        project_file=getattr(args, "project", None),
        token=binding["job_token"] if binding else None,
        progress=getattr(args, "_asset_progress", None),
    )
    args.run = run_path
    args.project = project_file
    return report


def result_session(args, output_root: Path, *, asset_report=None):
    if not getattr(args, "result_library", None):
        return None
    binding = getattr(args, "_data_binding", None)
    options = {}
    if binding:
        options = {
            "run_id": binding["job_id"],
            "token": binding["job_token"],
            "results_prefix": binding["results_prefix"],
            "write_prefix": binding["write_prefix"],
        }
    elif getattr(args, "results_prefix", None):
        options["results_prefix"] = args.results_prefix
    return ResultUploadSession(
        args.data_service, args.result_library, output_root, asset_report=asset_report, **options
    )
