import base64
from concurrent.futures import ThreadPoolExecutor
import copy
import errno
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

from revit_wire import RemoteRevitError
from revit_wire.packaging import (
    compute_bytes_sha256,
    compute_deps_hash,
    compute_file_sha256,
    compute_project_manifest,
    discover_project_lockfile,
    ensure_cached_wheelhouse_zip,
    find_client_distribution_spec,
    get_client_site_packages,
    get_local_runtime_info,
    is_valid_module_name,
    is_within_project_root,
    normalize_dependency_list,
    resolve_target,
)
from revit_wire.protocol import raise_for_error_envelope
from revit_wire.signing import read_project_signature_file

_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 9001
HOST = _DEFAULT_HOST
PORT = _DEFAULT_PORT
DEFAULT_DISCOVERY_COUNT = 10

_autodetected_port_by_host = {}
_runtime_info_by_url = {}
_config_generation = 0

_INT_CONFIG_LEAF_KEYS = {"port", "reconnect_max_seconds", "ping_interval_seconds"}
_BOOL_CONFIG_LEAF_KEYS = {"enabled", "allow_adhoc_exec"}


def _coerce_config_leaf_value(leaf_key, val):
    if leaf_key in _INT_CONFIG_LEAF_KEYS:
        return int(val)
    if leaf_key in _BOOL_CONFIG_LEAF_KEYS:
        if isinstance(val, bool):
            return val
        s = str(val).strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"Expected boolean value for '{leaf_key}', got {val!r}.")
    return val


