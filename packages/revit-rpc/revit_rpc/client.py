import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request

from revit_wire import RemoteRevitError
from revit_wire.packaging import (
    compute_deps_hash,
    compute_file_sha256,
    compute_project_manifest,
    ensure_cached_wheelhouse_zip,
    find_client_distribution_spec,
    get_client_site_packages,
    get_local_runtime_info,
    normalize_dependency_list,
    resolve_target,
)

HOST = "127.0.0.1"
PORT = 9001


def _write_stream(stream, text):
    try:
        stream.write(text)
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", None) or "utf-8"
        safe_text = text.encode(enc, errors="replace").decode(enc, errors="replace")
        stream.write(safe_text)
    stream.flush()


def _resolve_endpoint(host=None, port=None, url=None, token=None):
    base_url = (url or os.environ.get("REVIT_RPC_URL") or "").strip().rstrip("/")
    if not base_url:
        h = host or os.environ.get("REVIT_RPC_HOST") or HOST
        p = port or int(os.environ.get("REVIT_RPC_PORT") or PORT)
        base_url = f"http://{h}:{p}"
    resolved_token = token if token is not None else os.environ.get("REVIT_RPC_TOKEN")
    return base_url, resolved_token


def _is_remote_endpoint(host=None, port=None, url=None, remote=None):
    if remote is not None:
        return bool(remote)
    if os.environ.get("REVIT_RPC_REMOTE", "").lower() in ("1", "true", "yes"):
        return True
    base_url, _ = _resolve_endpoint(host=host, port=port, url=url)
    for local_prefix in ("http://127.0.0.1:", "http://localhost:", "http://[::1]:"):
        if base_url.lower().startswith(local_prefix):
            return False
    return True


def _handle_response_envelope(response, streamed_stdout=False, streamed_stderr=False):
    __tracebackhide__ = True
    if not streamed_stdout:
        remote_stdout = response.get("stdout")
        if remote_stdout:
            _write_stream(sys.stdout, remote_stdout)

    if not streamed_stderr:
        remote_stderr = response.get("stderr")
        if remote_stderr:
            _write_stream(sys.stderr, remote_stderr)

    warning = response.get("warning")
    if warning:
        _write_stream(sys.stderr, f"WARNING: {warning}\n")

    if response.get("status") == "error":
        raise RemoteRevitError(
            response.get("error"),
            response.get("error_type"),
            response.get("traceback"),
        )

    return response.get("result")


