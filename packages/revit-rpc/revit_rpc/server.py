import base64
import builtins
import io
import json
import os
import queue
import random
import shutil
import socket
import string
import sys
import tempfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from revit_wire.packaging import compute_file_sha256, get_local_runtime_info, safe_extract_zip
from revit_wire.protocol import make_error_response as _wire_make_error, reject_non_json

from . import REVIT_API_AVAILABLE, ExternalEvent, IExternalEventHandler
from .loading import purge_user_modules, register_paths, run_as_main, run_named_module
from .safeguard import run_guarded
from .utils import _get_clean_traceback, ensure_valid_std_streams

HOST = "127.0.0.1"
PORT = 9001
DEFAULT_PORT_SCAN_COUNT = 10
CONFIG_WATCH_INTERVAL = 1.0

_queue = queue.Queue()

_bridge_handler = None
_bridge_event = None
_bound_uiapp = None
_events_registered = False
_httpd = None
_active_port = None
_server_token = None
_stop_server = threading.Event()
_host_metadata = {
    "version": None,
    "document": None,
}

_interactive_namespace = {"__builtins__": builtins}


def _is_loopback_bind_host(host_str):
    h = (host_str or "").strip().lower()
    return h in ("127.0.0.1", "localhost", "::1", "[::1]")


def _get_global_config_stat_and_data(prev_sig=None, prev_cfg=None):
    """Return `(stat_sig, cfg_dict)` for global `config.json`, re-reading disk only when changed."""
    try:
        from . import client as client_mod

        cfg_path = client_mod.get_config_path(project_local=False)
        gen = getattr(client_mod, "_config_generation", 0)
        try:
            st = os.stat(cfg_path)
            sig = (st.st_mtime_ns, st.st_size, gen)
        except OSError:
            sig = (None, None, gen)
        if sig == prev_sig and prev_cfg is not None:
            return sig, prev_cfg
        data = client_mod._read_json_file(cfg_path) if sig[0] is not None else {}
        return sig, data
    except Exception:
        return None, {}


class _ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that prevents duplicate port binding on Windows and hot-reloads global `config.json`."""

    allow_reuse_address = sys.platform != "win32"

    def __init__(self, server_address, RequestHandlerClass, bind_and_activate=True):
        self._watch_config = False
        self._explicit_host = None
        self._explicit_port = None
        self._configured_target = None
        self._config_sig = None
        self._config_data = None
        self._last_config_check = 0.0
        self._rebind_requested = False
        self._stop_event = None
        self._shutdown_triggered = False
        super().__init__(server_address, RequestHandlerClass, bind_and_activate=bind_and_activate)

    def server_bind(self):
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        return super().server_bind()

    def _check_config_reload(self):
        sig, cfg = _get_global_config_stat_and_data(self._config_sig, self._config_data)
        if sig == self._config_sig and self._config_data is not None:
            return
        self._config_sig = sig
        self._config_data = cfg
        if not self._watch_config or self._rebind_requested or self._shutdown_triggered:
            return
        desired_target = _resolve_server_bind_config(
            host=self._explicit_host,
            port=self._explicit_port,
            cfg=cfg,
        )
        if self._configured_target is not None and desired_target != self._configured_target:
            self._rebind_requested = True
            self._shutdown_triggered = True
            threading.Thread(target=self.shutdown, daemon=True).start()

    def service_actions(self):
        super().service_actions()
        if not self._shutdown_triggered and (
            _stop_server.is_set() or (self._stop_event is not None and self._stop_event.is_set())
        ):
            self._shutdown_triggered = True
            threading.Thread(target=self.shutdown, daemon=True).start()
            return
        now = time.monotonic()
        if now - self._last_config_check >= CONFIG_WATCH_INTERVAL:
            self._last_config_check = now
            self._check_config_reload()


def _update_host_metadata(uiapp):
    """Capture Revit version and active document title on the main thread for `/info` discovery."""
    if not REVIT_API_AVAILABLE or uiapp is None:
        return
    app = None
    try:
        app = getattr(uiapp, "Application", uiapp)
        ver = getattr(app, "VersionNumber", None) or getattr(app, "VersionName", None)
        if ver is not None:
            _host_metadata["version"] = str(ver)
    except Exception:
        pass
    try:
        docs = getattr(app, "Documents", None) if app is not None else None
        if docs is not None and getattr(docs, "Size", 1) == 0:
            _host_metadata["document"] = None
            return
        uidoc = getattr(uiapp, "ActiveUIDocument", None)
        doc = getattr(uidoc, "Document", None) if uidoc else None
        if doc is not None and getattr(doc, "IsValidObject", True):
            _host_metadata["document"] = str(getattr(doc, "Title", None) or "") or None
        else:
            _host_metadata["document"] = None
    except Exception:
        pass


def _on_ui_state_changed(sender=None, args=None):
    """Refresh cached document metadata whenever documents are opened, switched, or closed on Revit's main thread."""
    if _bound_uiapp is not None:
        _update_host_metadata(_bound_uiapp)