def _deep_merge_dicts(base, overlay):
    out = copy.deepcopy(base)
    for k, v in (overlay or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_dicts(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def get_config_value(cfg, dotted_key, default=None):
    """Retrieve a flat or dotted (`'hub.url'`, `'server.port'`) key from `cfg`."""
    if not isinstance(cfg, dict) or not dotted_key:
        return default
    if dotted_key in cfg:
        return cfg[dotted_key]
    cur = cfg
    for part in str(dotted_key).split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def _normalize_client_host(host):
    """Map server wildcard bind addresses (`0.0.0.0`, `::`) to loopback so local client connections succeed on Windows."""
    h = str(host or "").strip()
    if h == "0.0.0.0":
        return "127.0.0.1"
    if h in ("::", "[::]"):
        return "::1"
    return h


def _format_http_base_url(host, port):
    h = _normalize_client_host(host)
    if ":" in h and not h.startswith("["):
        return f"http://[{h}]:{int(port)}"
    return f"http://{h}:{int(port)}"


def get_config_path(project_local=False, cwd=None):
    """Return the path to the persistent `revit-rpc` configuration file."""
    if project_local:
        base_dir = os.path.abspath(cwd or os.getcwd())
        return os.path.join(base_dir, ".revit-rpc", "config.json")
    if os.environ.get("REVIT_RPC_CONFIG_PATH"):
        return os.path.abspath(os.environ["REVIT_RPC_CONFIG_PATH"])
    if sys.platform == "win32":
        appdata = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(appdata, "revit-rpc", "config.json")
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(xdg, "revit-rpc", "config.json")


def _read_json_file(path):
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_config(include_project_local=True, cwd=None):
    """Load persistent configuration from global `config.json` and optional `<cwd>/.revit-rpc/config.json`."""
    global_cfg = _read_json_file(get_config_path(project_local=False, cwd=cwd))
    merged = copy.deepcopy(global_cfg)
    if include_project_local:
        local_path = get_config_path(project_local=True, cwd=cwd)
        if os.path.abspath(local_path) != os.path.abspath(get_config_path(project_local=False, cwd=cwd)):
            local_cfg = _read_json_file(local_path)
            merged = _deep_merge_dicts(merged, local_cfg)
    return merged


def save_config(data, project_local=False, merge=True, cwd=None):
    """Persist flat or dotted (`hub.*`, `server.*`, `security.*`) configuration values to `config.json`."""
    path = get_config_path(project_local=project_local, cwd=cwd)
    current = _read_json_file(path) if merge else {}
    for k, v in (data or {}).items():
        if "." in str(k):
            parts = [p for p in str(k).split(".") if p]
            target = current
            for parent_part in parts[:-1]:
                if not isinstance(target.get(parent_part), dict):
                    target[parent_part] = {}
                target = target[parent_part]
            leaf = parts[-1]
            if v is None or v == "":
                target.pop(leaf, None)
            else:
                target[leaf] = _coerce_config_leaf_value(leaf, v)
        else:
            if v is None or v == "":
                current.pop(k, None)
            elif isinstance(v, dict) and isinstance(current.get(k), dict) and merge:
                current[k] = _deep_merge_dicts(current[k], v)
            else:
                current[k] = _coerce_config_leaf_value(k, v)
    global _config_generation
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(current, fh, indent=2)
    _config_generation += 1
    _autodetected_port_by_host.clear()
    _runtime_info_by_url.clear()
    return current, path


def reset_config(project_local=False, cwd=None):
    """Remove the persistent `config.json` file and restore default settings."""
    global _config_generation
    path = get_config_path(project_local=project_local, cwd=cwd)
    if os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            pass
    _config_generation += 1
    _autodetected_port_by_host.clear()
    _runtime_info_by_url.clear()
    return path


def configure(
    host=None,
    port=None,
    url=None,
    token=None,
    project_local=False,
    interactive=False,
    cwd=None,
    bind_host=None,
):
    """Update persistent `revit-rpc` configuration directly or interactively."""
    current = load_config(include_project_local=project_local, cwd=cwd)
    if interactive:
        default_host = host or current.get("host") or _DEFAULT_HOST
        default_port = port or current.get("port") or _DEFAULT_PORT
        default_token = token if token is not None else (current.get("token") or "")

        raw_host = input(f"Revit RPC Host [{default_host}]: ").strip()
        raw_port = input(f"Revit RPC Port [{default_port}]: ").strip()
        raw_token = input(
            f"Bearer Token (optional) [{'***' if default_token else ''}]: "
        ).strip()

        host = raw_host or default_host
        port = int(raw_port) if raw_port else int(default_port)
        token = raw_token if raw_token else default_token

    updates = {}
    if host is not None:
        updates["host"] = str(host).strip()
    if bind_host is not None:
        updates["bind_host"] = str(bind_host).strip()
    if port is not None:
        updates["port"] = int(port)
    if url is not None:
        updates["url"] = str(url).strip()
    if token is not None:
        updates["token"] = str(token).strip()

    saved, path = save_config(updates, project_local=project_local, merge=True, cwd=cwd)
    return saved, path


def _write_stream(stream, text):
    try:
        stream.write(text)
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", None) or "utf-8"
        safe_text = text.encode(enc, errors="replace").decode(enc, errors="replace")
        stream.write(safe_text)
    stream.flush()


def _resolve_endpoint(host=None, port=None, url=None, token=None, target_instance=None):
    cfg = load_config()
    srv_cfg = cfg.get("server") if isinstance(cfg.get("server"), dict) else {}

    resolved_token = (
        token
        if token is not None
        else (os.environ.get("REVIT_RPC_TOKEN") or cfg.get("token") or srv_cfg.get("token"))
    )

    in_proc_host = HOST if HOST != _DEFAULT_HOST else None
    in_proc_port = PORT if PORT != _DEFAULT_PORT else None

    explicit_url = url or os.environ.get("REVIT_RPC_URL")
    if not explicit_url and not host and not port and not in_proc_host and not in_proc_port and not target_instance:
        explicit_url = cfg.get("url")

    base_url = (explicit_url or "").strip().rstrip("/")
    if not base_url:
        h = _normalize_client_host(
            host
            or in_proc_host
            or os.environ.get("REVIT_RPC_HOST")
            or cfg.get("host")
            or HOST
        )
        if target_instance is not None:
            p = resolve_target_instance(target_instance, host=h, token=resolved_token)
        else:
            raw_p = (
                port
                or in_proc_port
                or os.environ.get("REVIT_RPC_PORT")
                or _autodetected_port_by_host.get(h)
                or cfg.get("port")
                or srv_cfg.get("port")
                or PORT
            )
            p = int(raw_p)
        base_url = _format_http_base_url(h, p)
    return base_url, resolved_token


def probe_instance(host, port, token=None, timeout=0.25):
    """Probe `GET http://<host>:<port>/info` and return the server metadata dict if active."""
    norm_host = _normalize_client_host(host)
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        f"{_format_http_base_url(norm_host, port)}/info",
        headers=headers,
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and data.get("status") == "success":
                info = dict(data)
                info["host"] = norm_host
                info["port"] = int(port)
                return info
    except Exception:
        return None
    return None


def discover_instances(
    host=None,
    start_port=_DEFAULT_PORT,
    count=DEFAULT_DISCOVERY_COUNT,
    token=None,
    timeout=0.25,
):
    """Concurrently probe ports `start_port .. start_port + count - 1` on `host` over HTTP `/info`."""
    cfg = load_config()
    in_proc_host = HOST if HOST != _DEFAULT_HOST else None
    target_host = _normalize_client_host(
        host
        or in_proc_host
        or os.environ.get("REVIT_RPC_HOST")
        or cfg.get("host")
        or _DEFAULT_HOST
    )
    resolved_token = (
        token
        if token is not None
        else (os.environ.get("REVIT_RPC_TOKEN") or cfg.get("token"))
    )
    ports = [int(start_port) + i for i in range(max(1, int(count)))]
    with ThreadPoolExecutor(max_workers=len(ports)) as pool:
        futures = [
            pool.submit(probe_instance, target_host, p, resolved_token, timeout)
            for p in ports
        ]
        results = [f.result() for f in futures]
    active = [r for r in results if r is not None]
    active.sort(key=lambda item: item["port"])
    return active


def resolve_target_instance(
    target_instance,
    host=None,
    start_port=None,
    count=DEFAULT_DISCOVERY_COUNT,
    token=None,
):
    """Resolve a `--target <port|version|document_substring>` query to an active port on `host`."""
    query = str(target_instance).strip()
    if start_port is None:
        cfg = load_config()
        start_port = int(os.environ.get("REVIT_RPC_PORT") or cfg.get("port") or _DEFAULT_PORT)
    instances = discover_instances(
        host=host,
        start_port=start_port,
        count=count,
        token=token,
    )
    for inst in instances:
        if str(inst.get("port")) == query:
            return int(inst["port"])

    for inst in instances:
        ver = str(inst.get("version") or "")
        if ver and (ver == query or query.lower() in ver.lower()):
            return int(inst["port"])

    for inst in instances:
        doc_title = str(inst.get("document") or "")
        if doc_title and query.lower() in doc_title.lower():
            return int(inst["port"])

    if query.isdigit():
        return int(query)

    available = (
        ", ".join(
            f":{i['port']} (version={i.get('version') or 'unknown'}, doc={i.get('document') or 'none'})"
            for i in instances
        )
        or "none found"
    )
    raise RuntimeError(
        f"No active Revit RPC instance matching '{query}' found (available: {available})."
    )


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
        raise_for_error_envelope(response)

    return response.get("result")


def _open_rpc_request(base_url, path, body, headers, http_timeout):
    request = urllib.request.Request(
        f"{base_url}{path}",
        data=body,
        headers=headers,
        method="POST",
    )
    return urllib.request.urlopen(request, timeout=http_timeout)


def _is_connect_refused(exc):
    """
    Return True strictly when the OS refused the TCP connection during handshake
    before any request bytes were accepted. Timeouts, resets, and HTTP errors return False.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return False
    target = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(target, ConnectionRefusedError):
        return True
    if isinstance(target, TimeoutError):
        return False
    if isinstance(target, OSError):
        if getattr(target, "errno", None) == errno.ECONNREFUSED:
            return True
        if getattr(target, "winerror", None) == 10061:
            return True
    return False


def _post(
    path,
    payload,
    host=None,
    port=None,
    url=None,
    token=None,
    timeout=None,
    stream=True,
    raw_response=False,
    target_instance=None,
):
    __tracebackhide__ = True
    base_url, resolved_token = _resolve_endpoint(
        host=host,
        port=port,
        url=url,
        token=token,
        target_instance=target_instance,
    )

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

    start_to = req_payload.get("start_timeout")
    extra_pad = (float(start_to) if start_to is not None else 0.0) + 5.0
    http_timeout = float(timeout) + extra_pad if timeout is not None else None
    try:
        resp_ctx = _open_rpc_request(base_url, path, body, headers, http_timeout)
    except (urllib.error.URLError, OSError) as exc:
        if not _is_connect_refused(exc):
            raise
        if port is not None or url is not None or target_instance is not None:
            raise
        parsed = urllib.parse.urlparse(base_url)
        target_host = parsed.hostname or _DEFAULT_HOST
        base_port = parsed.port or _DEFAULT_PORT
        _runtime_info_by_url.pop(base_url, None)
        _autodetected_port_by_host.pop(target_host, None)
        scan_start = (
            min(base_port, _DEFAULT_PORT)
            if base_port - _DEFAULT_PORT < DEFAULT_DISCOVERY_COUNT and base_port >= _DEFAULT_PORT
            else base_port
        )
        instances = discover_instances(
            host=target_host,
            start_port=scan_start,
            count=DEFAULT_DISCOVERY_COUNT,
            token=resolved_token,
        )
        if not instances:
            raise
        alt_port = int(instances[0]["port"])
        _autodetected_port_by_host[target_host] = alt_port
        base_url = _format_http_base_url(target_host, alt_port)
        resp_ctx = _open_rpc_request(base_url, path, body, headers, http_timeout)

    with resp_ctx as resp:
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


class HttpTransport:
    """Synchronous HTTP/NDJSON transport targeting a workstation or tunnel `revit-rpc` endpoint."""

    def __init__(self, host=None, port=None, url=None, token=None, target_instance=None):
        self.host = host
        self.port = port
        self.url = url
        self.token = token
        self.target_instance = target_instance

    @property
    def state_key(self):
        base_url, _ = _resolve_endpoint(
            host=self.host,
            port=self.port,
            url=self.url,
            token=self.token,
            target_instance=self.target_instance,
        )
        return base_url

    def info(self):
        return get_server_info(host=self.host, port=self.port, url=self.url, token=self.token)

    def request(self, op, payload, *, timeout=None, stream=True, raw_response=False):
        path = f"/{str(op).lstrip('/')}"
        return _post(
            path,
            payload,
            host=self.host,
            port=self.port,
            url=self.url,
            token=self.token,
            timeout=timeout,
            stream=stream,
            raw_response=raw_response,
            target_instance=self.target_instance,
        )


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


def _build_wheelhouse_zip_and_sha(
    norm_deps,
    server_py_ver,
    server_platform,
    *,
    force=False,
    skip_unavailable=False,
    lockfile_path=None,
):
    if skip_unavailable and norm_deps:
        print(
            f"Staging {len(norm_deps)} .venv package(s) for remote Revit Python {server_py_ver} ({server_platform})...",
            file=sys.stderr,
            flush=True,
        )
    extra_zip_kw = {}
    if skip_unavailable:
        extra_zip_kw["skip_unavailable"] = True
    if lockfile_path is not None:
        extra_zip_kw["lockfile_path"] = lockfile_path
    dep_hash, zip_bytes, _ = ensure_cached_wheelhouse_zip(
        norm_deps,
        server_py_ver=server_py_ver,
        server_platform=server_platform,
        force=force,
        **extra_zip_kw,
    )
    if zip_bytes is None:
        return None, None, None
    return dep_hash, zip_bytes, compute_bytes_sha256(zip_bytes)


def build_initial_stage_request(
    project_root,
    state_key,
    *,
    dependencies=None,
    extra_files_map=None,
    server_runtime_info=None,
    force=False,
    skip_unavailable=False,
    lockfile=None,
    signature=None,
):
    """
    Prepare initial delta `/stage` request payload and mutable context dict shared by
    both HTTP (`stage_remote_target`) and WebSocket Hub (`ConnectedRevitSession.stage`).
    """
    prev_state = {} if force else _load_remote_state(project_root, state_key)
    prev_manifest = prev_state.get("manifest") or {}

    project_id = None
    manifest = {}
    files_b64 = {}
    abs_root = (
        os.path.abspath(project_root)
        if (project_root and os.path.isdir(project_root))
        else None
    )

    if abs_root:
        project_id = (
            f"{os.path.basename(abs_root)}-"
            f"{hashlib.sha256(abs_root.encode('utf-8')).hexdigest()[:12]}"
        )
        manifest = compute_project_manifest(abs_root)
        for rel_path, sha in manifest.items():
            if force or prev_manifest.get(rel_path) != sha:
                full_path = os.path.join(abs_root, rel_path.replace("/", os.sep))
                if not is_within_project_root(abs_root, full_path):
                    raise RuntimeError(
                        f"Refusing to stage file resolving outside project root: {rel_path!r}"
                    )
                with open(full_path, "rb") as fh:
                    files_b64[rel_path] = base64.b64encode(fh.read()).decode("ascii")

    lockfile_path = lockfile or (discover_project_lockfile(abs_root) if abs_root else None)
    if lockfile_path and not os.path.isfile(lockfile_path):
        lockfile_path = None

    sig_doc = read_project_signature_file(abs_root) if abs_root else None
    eff_signature = (
        signature
        if signature is not None
        else (sig_doc.get("signature") if isinstance(sig_doc, dict) else None)
    )

    norm_deps = normalize_dependency_list(dependencies)
    dep_hash = None
    deps_zip_b64 = None
    deps_zip_sha256 = None
    server_py_ver, server_platform = server_runtime_info or ("3.11", "win_amd64")

    if norm_deps or lockfile_path:
        extra_hash_kw = {"lockfile_path": lockfile_path} if lockfile_path else {}
        dep_hash = compute_deps_hash(
            norm_deps,
            server_py_ver,
            server_platform,
            **extra_hash_kw,
        )
        if isinstance(sig_doc, dict) and sig_doc.get("deps_zip_sha256"):
            deps_zip_sha256 = str(sig_doc["deps_zip_sha256"]).strip().lower()

        if force or (eff_signature and not deps_zip_sha256):
            _, zip_bytes, built_sha = _build_wheelhouse_zip_and_sha(
                norm_deps,
                server_py_ver,
                server_platform,
                force=bool(force),
                skip_unavailable=skip_unavailable,
                lockfile_path=lockfile_path,
            )
            deps_zip_sha256 = built_sha
            if force and zip_bytes is not None:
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
    if deps_zip_sha256 is not None:
        stage_req["deps_zip_sha256"] = deps_zip_sha256
    if eff_signature is not None:
        stage_req["signature"] = eff_signature

    ctx = {
        "project_root": project_root,
        "abs_root": abs_root,
        "state_key": state_key,
        "project_id": project_id,
        "manifest": manifest,
        "norm_deps": norm_deps,
        "lockfile_path": lockfile_path,
        "dep_hash": dep_hash,
        "deps_zip_sha256": deps_zip_sha256,
        "signature": eff_signature,
        "extra_files_map": extra_files_map or {},
        "extra_payload": extra_payload,
        "server_py_ver": server_py_ver,
        "server_platform": server_platform,
        "force": force,
        "skip_unavailable": skip_unavailable,
    }
    return stage_req, ctx


def build_retry_stage_request(resp, ctx):
    """Build the cache-miss retry `/stage` request payload with full path-containment validation."""
    manifest = ctx["manifest"]
    abs_root = ctx["abs_root"]
    retry_files_b64 = {}
    for rel_path in resp.get("missing_files") or []:
        if rel_path not in manifest or abs_root is None:
            raise RuntimeError(
                f"Remote server requested file outside manifest: {rel_path!r}"
            )
        full_path = os.path.join(abs_root, rel_path.replace("/", os.sep))
        if not is_within_project_root(abs_root, full_path):
            raise RuntimeError(
                f"Refusing to stage file resolving outside project root on retry: {rel_path!r}"
            )
        with open(full_path, "rb") as fh:
            retry_files_b64[rel_path] = base64.b64encode(fh.read()).decode("ascii")

    retry_deps_b64 = None
    deps_zip_sha256 = ctx["deps_zip_sha256"]
    if resp.get("need_deps") and (ctx["norm_deps"] or ctx["lockfile_path"]):
        _, zip_bytes, built_sha = _build_wheelhouse_zip_and_sha(
            ctx["norm_deps"],
            ctx["server_py_ver"],
            ctx["server_platform"],
            force=bool(ctx["force"]),
            skip_unavailable=ctx["skip_unavailable"],
            lockfile_path=ctx["lockfile_path"],
        )
        if zip_bytes is not None:
            retry_deps_b64 = base64.b64encode(zip_bytes).decode("ascii")
            deps_zip_sha256 = built_sha
            ctx["deps_zip_sha256"] = built_sha

    extra_payload = ctx["extra_payload"]
    retry_extra = {}
    missing_extra_list = resp.get("missing_extra_files") or []
    for logical_name in missing_extra_list:
        if logical_name not in extra_payload:
            raise RuntimeError(
                f"Remote server requested unknown extra file: {logical_name!r}"
            )
    missing_extra_set = set(missing_extra_list)
    for logical_name, abs_path in ctx["extra_files_map"].items():
        entry = dict(extra_payload[logical_name])
        if logical_name in missing_extra_set and "b64" not in entry:
            with open(abs_path, "rb") as fh:
                entry["b64"] = base64.b64encode(fh.read()).decode("ascii")
        retry_extra[logical_name] = entry

    retry_req = {
        "project_id": ctx["project_id"],
        "manifest": manifest,
        "files_b64": retry_files_b64,
        "dep_hash": ctx["dep_hash"],
        "deps_zip_b64": retry_deps_b64,
        "extra_files": retry_extra,
    }
    if deps_zip_sha256 is not None:
        retry_req["deps_zip_sha256"] = deps_zip_sha256
    if ctx["signature"] is not None:
        retry_req["signature"] = ctx["signature"]
    return retry_req


def finalize_stage_response(resp, ctx):
    """Validate final `/stage` response, persist local `remote_state.json`, and return staged paths."""
    if isinstance(resp, dict) and resp.get("status") == "error":
        raise_for_error_envelope(resp)
    if not isinstance(resp, dict) or resp.get("status") != "ok":
        raise RuntimeError(f"Remote staging failed: {resp}")

    _save_remote_state(
        ctx["project_root"],
        ctx["state_key"],
        {
            "manifest": ctx["manifest"],
            "dep_hash": ctx["dep_hash"],
            "deps_zip_sha256": ctx["deps_zip_sha256"],
            "extra_files": {k: v["sha256"] for k, v in ctx["extra_payload"].items()},
        },
    )
    return resp.get("project_dir"), resp.get("site_packages"), resp.get("files_map") or {}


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
    skip_unavailable=False,
    lockfile=None,
    signature=None,
):
    """
    Stage project source files, third-party wheelhouse dependencies, and extra input files
    onto a remote Revit server via `POST /stage` using single-roundtrip SHA-256 delta sync.
    """
    base_url, _ = _resolve_endpoint(host=host, port=port, url=url, token=token)
    stage_req, ctx = build_initial_stage_request(
        project_root,
        base_url,
        dependencies=dependencies,
        extra_files_map=extra_files_map,
        server_runtime_info=server_runtime_info,
        force=force,
        skip_unavailable=skip_unavailable,
        lockfile=lockfile,
        signature=signature,
    )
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

    if isinstance(resp, dict) and resp.get("status") == "cache_miss":
        retry_req = build_retry_stage_request(resp, ctx)
        resp = _post(
            "/stage",
            retry_req,
            host=host,
            port=port,
            url=url,
            token=token,
            stream=False,
            raw_response=True,
        )

    return finalize_stage_response(resp, ctx)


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


def exec_code(
    code,
    host=None,
    port=None,
    url=None,
    token=None,
    timeout=None,
    target_instance=None,
    remote=None,
    *,
    mode=None,
    label=None,
    start_timeout=None,
    raw_response=False,
):
    """Run raw Python source inside Revit via `POST /exec`.

    Evaluated as an expression when possible; otherwise executed as statements,
    returning the `result` global if the code defined one.
    """
    __tracebackhide__ = True
    from .deps import get_server_runtime_info, stage_venv_dependencies

    if target_instance is not None and port is None and url is None:
        in_proc_host = HOST if HOST != _DEFAULT_HOST else None
        cfg = load_config()
        target_host = (
            host
            or in_proc_host
            or os.environ.get("REVIT_RPC_HOST")
            or cfg.get("host")
            or HOST
        )
        resolved_token = (
            token
            if token is not None
            else (os.environ.get("REVIT_RPC_TOKEN") or cfg.get("token"))
        )
        port = resolve_target_instance(
            target_instance,
            host=target_host,
            token=resolved_token,
        )
        target_instance = None

    payload = {"code": code}
    if mode is not None:
        payload["mode"] = mode
    if label is not None:
        payload["label"] = label
    if start_timeout is not None:
        payload["start_timeout"] = start_timeout

    if not _is_remote_endpoint(host=host, port=port, url=url, remote=remote):
        local_ver, _ = get_local_runtime_info()
        server_ver, server_platform = get_server_runtime_info(
            host=host, port=port, url=url, token=token
        )
        paths = []
        if server_ver == local_ver:
            for p in get_client_site_packages():
                if p not in paths:
                    paths.append(p)
        else:
            venv_site_packages = stage_venv_dependencies(server_ver, server_platform)
            if venv_site_packages:
                paths.append(venv_site_packages)
        if paths:
            payload["paths"] = paths

    return _post(
        "/exec",
        payload,
        host=host,
        port=port,
        url=url,
        token=token,
        timeout=timeout,
        raw_response=raw_response,
        target_instance=target_instance,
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
    target_instance=None,
    dependencies=None,
    *,
    mode=None,
    label=None,
    start_timeout=None,
    signature=None,
    lockfile=None,
    raw_response=False,
):
    """
    Resolve and execute a `.py` script, package directory (`__main__.py`), GitHub/Forgejo repository URL,
    or installed CLI module (`is_module=True`, e.g. `pytest`) inside Revit in a single `/call` request.
    """
    __tracebackhide__ = True
    from .deps import (
        discover_venv_pypi_packages,
        ensure_dependencies,
        get_server_runtime_info,
        stage_venv_dependencies,
    )

    if target_instance is not None and port is None and url is None:
        in_proc_host = HOST if HOST != _DEFAULT_HOST else None
        cfg = load_config()
        target_host = (
            host
            or in_proc_host
            or os.environ.get("REVIT_RPC_HOST")
            or cfg.get("host")
            or HOST
        )
        resolved_token = (
            token
            if token is not None
            else (os.environ.get("REVIT_RPC_TOKEN") or cfg.get("token"))
        )
        port = resolve_target_instance(
            target_instance,
            host=target_host,
            token=resolved_token,
        )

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
    server_runtime_info = get_server_runtime_info(
        host=host, port=port, url=url, token=token
    )
    server_ver, server_platform = server_runtime_info
    explicit_deps = normalize_dependency_list(dependencies)
    extra_deps = list(explicit_deps)

    if resolved.module_name and install_deps:
        if is_remote or server_ver != local_ver:
            mod_spec = find_client_distribution_spec(resolved.module_name)
            if mod_spec and mod_spec not in extra_deps:
                extra_deps.append(mod_spec)

    declared_deps = normalize_dependency_list(list(resolved.dependencies) + extra_deps)
    eff_lockfile = lockfile or (
        discover_project_lockfile(resolved.project_root) if resolved.project_root else None
    )

    if is_remote:
        skip_unavailable = False
        if install_deps:
            if declared_deps or eff_lockfile:
                all_deps = declared_deps
            else:
                all_deps = discover_venv_pypi_packages()
                skip_unavailable = True
        else:
            all_deps = []

        stage_root = resolved.project_root or (
            os.path.dirname(resolved.entry_file) if resolved.entry_file else None
        )
        extra_stage_kw = {}
        if lockfile is not None:
            extra_stage_kw["lockfile"] = lockfile
        if signature is not None:
            extra_stage_kw["signature"] = signature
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
            skip_unavailable=skip_unavailable,
            **extra_stage_kw,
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

        call_payload = {
            "file": mapped_entry,
            "module": resolved.module_name,
            "argv": argv,
            "cli_args": mapped_args,
            "cwd": remote_proj_dir,
            "paths": paths,
            "files": remote_files_map,
        }
        if mode is not None:
            call_payload["mode"] = mode
        if label is not None:
            call_payload["label"] = label
        if start_timeout is not None:
            call_payload["start_timeout"] = start_timeout

        return _post(
            "/call",
            call_payload,
            host=host,
            port=port,
            url=url,
            token=token,
            timeout=timeout,
            raw_response=raw_response,
        )

    paths = []
    if install_deps:
        if (declared_deps or eff_lockfile) and resolved.project_root:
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
        elif not declared_deps and server_ver != local_ver:
            venv_site_packages = stage_venv_dependencies(
                server_ver,
                server_platform,
                force=force_deps,
            )
            if venv_site_packages:
                paths.append(venv_site_packages)

    for p in resolved.sys_paths:
        if p not in paths:
            paths.append(p)

    if server_ver == local_ver:
        for p in get_client_site_packages():
            if p not in paths:
                paths.append(p)

    argv = [resolved.entry_file] + list(cli_args or []) if resolved.entry_file else None
    call_payload = {
        "file": resolved.entry_file,
        "module": resolved.module_name,
        "argv": argv,
        "cli_args": list(cli_args or []),
        "cwd": resolved.project_root,
        "paths": paths,
        "files": extra_files_map,
    }
    if mode is not None:
        call_payload["mode"] = mode
    if label is not None:
        call_payload["label"] = label
    if start_timeout is not None:
        call_payload["start_timeout"] = start_timeout

    return _post(
        "/call",
        call_payload,
        host=host,
        port=port,
        url=url,
        token=token,
        timeout=timeout,
        raw_response=raw_response,
    )


def run_module(
    target,
    cli_args=None,
    host=None,
    port=None,
    url=None,
    token=None,
    timeout=None,
    **kwargs,
):
    """
    Execute a named Python module (`run_module('pytest')`) or a legacy explicit
    package directory path (`run_module('./my_pkg')`) inside Revit.
    Prefer `run(path)` for new path-based calls.
    """
    __tracebackhide__ = True
    if "is_module" not in kwargs:
        t_str = str(target or "").strip()
        kwargs["is_module"] = bool(
            is_valid_module_name(t_str) and not t_str.lower().endswith(".py")
        )
    return run(
        target,
        cli_args=cli_args,
        host=host,
        port=port,
        url=url,
        token=token,
        timeout=timeout,
        **kwargs,
    )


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
