"""
Target resolution and dependency management for `revit-rpc`, backed by `revit_wire.packaging`.
"""
import json
import os
import sys

from revit_wire.packaging import (
    LOCKFILE_NAME,
    ResolvedTarget,
    build_pip_install_cmd,
    compute_bytes_sha256,
    compute_deps_hash,
    compute_file_sha256,
    compute_manifest_hash,
    compute_project_manifest,
    discover_package_entry,
    discover_project_dependencies,
    discover_project_lockfile,
    discover_venv_pypi_packages,
    ensure_cached_wheelhouse_bundle,
    ensure_cached_wheelhouse_zip,
    fetch_and_cache_forgejo_repo,
    fetch_and_cache_github_repo,
    find_client_distribution_spec,
    find_package_root_parent,
    find_project_root,
    get_cache_root,
    get_client_site_packages,
    get_configured_forgejo_hosts,
    get_local_runtime_info,
    is_forgejo_url,
    is_git_repo_url,
    is_github_url,
    is_valid_module_name,
    is_virtual_environment,
    is_within_project_root,
    iter_project_files,
    normalize_dependency_list,
    parse_forgejo_url,
    parse_github_url,
    parse_pyproject,
    parse_pyproject_text,
    parse_requirements_txt,
    resolve_forgejo_commit_sha,
    resolve_target,
    run_wheelhouse_install,
    split_bare_comma_shorthand,
    stage_dependencies_dir,
    zip_project_directory,
)


def get_server_runtime_info(host=None, port=None, url=None, token=None):
    """Query the Revit RPC server for its `(python_version, platform_tag)` (cached per endpoint URL)."""
    from .client import _resolve_endpoint, _runtime_info_by_url, get_server_info

    try:
        pre_url, _ = _resolve_endpoint(host=host, port=port, url=url, token=token)
        cached = _runtime_info_by_url.get(pre_url)
        if cached is not None:
            return cached
    except Exception:
        pass

    try:
        info = get_server_info(host=host, port=port, url=url, token=token)
        if isinstance(info, dict) and info.get("python_version") and info.get("platform"):
            runtime = (str(info["python_version"]), str(info["platform"]))
            try:
                resolved_url, _ = _resolve_endpoint(host=host, port=port, url=url, token=token)
                _runtime_info_by_url[resolved_url] = runtime
            except Exception:
                pass
            return runtime
    except Exception:
        pass
    return get_local_runtime_info()


def stage_venv_dependencies(
    server_py_ver,
    server_platform,
    force=False,
    venv_prefix=None,
    packages=None,
):
    """
    Stage PyPI packages installed in the active `.venv` into
    `<venv>/.revit-rpc/<server_py_ver>-<server_platform>/site-packages`,
    skipping `pip` when `lock.json` matches the computed `dep_hash`.
    """
    raw_pkgs = discover_venv_pypi_packages() if packages is None else packages
    norm_deps = normalize_dependency_list(raw_pkgs)
    if not norm_deps:
        return None

    base_prefix = os.path.abspath(venv_prefix or sys.prefix)
    cache_dir = os.path.join(base_prefix, ".revit-rpc", f"{server_py_ver}-{server_platform}")
    site_packages_dir = os.path.join(cache_dir, "site-packages")
    lock_file = os.path.join(cache_dir, "lock.json")

    expected_hash = compute_deps_hash(norm_deps, server_py_ver, server_platform)

    if not force and os.path.isdir(site_packages_dir) and os.path.isfile(lock_file):
        try:
            with open(lock_file, "r", encoding="utf-8") as fh:
                lock_data = json.load(fh)
            if lock_data.get("hash") == expected_hash:
                return site_packages_dir
        except (OSError, ValueError):
            pass

    print(
        f"Staging {len(norm_deps)} .venv package(s) for Revit Python {server_py_ver} ({server_platform})...",
        file=sys.stderr,
        flush=True,
    )
    os.makedirs(site_packages_dir, exist_ok=True)
    run_wheelhouse_install(
        norm_deps,
        site_packages_dir,
        server_py_ver,
        server_platform,
        skip_unavailable=True,
    )

    lock_payload = {
        "hash": expected_hash,
        "dependencies": norm_deps,
        "python_version": server_py_ver,
        "platform": server_platform,
    }
    try:
        with open(lock_file, "w", encoding="utf-8") as fh:
            json.dump(lock_payload, fh, indent=2)
    except OSError:
        pass

    return site_packages_dir


def stage_dependencies(
    project_root,
    dependencies,
    server_py_ver,
    server_platform,
    force=False,
    lockfile_path=None,
):
    """Stage `dependencies` (or `requirements.lock`) into `<project_root>/.revit-rpc/site-packages`."""
    extra_kw = {"lockfile_path": lockfile_path} if lockfile_path is not None else {}
    return stage_dependencies_dir(
        project_root,
        dependencies,
        server_py_ver,
        server_platform,
        force=force,
        **extra_kw,
    )


def ensure_dependencies(
    project_root,
    host=None,
    port=None,
    url=None,
    token=None,
    force=False,
    extra_dependencies=None,
    server_runtime_info=None,
):
    """Discover dependencies (or `requirements.lock`) in `project_root` and stage them for the target server runtime."""
    deps = discover_project_dependencies(project_root) if project_root else []
    lockfile_path = discover_project_lockfile(project_root) if project_root else None
    if extra_dependencies:
        for extra in extra_dependencies:
            if extra and extra not in deps:
                deps.append(extra)
    if not deps and not lockfile_path:
        return None

    if server_runtime_info is not None:
        server_py_ver, server_platform = server_runtime_info
    else:
        server_py_ver, server_platform = get_server_runtime_info(
            host=host, port=port, url=url, token=token
        )
    return stage_dependencies(
        project_root,
        deps,
        server_py_ver,
        server_platform,
        force=force,
        lockfile_path=lockfile_path,
    )


__all__ = [
    "LOCKFILE_NAME",
    "ResolvedTarget",
    "build_pip_install_cmd",
    "compute_bytes_sha256",
    "compute_deps_hash",
    "compute_file_sha256",
    "compute_manifest_hash",
    "compute_project_manifest",
    "discover_package_entry",
    "discover_project_dependencies",
    "discover_project_lockfile",
    "discover_venv_pypi_packages",
    "ensure_cached_wheelhouse_bundle",
    "ensure_cached_wheelhouse_zip",
    "ensure_dependencies",
    "fetch_and_cache_forgejo_repo",
    "fetch_and_cache_github_repo",
    "find_client_distribution_spec",
    "find_package_root_parent",
    "find_project_root",
    "get_cache_root",
    "get_client_site_packages",
    "get_configured_forgejo_hosts",
    "get_local_runtime_info",
    "get_server_runtime_info",
    "is_forgejo_url",
    "is_git_repo_url",
    "is_github_url",
    "is_valid_module_name",
    "is_virtual_environment",
    "is_within_project_root",
    "iter_project_files",
    "normalize_dependency_list",
    "parse_forgejo_url",
    "parse_github_url",
    "parse_pyproject",
    "parse_pyproject_text",
    "parse_requirements_txt",
    "resolve_forgejo_commit_sha",
    "resolve_target",
    "run_wheelhouse_install",
    "split_bare_comma_shorthand",
    "stage_dependencies",
    "stage_dependencies_dir",
    "stage_venv_dependencies",
    "zip_project_directory",
]