def _build_info_payload(server_port=None):
    py_ver, plat = get_local_runtime_info()
    return {
        "status": "success",
        "service": "revit-rpc",
        "port": int(server_port or _active_port or PORT),
        "pid": os.getpid(),
        "version": _host_metadata.get("version"),
        "document": _host_metadata.get("document"),
        "python_version": py_ver,
        "platform": plat,
        "cache_root": get_server_cache_root(),
    }


def get_server_cache_root(override=None):
    """Return the local staging cache directory on the Revit server host."""
    if override:
        root = os.path.abspath(override)
    elif os.environ.get("REVIT_RPC_CACHE_DIR"):
        root = os.path.abspath(os.environ["REVIT_RPC_CACHE_DIR"])
    elif sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(tempfile.gettempdir(), "revit-rpc")
        root = os.path.join(base, "revit-rpc", "cache")
    else:
        root = os.path.join(tempfile.gettempdir(), "revit-rpc-cache")
    os.makedirs(root, exist_ok=True)
    return root


def _make_error_response(error, stdout="", stderr=""):
    """Create a serialisable error response without letting traceback formatting fail the caller."""
    try:
        traceback_text = _get_clean_traceback()
    except Exception:
        traceback_text = ""
    return _wire_make_error(error, stdout=stdout, stderr=stderr, traceback_text=traceback_text)


_reject_non_json = reject_non_json


def _run_code(code):
    """POST /exec semantics: try as an expression, fall back to statements."""
    try:
        compiled = compile(code, "<rpc>", "eval")
        is_expr = True
    except SyntaxError:
        compiled = compile(code, "<rpc>", "exec")
        is_expr = False

    if is_expr:
        return eval(compiled, _interactive_namespace)
    exec(compiled, _interactive_namespace)
    return _interactive_namespace.get("result")


def _setup_sys_variables(uiapp, files=None):
    """Populate SPEC.md portable builtins (`doc`, `app`, `files`) and desktop UI builtins (`uidoc`, `view`, `selection`, `__revit__`)."""
    setattr(builtins, "uidoc", None)
    setattr(builtins, "doc", None)
    setattr(builtins, "app", None)
    setattr(builtins, "files", dict(files or {}))
    setattr(builtins, "view", None)
    setattr(builtins, "selection", [])
    setattr(builtins, "__revit__", None)

    if REVIT_API_AVAILABLE and uiapp is not None:
        _update_host_metadata(uiapp)
        setattr(builtins, "__revit__", uiapp)
        setattr(builtins, "app", getattr(uiapp, "Application", uiapp))
        uidoc = getattr(uiapp, "ActiveUIDocument", None)
        setattr(builtins, "uidoc", uidoc)

        if uidoc:
            doc = uidoc.Document
            setattr(builtins, "doc", doc)
            if doc:
                setattr(builtins, "view", doc.ActiveView)
                selection = [doc.GetElement(i) for i in uidoc.Selection.GetElementIds()]
                setattr(builtins, "selection", [s for s in selection if s is not None])


class _StreamingTextIO(io.TextIOBase):
    """Writer that both buffers full output and pushes live chunks to `job.events`."""

    def __init__(self, job, stream_name):
        super().__init__()
        self._buffer = io.StringIO()
        self._job = job
        self._stream_name = stream_name

    def writable(self):
        return True

    def write(self, s):
        if not s:
            return 0
        if not isinstance(s, str):
            s = str(s)
        self._buffer.write(s)
        self._job.events.put({"event": self._stream_name, "data": s})
        return len(s)

    def flush(self):
        self._buffer.flush()

    def getvalue(self):
        return self._buffer.getvalue()