def _post(path, payload, host=None, port=None, url=None, token=None, timeout=None, stream=True, raw_response=False):
    __tracebackhide__ = True
    base_url, resolved_token = _resolve_endpoint(host=host, port=port, url=url, token=token)

    req_payload = dict(payload)
    if stream and path in ("/call", "/exec"):
        req_payload["stream"] = True
    if timeout is not None:
        req_payload["timeout"] = timeout

    body = json.dumps(req_payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if stream and path in ("/call", "/exec"):
        headers["Accept"] = "application/x-ndjson, application/json"
    if resolved_token:
        headers["Authorization"] = f"Bearer {resolved_token}"

    request = urllib.request.Request(
        f"{base_url}{path}",
        data=body,
        headers=headers,
        method="POST",
    )

    http_timeout = float(timeout) + 5.0 if timeout is not None else None
    with urllib.request.urlopen(request, timeout=http_timeout) as resp:
        content_type = (resp.headers.get("Content-Type") or "").lower()
        if "application/x-ndjson" in content_type:
            final_response = None
            saw_stdout = False
            saw_stderr = False
            while True:
                line = resp.readline()
                if not line:
                    break
                text_line = line.decode("utf-8", errors="replace").strip()
                if not text_line:
                    continue
                evt = json.loads(text_line)
                kind = evt.get("event")
                if kind == "stdout":
                    saw_stdout = True
                    _write_stream(sys.stdout, evt.get("data", ""))
                elif kind == "stderr":
                    saw_stderr = True
                    _write_stream(sys.stderr, evt.get("data", ""))
                elif kind == "done":
                    final_response = evt.get("response") or {}
                    break
            if final_response is None:
                raise RuntimeError("Remote Revit stream closed before completion event.")
            if raw_response:
                return final_response
            return _handle_response_envelope(
                final_response,
                streamed_stdout=saw_stdout,
                streamed_stderr=saw_stderr,
            )

        response = json.loads(resp.read().decode("utf-8"))
        if raw_response:
            return response
        return _handle_response_envelope(response)


def get_server_info(host=None, port=None, url=None, token=None):
    """Query `POST /info` on the Revit server for runtime version and platform."""
    return _post(
        "/info",
        {},
        host=host,
        port=port,
        url=url,
        token=token,
        stream=False,
        raw_response=True,
    )


def _normalize_extra_files(extra_files):
    """Normalize `--file` / `extra_files` inputs into `{logical_name: local_abs_path}`."""
    if not extra_files:
        return {}
    mapping = {}
    if isinstance(extra_files, dict):
        for k, v in extra_files.items():
            mapping[str(k)] = os.path.abspath(v)
    else:
        for item in extra_files:
            if isinstance(item, dict):
                for k, v in item.items():
                    mapping[str(k)] = os.path.abspath(v)
            elif isinstance(item, str):
                if "=" in item and not os.path.exists(item):
                    k, v = item.split("=", 1)
                    mapping[k.strip()] = os.path.abspath(v.strip())
                else:
                    abs_p = os.path.abspath(item)
                    mapping[os.path.basename(abs_p)] = abs_p
    for name, path in mapping.items():
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Extra input file not found: '{path}'")
    return mapping


def _load_remote_state(project_root, base_url):
    if not project_root:
        return {}
    state_file = os.path.join(project_root, ".revit-rpc", "remote_state.json")
    if not os.path.isfile(state_file):
        return {}
    try:
        with open(state_file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data.get(base_url) or {}
    except Exception:
        return {}


def _save_remote_state(project_root, base_url, state):
    if not project_root:
        return
    cache_dir = os.path.join(project_root, ".revit-rpc")
    os.makedirs(cache_dir, exist_ok=True)
    state_file = os.path.join(cache_dir, "remote_state.json")
    data = {}
    if os.path.isfile(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            data = {}
    data[base_url] = state
    try:
        with open(state_file, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
    except OSError:
        pass


def stage_remote_target(
    project_root,
    dependencies=None,
    extra_files_map=None,
    server_runtime_info=None,
    force=False,
    host=None,
    port=None,
    url=None,
    token=None,
):
    """
    Stage project source files, third-party wheelhouse dependencies, and extra input files
    onto a remote Revit server via `POST /stage` using single-roundtrip SHA-256 delta sync.
    """
    base_url, _ = _resolve_endpoint(host=host, port=port, url=url, token=token)
    prev_state = {} if force else _load_remote_state(project_root, base_url)
    prev_manifest = prev_state.get("manifest") or {}

    project_id = None
    manifest = {}
    files_b64 = {}

    if project_root and os.path.isdir(project_root):
        abs_root = os.path.abspath(project_root)
        project_id = (
            f"{os.path.basename(abs_root)}-"
            f"{hashlib.sha256(abs_root.encode('utf-8')).hexdigest()[:12]}"
        )
        manifest = compute_project_manifest(abs_root)
        for rel_path, sha in manifest.items():
            if force or prev_manifest.get(rel_path) != sha:
                full_path = os.path.join(abs_root, rel_path.replace("/", os.sep))
                with open(full_path, "rb") as fh:
                    files_b64[rel_path] = base64.b64encode(fh.read()).decode("ascii")

    norm_deps = normalize_dependency_list(dependencies)
    dep_hash = None
    deps_zip_b64 = None
    if norm_deps:
        server_py_ver, server_platform = server_runtime_info or ("3.11", "win_amd64")
        dep_hash = compute_deps_hash(norm_deps, server_py_ver, server_platform)
        if force:
            _, zip_bytes, _ = ensure_cached_wheelhouse_zip(
                norm_deps,
                server_py_ver=server_py_ver,
                server_platform=server_platform,
                force=True,
            )
            deps_zip_b64 = base64.b64encode(zip_bytes).decode("ascii")

    extra_payload = {}
    prev_extra = prev_state.get("extra_files") or {}
    for logical_name, abs_path in (extra_files_map or {}).items():
        sha = compute_file_sha256(abs_path)
        entry = {"sha256": sha, "filename": os.path.basename(abs_path)}
        if force or prev_extra.get(logical_name) != sha:
            with open(abs_path, "rb") as fh:
                entry["b64"] = base64.b64encode(fh.read()).decode("ascii")
        extra_payload[logical_name] = entry

    stage_req = {
        "project_id": project_id,
        "manifest": manifest,
        "files_b64": files_b64,
        "dep_hash": dep_hash,
        "deps_zip_b64": deps_zip_b64,
        "extra_files": extra_payload,
    }
    resp = _post(
        "/stage",
        stage_req,
        host=host,
        port=port,
        url=url,
        token=token,
        stream=False,
        raw_response=True,
    )

    if resp.get("status") == "cache_miss":
        retry_files_b64 = {}
        for rel_path in resp.get("missing_files") or []:
            full_path = os.path.join(project_root, rel_path.replace("/", os.sep))
            with open(full_path, "rb") as fh:
                retry_files_b64[rel_path] = base64.b64encode(fh.read()).decode("ascii")

        retry_deps_b64 = None
        if resp.get("need_deps") and norm_deps:
            server_py_ver, server_platform = server_runtime_info or ("3.11", "win_amd64")
            _, zip_bytes, _ = ensure_cached_wheelhouse_zip(
                norm_deps,
                server_py_ver=server_py_ver,
                server_platform=server_platform,
                force=force,
            )
            retry_deps_b64 = base64.b64encode(zip_bytes).decode("ascii")

        retry_extra = {}
        missing_extra_set = set(resp.get("missing_extra_files") or [])
        for logical_name, abs_path in (extra_files_map or {}).items():
            entry = dict(extra_payload[logical_name])
            if logical_name in missing_extra_set and "b64" not in entry:
                with open(abs_path, "rb") as fh:
                    entry["b64"] = base64.b64encode(fh.read()).decode("ascii")
            retry_extra[logical_name] = entry

        resp = _post(
            "/stage",
            {
                "project_id": project_id,
                "manifest": manifest,
                "files_b64": retry_files_b64,
                "dep_hash": dep_hash,
                "deps_zip_b64": retry_deps_b64,
                "extra_files": retry_extra,
            },
            host=host,
            port=port,
            url=url,
            token=token,
            stream=False,
            raw_response=True,
        )

    if resp.get("status") != "ok":
        raise RuntimeError(f"Remote staging failed: {resp}")

    _save_remote_state(
        project_root,
        base_url,
        {
            "manifest": manifest,
            "dep_hash": dep_hash,
            "extra_files": {k: v["sha256"] for k, v in extra_payload.items()},
        },
    )
    return resp.get("project_dir"), resp.get("site_packages"), resp.get("files_map") or {}


def _remap_path_to_remote(local_path, local_root, remote_root):
    if not local_path or not local_root or not remote_root:
        return local_path
    abs_local = os.path.abspath(local_path)
    abs_root = os.path.abspath(local_root)
    try:
        rel = os.path.relpath(abs_local, abs_root)
    except ValueError:
        return local_path
    if rel == ".":
        return remote_root
    if not rel.startswith(".."):
        sep = "\\" if "\\" in remote_root else "/"
        return remote_root.rstrip("\\/") + sep + rel.replace("\\", "/").replace("/", sep)
    return local_path


def _remap_cli_args_to_remote(cli_args, local_root, remote_root):
    if not cli_args or not local_root or not remote_root:
        return list(cli_args or [])
    remapped = []
    for arg in cli_args:
        if not arg or arg.startswith("-"):
            remapped.append(arg)
            continue
        parts = arg.split("::", 1)
        candidate = parts[0]
        if os.path.exists(candidate):
            mapped = _remap_path_to_remote(candidate, local_root, remote_root)
            if len(parts) == 2:
                remapped.append(f"{mapped}::{parts[1]}")
            else:
                remapped.append(mapped)
        else:
            remapped.append(arg)
    return remapped


def exec_code(code, host=None, port=None, url=None, token=None, timeout=None):
    """Run raw Python source inside Revit via `POST /exec`.

    Evaluated as an expression when possible; otherwise executed as statements,
    returning the `result` global if the code defined one.
    """
    __tracebackhide__ = True
    return _post(
        "/exec",
        {"code": code},
        host=host,
        port=port,
        url=url,
        token=token,
        timeout=timeout,
    )


def run(
    target,
    cli_args=None,
    host=None,
    port=None,
    url=None,
    token=None,
    timeout=None,
    install_deps=True,
    force_deps=False,
    is_module=False,
    extra_files=None,
    remote=None,
    github_token=None,
):
    """
    Resolve and execute a `.py` script, package directory (`__main__.py`), GitHub repository URL,
    or installed CLI module (`is_module=True`, e.g. `pytest`) inside Revit in a single `/call` request.
    """
    __tracebackhide__ = True
    from .deps import ensure_dependencies, get_server_runtime_info

    resolved = resolve_target(
        target,
        cli_args=cli_args,
        is_module=is_module,
        github_token=github_token,
        force_cache=force_deps,
    )

    extra_files_map = _normalize_extra_files(extra_files)
    is_remote = _is_remote_endpoint(host=host, port=port, url=url, remote=remote)
    local_ver, _ = get_local_runtime_info()
    server_runtime_info = None
    extra_deps = []

    if resolved.module_name and install_deps:
        server_runtime_info = get_server_runtime_info(
            host=host, port=port, url=url, token=token
        )
        server_ver, _ = server_runtime_info
        # Always stage the CLI tool distribution when remote OR when Python minor versions differ
        if is_remote or server_ver != local_ver:
            extra_deps.append(find_client_distribution_spec(resolved.module_name))

    if is_remote:
        if server_runtime_info is None and (install_deps and (resolved.dependencies or extra_deps)):
            server_runtime_info = get_server_runtime_info(
                host=host, port=port, url=url, token=token
            )
        all_deps = list(resolved.dependencies) if install_deps else []
        for ed in extra_deps:
            if ed and ed not in all_deps:
                all_deps.append(ed)

        stage_root = resolved.project_root or (
            os.path.dirname(resolved.entry_file) if resolved.entry_file else None
        )
        remote_proj_dir, remote_site_pkgs, remote_files_map = stage_remote_target(
            stage_root,
            dependencies=all_deps if install_deps else None,
            extra_files_map=extra_files_map,
            server_runtime_info=server_runtime_info,
            force=force_deps,
            host=host,
            port=port,
            url=url,
            token=token,
        )

        paths = []
        if remote_site_pkgs:
            paths.append(remote_site_pkgs)
        for p in resolved.sys_paths:
            mapped_p = _remap_path_to_remote(p, stage_root, remote_proj_dir)
            if mapped_p and mapped_p not in paths:
                paths.append(mapped_p)

        mapped_entry = _remap_path_to_remote(resolved.entry_file, stage_root, remote_proj_dir)
        mapped_args = _remap_cli_args_to_remote(cli_args, stage_root, remote_proj_dir)
        argv = [mapped_entry] + mapped_args if mapped_entry else None

        return _post(
            "/call",
            {
                "file": mapped_entry,
                "module": resolved.module_name,
                "argv": argv,
                "cli_args": mapped_args,
                "cwd": remote_proj_dir,
                "paths": paths,
                "files": remote_files_map,
            },
            host=host,
            port=port,
            url=url,
            token=token,
            timeout=timeout,
        )

    # Local execution path (client and Revit share the local filesystem)
    paths = []
    if install_deps and resolved.project_root:
        site_packages = ensure_dependencies(
            resolved.project_root,
            host=host,
            port=port,
            url=url,
            token=token,
            force=force_deps,
            extra_dependencies=extra_deps or None,
            server_runtime_info=server_runtime_info,
        )
        if site_packages:
            paths.append(site_packages)

    for p in resolved.sys_paths:
        if p not in paths:
            paths.append(p)

    if server_runtime_info is None:
        server_ver = local_ver
    else:
        server_ver, _ = server_runtime_info

    if server_ver == local_ver:
        for p in get_client_site_packages():
            if p not in paths:
                paths.append(p)

    argv = [resolved.entry_file] + list(cli_args or []) if resolved.entry_file else None
    return _post(
        "/call",
        {
            "file": resolved.entry_file,
            "module": resolved.module_name,
            "argv": argv,
            "cli_args": list(cli_args or []),
            "cwd": resolved.project_root,
            "paths": paths,
            "files": extra_files_map,
        },
        host=host,
        port=port,
        url=url,
        token=token,
        timeout=timeout,
    )


run_module = run


def run_file(path, cli_args=None, host=None, port=None, url=None, token=None, timeout=None, **kwargs):
    """Run a `.py` file inside Revit as `__main__`."""
    __tracebackhide__ = True
    return run(
        path,
        cli_args=cli_args,
        host=host,
        port=port,
        url=url,
        token=token,
        timeout=timeout,
        **kwargs,
    )

