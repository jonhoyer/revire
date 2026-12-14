"""
End-to-end execution pipeline and CLI entrypoint for `revit-da-runner`.
"""
import argparse
import json
import os
import sys
import uuid

from revit_wire import RemoteRevitError, normalize_dependency_list, resolve_da_script
from revit_wire.packaging import split_bare_comma_shorthand

from . import __version__
from .acc import (
    is_cloud_model_input,
    resolve_acc_storage_urn,
    resolve_cloud_model,
    resolve_extra_files,
)
from .auth import (
    TOKEN_CACHE_OBJECT_KEY,
    configure_credentials,
    get_3legged_token,
    get_access_token,
    resolve_aps_credentials,
)
from .da import cancel_workitem, ensure_da_infrastructure, run_workitem
from .oss import (
    download_bytes_from_oss,
    download_from_oss,
    ensure_dependencies_layer,
    ensure_oss_file_cached,
    ensure_oss_script_cached,
    get_signed_s3_download_url,
    get_state_bucket_key,
)


def _get_downloads_dir():
    dl = os.path.join(os.path.expanduser("~"), "Downloads")
    return dl if os.path.isdir(dl) else os.getcwd()


def resolve_output_model_path(output_path=None, run_dir=None):
    """Resolve the local destination path for a downloaded `.rvt` model."""
    base_dir = run_dir or _get_downloads_dir()
    if not output_path:
        return os.path.join(base_dir, "output_model.rvt")
    expanded = os.path.expanduser(str(output_path).strip())
    if os.path.isdir(expanded):
        return os.path.abspath(os.path.join(expanded, "output_model.rvt"))
    if not os.path.dirname(expanded):
        return os.path.join(_get_downloads_dir(), expanded)
    return os.path.abspath(expanded)


def resolve_script(
    script_or_path,
    return_deps=False,
    github_token=None,
    cli_args=None,
    force_cache=False,
):
    """
    Resolve `script_or_path` (GitHub URL, local directory, local `.py` file, or inline code)
    into `(script_bytes, label[, discovered_deps])`.
    """
    script_bytes, deps = resolve_da_script(
        script_or_path,
        cli_args=cli_args,
        github_token=github_token,
        force_cache=force_cache,
    )
    label = (
        script_or_path.strip()
        if isinstance(script_or_path, str) and "\n" not in script_or_path and len(script_or_path.strip()) < 120
        else "script.py"
    )
    if return_deps:
        return script_bytes, label, deps
    return script_bytes, label