class _Job:
    def __init__(
        self,
        file=None,
        module=None,
        argv=None,
        cli_args=None,
        cwd=None,
        code=None,
        paths=None,
        files=None,
    ):
        self.file = file
        self.module = module
        self.argv = argv
        self.cli_args = cli_args
        self.cwd = cwd
        self.code = code
        self.paths = paths or []
        self.files = files or {}
        self.done = threading.Event()
        self.events = queue.Queue()
        self.response = None


_PYTHON_ENV_VARS = ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP")


class _SanitizedPythonEnv:
    """Temporarily clear host PYTHONHOME/PYTHONPATH/PYTHONSTARTUP during script execution so child Python subprocesses start cleanly."""

    def __enter__(self):
        self._saved = {}
        for key in _PYTHON_ENV_VARS:
            if key in os.environ:
                self._saved[key] = os.environ.pop(key)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        for key in _PYTHON_ENV_VARS:
            if key in self._saved:
                os.environ[key] = self._saved[key]
            else:
                os.environ.pop(key, None)
        return False


def _execute_job(job, uiapp):
    ensure_valid_std_streams()
    _setup_sys_variables(uiapp, files=job.files)
    doc = getattr(builtins, "doc", None)

    stdout_capture = _StreamingTextIO(job, "stdout")
    stderr_capture = _StreamingTextIO(job, "stderr")
    old_stdout, old_stderr = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = stdout_capture, stderr_capture

    try:
        def call():
            if job.paths:
                register_paths(job.paths)
            if job.module is not None:
                return run_named_module(job.module, cli_args=job.cli_args, cwd=job.cwd)
            if job.code is not None:
                return _run_code(job.code)
            return run_as_main(job.file, argv=job.argv, cwd=job.cwd)

        with _SanitizedPythonEnv():
            result, warning = run_guarded(doc, uiapp, call)
        json.dumps(result, default=_reject_non_json)

        response = {
            "status": "success",
            "result": result,
            "stdout": stdout_capture.getvalue(),
            "stderr": stderr_capture.getvalue(),
        }
        if warning:
            response["warning"] = warning
        return response

    except BaseException as e:
        return _make_error_response(
            e,
            stdout=stdout_capture.getvalue(),
            stderr=stderr_capture.getvalue(),
        )

    finally:
        sys.stdout, sys.stderr = old_stdout, old_stderr


def _run_job(job, uiapp):
    """Run a job to completion. Never raises - nothing may escape into Revit's ExternalEvent."""
    try:
        job.response = _execute_job(job, uiapp)
    except BaseException as e:
        job.response = _make_error_response(e)
    finally:
        job.done.set()
        job.events.put({"event": "done", "response": job.response})


def _dispatch(
    file=None,
    module=None,
    argv=None,
    cli_args=None,
    cwd=None,
    code=None,
    paths=None,
    files=None,
    timeout=None,
    stream=False,
):
    job = _Job(
        file=file,
        module=module,
        argv=argv,
        cli_args=cli_args,
        cwd=cwd,
        code=code,
        paths=paths,
        files=files,
    )

    if _bridge_event is not None:
        _queue.put(job)
        _bridge_event.Raise()
        if stream:
            return job
        if job.done.wait(timeout=timeout):
            return job.response
        return _make_error_response(TimeoutError("Timed out waiting for Revit's main thread"))

    if stream:
        threading.Thread(target=_run_job, args=(job, None), daemon=True).start()
        return job

    _run_job(job, None)
    return job.response


def _is_safe_subpath(base_dir, candidate_path):
    base = os.path.abspath(base_dir)
    dest = os.path.abspath(candidate_path)
    try:
        common = os.path.commonpath([base, dest])
    except ValueError:
        return False
    return os.path.normcase(common) == os.path.normcase(base)


