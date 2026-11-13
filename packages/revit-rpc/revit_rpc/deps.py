"""
Target resolution and dependency management for `revit-rpc`, backed by `revit_wire.packaging`.
"""
import os

from revit_wire.packaging import (
    ResolvedTarget,
    build_pip_install_cmd,
    compute_deps_hash,
    compute_file_sha256,
    compute_manifest_hash,
    compute_project_manifest,
    discover_package_entry,
    discover_project_dependencies,
    ensure_cached_wheelhouse_zip,
    fetch_and_cache_github_repo,
    find_client_distribution_spec,
    find_package_root_parent,
    find_project_root,
    get_cache_root,
    get_client_site_packages,
    get_local_runtime_info,
    is_github_url,
    is_valid_module_name,
    iter_project_files,
    normalize_dependency_list,
    parse_github_url,
    parse_pyproject,
    parse_pyproject_text,
    parse_requirements_txt,
    resolve_target,
    run_wheelhouse_install,
    stage_dependencies_dir,
    zip_project_directory,
)


def get_server_runtime_info(host=None, port=None, url=None, token=None):
    """Query the Revit RPC server for its `(python_version, platform_tag)`."""
    from .client import get_server_info

    try:
        info = get_server_info(host=host, port=port, url=url, token=token)
        if isinstance(info, dict) and info.get("python_version") and info.get("platform"):
            return str(info["python_version"]), str(info["platform"])
    except Exception:
        pass
    return get_local_runtime_info()


def stage_dependencies(
    project_root,
    dependencies,
    server_py_ver,
    server_platform,
    force=False,
):
    """Stage `dependencies` into `<project_root>/.revit-rpc/site-packages`."""
    return stage_dependencies_dir(
        project_root,
        dependencies,
        server_py_ver,
        server_platform,
        force=force,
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
    """Discover dependencies in `project_root` and stage them for the target server runtime."""
    deps = discover_project_dependencies(project_root) if project_root else []
    if extra_dependencies:
        for extra in extra_dependencies:
            if extra and extra not in deps:
                deps.append(extra)
    if not deps:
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
    )


__all__ = [
    "ResolvedTarget",
    "build_pip_install_cmd",
    "compute_deps_hash",
    "compute_file_sha256",
    "compute_manifest_hash",
    "compute_project_manifest",
    "discover_package_entry",
    "discover_project_dependencies",
    "ensure_cached_wheelhouse_zip",
    "ensure_dependencies",
    "fetch_and_cache_github_repo",
    "find_client_distribution_spec",
    "find_package_root_parent",
    "find_project_root",
    "get_cache_root",
    "get_client_site_packages",
    "get_local_runtime_info",
    "get_server_runtime_info",
    "is_github_url",
    "is_valid_module_name",
    "iter_project_files",
    "normalize_dependency_list",
    "parse_github_url",
    "parse_pyproject",
    "parse_pyproject_text",
    "parse_requirements_txt",
    "resolve_target",
    "run_wheelhouse_install",
    "stage_dependencies",
    "stage_dependencies_dir",
    "zip_project_directory",
]