def execute_pipeline(
    script,
    model,
    extra_files=None,
    dependencies=None,
    sync_with_central=False,
    download_result=True,
    output_path=None,
    update_bundle=False,
    wait=True,
    on_complete_url=None,
    save_local_artifacts=False,
    github_token=None,
    timeout_seconds=None,
    cli_args=None,
    force_cache=False,
    client_id=None,
    client_secret=None,
    _default_download_to_run_dir=False,
):
    """
    Cloud-safe execution entrypoint for both serverless hosts and CLI (`main()`).
    Uses content-addressed SHA-256 OSS caching for scripts, local `.rvt` models, extra files, and dependencies.
    """
    cid, csecret = resolve_aps_credentials(client_id, client_secret)

    if not model:
        raise ValueError(
            "A target 'model' (ACC Cloud Model URL, GUID dict, OSS URN, or local .rvt file path) is required."
        )

    script_bytes, script_label, detected_deps = resolve_script(
        script,
        return_deps=True,
        github_token=github_token,
        cli_args=cli_args,
        force_cache=force_cache,
    )
    all_deps = normalize_dependency_list(detected_deps + normalize_dependency_list(dependencies))
    cloud_mode = is_cloud_model_input(model)

    if cloud_mode and not sync_with_central and not download_result:
        print(
            "WARNING: Both `sync_with_central` and `download_result` are False for this Cloud Model run; "
            "any model changes made by the script will not be saved or downloaded.",
            file=sys.stderr,
        )

    token_2legged = get_access_token(cid, csecret)
    _, _, qualified_activity_id, bucket_key = ensure_da_infrastructure(
        token_2legged, cid, update_bundle=update_bundle
    )

    extra_files_list = []
    if isinstance(extra_files, dict):
        extra_files_list.append(dict(extra_files))
    elif isinstance(extra_files, (list, tuple)):
        extra_files_list.extend(extra_files)
    elif extra_files:
        extra_files_list.append(extra_files)

    if all_deps:
        print(f"5a. Ensuring Python dependencies layer ({len(all_deps)} packages: {', '.join(all_deps)})...")
        deps_signed_url = ensure_dependencies_layer(
            all_deps, token_2legged, bucket_key, force=force_cache
        )
        if deps_signed_url:
            print("   Attached dependencies layer ('dependencies.zip')")
            extra_files_list.append({"fileName": "dependencies.zip", "downloadUrl": deps_signed_url})

    run_id = uuid.uuid4().hex[:10]
    results_object_key = f"runs/{run_id}/results.json"
    output_object_key = f"runs/{run_id}/result.rvt"

    script_urn = ensure_oss_script_cached(
        token_2legged,
        bucket_key,
        script_bytes,
        label=script_label,
        force=force_cache,
    )

    input_auth_token = token_2legged

    if cloud_mode and sync_with_central:
        print("5b. [sync_with_central=True] Authenticating 3-legged OAuth & resolving live RCW Cloud Model...")
        token_3legged = get_3legged_token(cid, csecret, token_2legged=token_2legged)
        cloud_info = resolve_cloud_model(model, token_3legged)
        input_urn = None
        execution_options = {
            "isCloudModel": True,
            "region": cloud_info["region"],
            "projectGuid": cloud_info["projectGuid"],
            "modelGuid": cloud_info["modelGuid"],
            "syncWithCentral": True,
            "saveResultFile": bool(download_result),
        }
    elif cloud_mode and not sync_with_central:
        print("5b. [sync_with_central=False] Resolving Cloud Model storage URN...")
        token_3legged = None
        input_urn, input_auth_token = resolve_acc_storage_urn(
            model, token_2legged, client_id=cid, client_secret=csecret
        )
        execution_options = {
            "isCloudModel": False,
            "syncWithCentral": False,
            "saveResultFile": bool(download_result),
        }
    else:
        local_model_path = os.path.abspath(model)
        if not os.path.isfile(local_model_path):
            raise FileNotFoundError(f"Local Revit model not found: '{model}'")
        token_3legged = None
        input_urn, _, _ = ensure_oss_file_cached(
            token_2legged,
            bucket_key,
            local_model_path,
            prefix="models",
            force=force_cache,
        )
        execution_options = {
            "isCloudModel": False,
            "syncWithCentral": False,
            "saveResultFile": bool(download_result),
        }

    if extra_files_list:
        print("5c. Resolving additional input files (`extra_files`)...")
        execution_options["extraFiles"] = resolve_extra_files(
            extra_files=extra_files_list,
            token_2legged=token_2legged,
            bucket_key=bucket_key,
            client_id=cid,
            client_secret=csecret,
            token_3legged=token_3legged,
            force_cache=force_cache,
        )

    downloads_dir = _get_downloads_dir()
    run_artifacts_dir = None
    if save_local_artifacts or (_default_download_to_run_dir and download_result and not output_path):
        run_artifacts_dir = os.path.join(downloads_dir, f"revit-da-{run_id}")
        os.makedirs(run_artifacts_dir, exist_ok=True)
        print(f"   Local run directory: {run_artifacts_dir}")

    report_path = (
        os.path.join(run_artifacts_dir, "workitem_report.txt")
        if (save_local_artifacts and run_artifacts_dir)
        else None
    )

    wi_info = run_workitem(
        token_2legged=token_2legged,
        qualified_activity_id=qualified_activity_id,
        bucket_key=bucket_key,
        script_urn=script_urn,
        execution_options=execution_options,
        input_urn=input_urn,
        input_auth_token=input_auth_token,
        token_3legged=token_3legged,
        timeout_seconds=timeout_seconds,
        results_object_key=results_object_key,
        output_object_key=output_object_key,
        wait=wait,
        on_complete_url=on_complete_url,
        save_report_path=report_path,
    )

    if not wait:
        return {
            "status": "submitted",
            "runId": run_id,
            "workitemId": wi_info["workitemId"],
            "workitemStatus": wi_info["status"],
            "bucketKey": bucket_key,
            "resultsObjectKey": results_object_key,
            "resultModelObjectKey": output_object_key if execution_options.get("saveResultFile", True) else None,
        }

    print("7. Downloading structured results.json...")
    if save_local_artifacts and run_artifacts_dir:
        results_json_path = os.path.join(run_artifacts_dir, "results.json")
        raw_results = download_from_oss(token_2legged, bucket_key, results_object_key, results_json_path)
    else:
        raw_results = download_bytes_from_oss(token_2legged, bucket_key, results_object_key)
    results = json.loads(raw_results.decode("utf-8"))

    result_download_url = None
    resolved_output_path = None
    if results.get("status") != "error" and execution_options.get("saveResultFile", True):
        result_download_url = get_signed_s3_download_url(token_2legged, bucket_key, output_object_key)
        target_out = output_path
        if not target_out and _default_download_to_run_dir and run_artifacts_dir:
            target_out = os.path.join(run_artifacts_dir, "output_model.rvt")
        if target_out:
            resolved_output_path = resolve_output_model_path(target_out, run_dir=run_artifacts_dir)
            parent_dir = os.path.dirname(resolved_output_path)
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            print(f"8. Downloading modified Revit model to '{resolved_output_path}'...")
            download_from_oss(token_2legged, bucket_key, output_object_key, resolved_output_path)

    return {
        "status": results.get("status", "success"),
        "runId": run_id,
        "runDirectory": run_artifacts_dir,
        "workitemId": wi_info["workitemId"],
        "workitemStatus": wi_info["status"],
        "reportUrl": wi_info.get("reportUrl"),
        "result": results.get("result"),
        "stdout": results.get("stdout", ""),
        "stderr": results.get("stderr", ""),
        "warning": results.get("warning"),
        "error": results.get("error"),
        "error_type": results.get("error_type"),
        "traceback": results.get("traceback"),
        "resultDownloadUrl": result_download_url,
        "localOutputPath": resolved_output_path,
        "syncedWithCentral": bool(cloud_mode and sync_with_central and results.get("status") == "success"),
    }