def _handle_stage_request(payload):
    """
    Process an incremental content-addressed remote staging request (`POST /stage`).
    Verifies project files against `manifest`, extracts `deps_zip_b64` if needed,
    stages any `extra_files`, and reports `cache_miss` if any expected hashes are absent.
    """
    cache_root = get_server_cache_root()
    project_id = payload.get("project_id")
    manifest = payload.get("manifest") or {}
    files_b64 = payload.get("files_b64") or {}
    dep_hash = payload.get("dep_hash")
    deps_zip_b64 = payload.get("deps_zip_b64")
    extra_files = payload.get("extra_files") or {}

    project_dir = None
    missing_files = []

    if project_id:
        safe_id = "".join(c for c in str(project_id) if c.isalnum() or c in ("-", "_"))[:64] or "default"
        project_dir = os.path.abspath(os.path.join(cache_root, "projects", safe_id))
        os.makedirs(project_dir, exist_ok=True)

        # Write newly uploaded / modified files
        for rel_path, b64_data in files_b64.items():
            norm_rel = rel_path.replace("\\", "/").lstrip("/")
            if not norm_rel or ".." in norm_rel.split("/"):
                continue
            dest_path = os.path.abspath(os.path.join(project_dir, norm_rel.replace("/", os.sep)))
            if not _is_safe_subpath(project_dir, dest_path):
                continue
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with open(dest_path, "wb") as fh:
                fh.write(base64.b64decode(b64_data))

        # Remove stale files not in manifest
        expected_rels = {k.replace("\\", "/").lstrip("/") for k in manifest}
        for root, dirs, fnames in os.walk(project_dir, topdown=False):
            for fname in fnames:
                full = os.path.join(root, fname)
                rel = os.path.relpath(full, project_dir).replace("\\", "/")
                if rel not in expected_rels:
                    try:
                        os.remove(full)
                    except OSError:
                        pass

        # Verify all manifest files exist with matching SHA-256
        for rel_path, expected_sha in manifest.items():
            norm_rel = rel_path.replace("\\", "/").lstrip("/")
            full = os.path.abspath(os.path.join(project_dir, norm_rel.replace("/", os.sep)))
            if not _is_safe_subpath(project_dir, full) or not os.path.isfile(full):
                missing_files.append(rel_path)
            else:
                actual_sha = compute_file_sha256(full)
                if actual_sha != expected_sha:
                    missing_files.append(rel_path)

    site_packages_dir = None
    need_deps = False
    if dep_hash:
        safe_dep = "".join(c for c in str(dep_hash) if c.isalnum())[:64]
        dep_dir = os.path.join(cache_root, "deps", safe_dep)
        site_packages_dir = os.path.join(dep_dir, "site-packages")
        marker = os.path.join(dep_dir, ".complete")

        if deps_zip_b64:
            if os.path.isdir(site_packages_dir):
                shutil.rmtree(site_packages_dir, ignore_errors=True)
            os.makedirs(site_packages_dir, exist_ok=True)
            zip_bytes = base64.b64decode(deps_zip_b64)
            with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                safe_extract_zip(zf, site_packages_dir)
            with open(marker, "w", encoding="utf-8") as mf:
                mf.write(safe_dep)

        if not os.path.isfile(marker) or not os.path.isdir(site_packages_dir):
            need_deps = True

    files_map = {}
    missing_extra = []
    for logical_name, meta in extra_files.items():
        file_sha = meta.get("sha256", "")
        filename = os.path.basename(meta.get("filename") or logical_name)
        b64_content = meta.get("b64")
        safe_sha = "".join(c for c in str(file_sha) if c.isalnum())[:64]
        target_dir = os.path.join(cache_root, "files", safe_sha)
        target_path = os.path.join(target_dir, filename)

        if b64_content:
            os.makedirs(target_dir, exist_ok=True)
            with open(target_path, "wb") as fh:
                fh.write(base64.b64decode(b64_content))

        if not os.path.isfile(target_path) or compute_file_sha256(target_path) != file_sha:
            missing_extra.append(logical_name)
        else:
            files_map[logical_name] = target_path

    if missing_files or need_deps or missing_extra:
        return {
            "status": "cache_miss",
            "missing_files": missing_files,
            "need_deps": need_deps,
            "missing_extra_files": missing_extra,
        }

    return {
        "status": "ok",
        "project_dir": project_dir,
        "site_packages": site_packages_dir,
        "files_map": files_map,
    }


class RevitExecutionHandler(IExternalEventHandler):
    __namespace__ = "".join(random.choices(string.ascii_letters, k=10))

    def Execute(self, app):
        while True:
            try:
                job = _queue.get_nowait()
            except queue.Empty:
                break
            _run_job(job, app)

    def GetName(self):
        return "Revit RPC Execution Handler"