def main(
    script,
    model,
    extra_files=None,
    dependencies=None,
    sync_with_central=False,
    download_result=True,
    output_path=None,
    update_bundle=False,
    github_token=None,
    cli_args=None,
    force_cache=False,
):
    """Run a Python script/package/GitHub repo against a local `.rvt` or ACC Cloud Model on APS Design Automation."""
    explicit_out = resolve_output_model_path(output_path) if (download_result and output_path) else None
    summary = execute_pipeline(
        script=script,
        model=model,
        extra_files=extra_files,
        dependencies=dependencies,
        sync_with_central=sync_with_central,
        download_result=download_result,
        output_path=explicit_out,
        update_bundle=update_bundle,
        wait=True,
        save_local_artifacts=True,
        github_token=github_token,
        cli_args=cli_args,
        force_cache=force_cache,
        _default_download_to_run_dir=bool(download_result and not output_path),
    )

    if summary.get("stdout"):
        print("\n--- Python stdout ---")
        sys.stdout.write(summary["stdout"])
        if not summary["stdout"].endswith("\n"):
            print()
        print("---------------------")

    if summary.get("stderr"):
        print("\n--- Python stderr ---", file=sys.stderr)
        sys.stderr.write(summary["stderr"])
        if not summary["stderr"].endswith("\n"):
            print(file=sys.stderr)
        print("---------------------", file=sys.stderr)

    if summary.get("warning"):
        print(f"\nWARNING: {summary['warning']}", file=sys.stderr)

    if summary.get("status") == "error":
        raise RemoteRevitError(
            summary.get("error", "Unknown remote error"),
            summary.get("error_type", "Exception"),
            summary.get("traceback", ""),
        )

    if summary.get("syncedWithCentral"):
        print("   Changes were synchronized directly back to the central Cloud Model in ACC/Docs.")

    if summary.get("localOutputPath"):
        print(f"   Output Revit model: {summary['localOutputPath']}")

    print("\nDone! End-to-end Design Automation pipeline succeeded.")
    return summary.get("result")


def cli_main(argv=None):
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    script_cli_args = []
    if "--" in raw_argv:
        sep_idx = raw_argv.index("--")
        script_cli_args = raw_argv[sep_idx + 1 :]
        raw_argv = raw_argv[:sep_idx]

    parser = argparse.ArgumentParser(
        prog="revit-da-runner",
        description="Run a Python script, package, or GitHub repository inside Autodesk Revit on APS Design Automation.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  revit-da-runner --configure
  revit-da-runner -s "https://github.com/owner/repo" -m "https://acc.autodesk.eu/docs/files/projects/..." --sync -- --level "Level 1"
  revit-da-runner -s my_script.py -m local_model.rvt --download -o result.rvt
  revit-da-runner --sync-token
  revit-da-runner --cancel <workitem_id>""",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument("-s", "--script", help="Path to local .py file/folder, GitHub URL, or inline Python code.")
    parser.add_argument("-m", "--model", help="Target ACC Cloud Model URL, OSS URN, or local .rvt file path.")
    parser.add_argument(
        "-e",
        "--extra-files",
        action="append",
        nargs="+",
        help="Optional extra input files (URLs, local paths, or name=url_or_path).",
    )
    parser.add_argument(
        "-d",
        "--deps",
        "--dependencies",
        dest="dependencies",
        action="append",
        nargs="+",
        help="Optional pip packages to install (bare comma shorthand or separate args).",
    )
    parser.add_argument(
        "--sync",
        "--sync-with-central",
        dest="sync_with_central",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Synchronize changes back to the Central Cloud Model in ACC (default: False).",
    )
    parser.add_argument(
        "--download",
        "--download-result",
        dest="download_result",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Download modified .rvt model locally (defaults to True when --no-sync, False when --sync).",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Local file path for downloaded .rvt model (default: <Downloads>/revit-da-<run_id>/output_model.rvt).",
    )
    parser.add_argument(
        "--update-bundle",
        action="store_true",
        help="Force publishing a new version of the AppBundle and Activity.",
    )
    parser.add_argument(
        "--force-deps",
        "--no-cache",
        dest="force_cache",
        action="store_true",
        help="Force rebuilding and re-uploading cached dependencies, scripts, and models.",
    )
    parser.add_argument(
        "--configure",
        action="store_true",
        help="Prompt for APS_CLIENT_ID and APS_CLIENT_SECRET and store them in the OS keychain.",
    )
    parser.add_argument(
        "--sync-token",
        action="store_true",
        help="Authenticate 3-legged OAuth in browser and sync refresh token to persistent cloud storage.",
    )
    parser.add_argument(
        "--cancel",
        metavar="WORKITEM_ID",
        help="Cancel a running Design Automation WorkItem by ID.",
    )

    args = parser.parse_args(raw_argv)

    if args.configure:
        configure_credentials()
        return

    if args.cancel:
        cid, csecret = resolve_aps_credentials()
        tok = get_access_token(cid, csecret)
        cancel_workitem(tok, args.cancel)
        return

    if args.sync_token:
        try:
            cid, csecret = resolve_aps_credentials()
            tok_2lo = get_access_token(cid, csecret)
            get_3legged_token(
                cid,
                csecret,
                token_2legged=tok_2lo,
                headless=False,
                sync_to_cloud=True,
            )
        except Exception as e:
            print(f"Error syncing 3-legged OAuth token: {e}", file=sys.stderr)
            sys.exit(1)
        print(
            f"\n3-legged OAuth token is valid and synced to persistent cloud bucket '{get_state_bucket_key(cid)}/{TOKEN_CACHE_OBJECT_KEY}'."
        )
        return

    if args.output is not None and args.download_result is False:
        parser.error("Cannot combine -o/--output with --no-download.")

    if not args.script or not args.model:
        parser.error("Both --script (-s) and --model (-m) are required to run the pipeline.")

    parsed_extra = None
    if args.extra_files:
        parsed_extra = []
        for group in args.extra_files:
            for item in group:
                if "=" in item and not item.startswith(("http://", "https://", "urn:")):
                    k, v = item.split("=", 1)
                    parsed_extra.append({k.strip(): v.strip()})
                else:
                    parsed_extra.append(item)

    parsed_deps = None
    if args.dependencies:
        parsed_deps = []
        for group in args.dependencies:
            for item in group:
                parsed_deps.extend(split_bare_comma_shorthand(item))

    if args.download_result is not None:
        download_flag = args.download_result
    elif args.output is not None:
        download_flag = True
    else:
        download_flag = not args.sync_with_central

    try:
        res = main(
            script=args.script,
            model=args.model,
            extra_files=parsed_extra,
            dependencies=parsed_deps,
            sync_with_central=args.sync_with_central,
            download_result=download_flag,
            output_path=args.output,
            update_bundle=args.update_bundle,
            cli_args=script_cli_args or None,
            force_cache=args.force_cache,
        )
    except Exception as e:
        print(f"Error executing target on Design Automation: {e}", file=sys.stderr)
        sys.exit(1)
    if res is not None:
        print(res)


if __name__ == "__main__":
    cli_main()