class _RPCHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _drain_body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length > 0:
            try:
                self.rfile.read(length)
            except Exception:
                pass

    def _check_auth_status(self):
        """Return `(authorized, used_token)`."""
        srv_cfg = getattr(self.server, "_config_data", None)
        if srv_cfg is None:
            _, srv_cfg = _get_global_config_stat_and_data()
        cfg_token = srv_cfg.get("token") if isinstance(srv_cfg, dict) else None
        expected = _server_token or os.environ.get("REVIT_RPC_TOKEN") or cfg_token
        if not expected:
            return True, False
        auth_header = self.headers.get("Authorization") or ""
        if auth_header == f"Bearer {expected}":
            return True, True
        return False, False

    @staticmethod
    def _extract_host_name(host_header):
        h = (host_header or "").strip()
        if not h:
            return ""
        if h.startswith("["):
            end = h.find("]")
            return h[: end + 1].lower() if end != -1 else h.lower()
        return h.split(":", 1)[0].strip().lower()

    def _check_request_guards(self, require_json_post=False):
        # 1. Reject cross-origin browser requests (CSRF / drive-by RCE protection)
        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        origin = (self.headers.get("Origin") or "").strip()
        if sec_fetch_site == "cross-site" or (require_json_post and origin):
            self._drain_body()
            self._respond(
                {"status": "error", "error": "Cross-origin browser requests are forbidden."},
                status_code=403,
            )
            return False

        # 2. Enforce Bearer token authentication when configured
        auth_ok, used_token = self._check_auth_status()
        if not auth_ok:
            self._drain_body()
            self.send_response(401)
            self.end_headers()
            return False

        # 3. Block DNS-rebinding attacks when bound to loopback without a Bearer token
        srv_addr = getattr(self.server, "server_address", ("127.0.0.1", PORT))
        bound_host = srv_addr[0] if isinstance(srv_addr, tuple) else "127.0.0.1"
        if not used_token and _is_loopback_bind_host(str(bound_host)):
            req_host = self._extract_host_name(self.headers.get("Host"))
            if req_host and not _is_loopback_bind_host(req_host):
                self._drain_body()
                self._respond(
                    {"status": "error", "error": f"Forbidden Host header '{req_host}' on loopback server."},
                    status_code=403,
                )
                return False

        # 4. Require Content-Type: application/json on POST endpoints (forces CORS preflight in browsers)
        if require_json_post:
            media_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                self._drain_body()
                self._respond(
                    {"status": "error", "error": "Content-Type must be application/json."},
                    status_code=415,
                )
                return False

        return True

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b""
        return json.loads(raw.decode("utf-8")) if raw else {}

    def _respond(self, payload, status_code=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _stream_job(self, job, timeout=None):
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        start_time = time.monotonic()
        while True:
            remaining = None
            if timeout is not None:
                elapsed = time.monotonic() - start_time
                remaining = max(0.0, float(timeout) - elapsed)
                if remaining <= 0.0:
                    err_resp = _make_error_response(
                        TimeoutError("Timed out waiting for Revit execution to complete")
                    )
                    line = json.dumps({"event": "done", "response": err_resp}) + "\n"
                    self.wfile.write(line.encode("utf-8"))
                    self.wfile.flush()
                    break

            wait_slice = 15.0 if remaining is None else min(15.0, remaining)
            try:
                evt = job.events.get(timeout=wait_slice)
                line = json.dumps(evt) + "\n"
                self.wfile.write(line.encode("utf-8"))
                self.wfile.flush()
                if evt.get("event") == "done":
                    break
            except queue.Empty:
                if timeout is not None and (time.monotonic() - start_time) >= float(timeout):
                    continue
                # Emit heartbeat ping to keep SSH/HTTP tunnels alive during quiet stretches
                ping_line = json.dumps({"event": "ping"}) + "\n"
                self.wfile.write(ping_line.encode("utf-8"))
                self.wfile.flush()

    def do_POST(self):
        if not self._check_request_guards(require_json_post=True):
            return
        try:
            if self.path == "/call":
                request = self._read_json()
                want_stream = bool(request.get("stream")) or (
                    "application/x-ndjson" in (self.headers.get("Accept") or "")
                )
                timeout = request.get("timeout")
                dispatched = _dispatch(
                    file=request.get("file"),
                    module=request.get("module"),
                    argv=request.get("argv"),
                    cli_args=request.get("cli_args"),
                    cwd=request.get("cwd"),
                    code=request.get("code"),
                    paths=request.get("paths") or [],
                    files=request.get("files") or {},
                    timeout=timeout,
                    stream=want_stream,
                )
                if want_stream:
                    self._stream_job(dispatched, timeout=timeout)
                else:
                    self._respond(dispatched)
            elif self.path == "/exec":
                request = self._read_json()
                want_stream = bool(request.get("stream")) or (
                    "application/x-ndjson" in (self.headers.get("Accept") or "")
                )
                timeout = request.get("timeout")
                dispatched = _dispatch(
                    code=request.get("code", ""),
                    paths=request.get("paths") or [],
                    timeout=timeout,
                    stream=want_stream,
                )
                if want_stream:
                    self._stream_job(dispatched, timeout=timeout)
                else:
                    self._respond(dispatched)
            elif self.path == "/stage":
                request = self._read_json()
                self._respond(_handle_stage_request(request))
            elif self.path == "/info":
                self._read_json()
                srv_port = getattr(self.server, "server_address", (None, None))[1]
                self._respond(_build_info_payload(server_port=srv_port))
            else:
                self._drain_body()
                self.send_response(404)
                self.end_headers()
        except Exception as e:
            self._respond(_make_error_response(e))

    def do_GET(self):
        if not self._check_request_guards(require_json_post=False):
            return
        if self.path == "/info":
            srv_port = getattr(self.server, "server_address", (None, None))[1]
            self._respond(_build_info_payload(server_port=srv_port))
            return
        self.send_response(404)
        self.end_headers()


def _cleanup_server(sender=None, args=None):
    """Gracefully shut down the server and dispose Revit handles when Revit closes."""
    global _httpd, _bridge_event, _active_port, _bound_uiapp, _events_registered

    _stop_server.set()
    if _httpd is not None:
        try:
            _httpd.shutdown()
            _httpd.server_close()
        except Exception:
            pass
        _httpd = None
    _active_port = None

    if _bound_uiapp is not None and _events_registered:
        from . import safeguard

        app = getattr(_bound_uiapp, "Application", None)
        for target_obj, attr, handler in (
            (_bound_uiapp, "ViewActivated", _on_ui_state_changed),
            (app, "DocumentOpened", _on_ui_state_changed),
            (app, "DocumentClosed", _on_ui_state_changed),
            (app, "FailuresProcessing", safeguard._on_failures_processing),
        ):
            if target_obj is not None:
                try:
                    ev = getattr(target_obj, attr)
                    ev -= handler
                except Exception:
                    pass
        _events_registered = False
    _bound_uiapp = None

    if _bridge_event is not None:
        try:
            _bridge_event.Dispose()
        except Exception:
            pass
        _bridge_event = None


def _resolve_server_bind_config(host=None, port=None, cfg=None):
    if cfg is None:
        _, cfg = _get_global_config_stat_and_data()

    h = host or os.environ.get("REVIT_RPC_HOST") or cfg.get("host") or HOST
    raw_port = port or os.environ.get("REVIT_RPC_PORT") or cfg.get("port") or PORT
    return str(h), int(raw_port)


def _bind_http_server(host=None, port=None, auto_increment=True, max_port_tries=DEFAULT_PORT_SCAN_COUNT):
    """Bind `_ExclusiveThreadingHTTPServer`, automatically incrementing the port if already in use."""
    h, base_port = _resolve_server_bind_config(host=host, port=port)
    tries = max(1, int(max_port_tries)) if auto_increment else 1
    last_err = None
    for offset in range(tries):
        candidate_port = base_port + offset
        try:
            httpd = _ExclusiveThreadingHTTPServer((h, candidate_port), _RPCHandler)
            httpd.daemon_threads = True
            return httpd, h, candidate_port
        except OSError as exc:
            last_err = exc
    raise last_err or OSError(f"Failed to bind Revit RPC server on {h}:{base_port}")


def _serve(
    host=None,
    port=None,
    auto_increment=True,
    max_port_tries=DEFAULT_PORT_SCAN_COUNT,
    stop_event=None,
    poll_interval=0.5,
):
    global _httpd, _active_port
    sig, cfg = _get_global_config_stat_and_data()
    configured_target = _resolve_server_bind_config(host=host, port=port, cfg=cfg)

    try:
        httpd, bound_host, bound_port = _bind_http_server(
            host=configured_target[0],
            port=configured_target[1],
            auto_increment=auto_increment,
            max_port_tries=max_port_tries,
        )
    except BaseException:
        return

    while True:
        httpd._watch_config = True
        httpd._explicit_host = host
        httpd._explicit_port = port
        httpd._configured_target = configured_target
        httpd._config_sig = sig
        httpd._config_data = cfg
        httpd._stop_event = stop_event
        httpd._last_config_check = time.monotonic()

        _httpd = httpd
        _active_port = bound_port
        print("Revit RPC server listening on {}:{}...".format(bound_host, bound_port))
        if not _is_loopback_bind_host(bound_host) and not (
            _server_token or os.environ.get("REVIT_RPC_TOKEN") or cfg.get("token")
        ):
            print(
                "WARNING: Revit RPC server is listening on non-loopback address {}:{} without a Bearer token. "
                "Consider setting one via 'python -m revit_rpc config set token <secret>'.".format(
                    bound_host, bound_port
                ),
                file=sys.stderr,
            )

        try:
            httpd.serve_forever(poll_interval=poll_interval)
        except BaseException:
            try:
                httpd.server_close()
            except Exception:
                pass
            break

        rebind = getattr(httpd, "_rebind_requested", False)
        try:
            httpd.server_close()
        except Exception:
            pass

        if not rebind or _stop_server.is_set() or (stop_event is not None and stop_event.is_set()):
            if _httpd is httpd:
                _httpd = None
                _active_port = None
            break

        sig, cfg = _get_global_config_stat_and_data()
        desired_target = _resolve_server_bind_config(host=host, port=port, cfg=cfg)
        try:
            new_httpd, new_bound_host, new_bound_port = _bind_http_server(
                host=desired_target[0],
                port=desired_target[1],
                auto_increment=auto_increment,
                max_port_tries=max_port_tries,
            )
            httpd = new_httpd
            bound_host = new_bound_host
            bound_port = new_bound_port
            configured_target = desired_target
        except OSError as exc:
            print(
                "WARNING: Failed to rebind Revit RPC server to {}:{} ({}); keeping {}:{}.".format(
                    desired_target[0], desired_target[1], exc, bound_host, bound_port
                ),
                file=sys.stderr,
            )
            try:
                httpd, bound_host, bound_port = _bind_http_server(
                    host=bound_host,
                    port=bound_port,
                    auto_increment=auto_increment,
                    max_port_tries=max_port_tries,
                )
                configured_target = desired_target
            except OSError:
                if _httpd is httpd:
                    _httpd = None
                    _active_port = None
                break


def start_background_server(
    uiapp,
    host=None,
    port=None,
    safeguard_checker=None,
    token=None,
    auto_increment=True,
):
    """
    Start the RPC server on a background thread inside Revit.

    `safeguard_checker` may be a zero-argument callable returning a `bool` or a static `bool`:
      - `None` or `True`: safeguard ON (rolls back all transactions after each call).
      - `False`: safeguard OFF (assimilates committed transactions into a single Undo step).
    """
    global _bridge_handler, _bridge_event, _server_token, _bound_uiapp, _events_registered
    if not REVIT_API_AVAILABLE or not uiapp:
        return False

    _stop_server.clear()
    _bound_uiapp = uiapp
    if token is not None:
        _server_token = token

    _update_host_metadata(uiapp)

    from . import safeguard

    safeguard.set_checker(safeguard_checker)

    if _bridge_event is None:
        _bridge_handler = RevitExecutionHandler()
        _bridge_event = ExternalEvent.Create(_bridge_handler)

    if not _events_registered:
        try:
            uiapp.ApplicationClosing += _cleanup_server
        except Exception:
            pass
        app = getattr(uiapp, "Application", None)
        for target_obj, attr, handler in (
            (uiapp, "ViewActivated", _on_ui_state_changed),
            (app, "DocumentOpened", _on_ui_state_changed),
            (app, "DocumentClosed", _on_ui_state_changed),
            (app, "FailuresProcessing", safeguard._on_failures_processing),
        ):
            if target_obj is not None:
                try:
                    ev = getattr(target_obj, attr)
                    ev += handler
                except Exception:
                    pass
        _events_registered = True

    threading.Thread(
        target=_serve,
        args=(host, port, auto_increment),
        daemon=True,
    ).start()
    return True
