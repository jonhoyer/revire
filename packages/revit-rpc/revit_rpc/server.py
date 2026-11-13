import base64
import builtins
import hashlib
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

from revit_wire.packaging import compute_file_sha256, get_local_runtime_info
from revit_wire.protocol import make_error_response as _wire_make_error, reject_non_json

from . import REVIT_API_AVAILABLE, ExternalEvent, IExternalEventHandler
from .loading import purge_user_modules, register_paths, run_as_main, run_named_module
from .safeguard import run_guarded
from .utils import _get_clean_traceback, ensure_valid_std_streams

HOST = "127.0.0.1"
PORT = 9001
DEFAULT_PORT_SCAN_COUNT = 10

_queue = queue.Queue()

_bridge_handler = None
_bridge_event = None
_httpd = None
_active_port = None
_server_token = None
_host_metadata = {
    "version": None,
    "document": None,
}

_interactive_namespace = {"__builtins__": builtins}


class _ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that prevents duplicate port binding on Windows so port auto-increment works reliably."""

    allow_reuse_address = sys.platform != "win32"

    def server_bind(self):
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        return super().server_bind()


def _update_host_metadata(uiapp):
    """Capture Revit version and active document title on the main thread for `/info` discovery."""
    if not REVIT_API_AVAILABLE or uiapp is None:
        return
    try:
        app = getattr(uiapp, "Application", uiapp)
        ver = getattr(app, "VersionNumber", None) or getattr(app, "VersionName", None)
        if ver is not None:
            _host_metadata["version"] = str(ver)
    except Exception:
        pass
    try:
        uidoc = getattr(uiapp, "ActiveUIDocument", None)
        doc = getattr(uidoc, "Document", None) if uidoc else None
        if doc is not None:
            _host_metadata["document"] = str(getattr(doc, "Title", None) or "") or None
        else:
            _host_metadata["document"] = None
    except Exception:
        pass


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
        project_dir = os.path.join(cache_root, "projects", safe_id)
        os.makedirs(project_dir, exist_ok=True)

        # Write newly uploaded / modified files
        for rel_path, b64_data in files_b64.items():
            norm_rel = rel_path.replace("\\", "/").lstrip("/")
            if ".." in norm_rel.split("/"):
                continue
            dest_path = os.path.join(project_dir, norm_rel.replace("/", os.sep))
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
            full = os.path.join(project_dir, norm_rel.replace("/", os.sep))
            if not os.path.isfile(full):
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
                zf.extractall(site_packages_dir)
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

    def _check_auth(self):
        expected = _server_token or os.environ.get("REVIT_RPC_TOKEN")
        if not expected:
            return True
        auth_header = self.headers.get("Authorization") or ""
        if auth_header == f"Bearer {expected}":
            return True
        self.send_response(401)
        self.end_headers()
        return False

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
        if not self._check_auth():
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
                length = int(self.headers.get("Content-Length", 0) or 0)
                if length:
                    self.rfile.read(length)
                self.send_response(404)
                self.end_headers()
        except Exception as e:
            self._respond(_make_error_response(e))

    def do_GET(self):
        if not self._check_auth():
            return
        if self.path == "/info":
            srv_port = getattr(self.server, "server_address", (None, None))[1]
            self._respond(_build_info_payload(server_port=srv_port))
            return
        self.send_response(404)
        self.end_headers()


def _cleanup_server(sender=None, args=None):
    """Gracefully shut down the server and dispose Revit handles when Revit closes."""
    global _httpd, _bridge_event, _active_port

    if _httpd is not None:
        try:
            _httpd.shutdown()
            _httpd.server_close()
        except Exception:
            pass
        _httpd = None
    _active_port = None

    if _bridge_event is not None:
        try:
            _bridge_event.Dispose()
        except Exception:
            pass
        _bridge_event = None


def _resolve_server_bind_config(host=None, port=None):
    cfg = {}
    try:
        from .client import load_config

        cfg = load_config()
    except Exception:
        cfg = {}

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


def _serve(host=None, port=None, auto_increment=True, max_port_tries=DEFAULT_PORT_SCAN_COUNT):
    global _httpd, _active_port
    try:
        httpd, bound_host, bound_port = _bind_http_server(
            host=host,
            port=port,
            auto_increment=auto_increment,
            max_port_tries=max_port_tries,
        )
        _httpd = httpd
        _active_port = bound_port
        print("Revit RPC server listening on {}:{}...".format(bound_host, bound_port))
        httpd.serve_forever(poll_interval=0.5)
    except BaseException:
        pass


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

    If `safeguard_checker` is not provided, the safeguard will default to ON
    for every request (rolling back all transactions).
    """
    global _bridge_handler, _bridge_event, _server_token
    if not REVIT_API_AVAILABLE or not uiapp:
        return False

    if token is not None:
        _server_token = token

    _update_host_metadata(uiapp)

    from . import safeguard

    safeguard.set_checker(safeguard_checker)

    if _bridge_event is None:
        _bridge_handler = RevitExecutionHandler()
        _bridge_event = ExternalEvent.Create(_bridge_handler)

    uiapp.ApplicationClosing += _cleanup_server

    threading.Thread(
        target=_serve,
        args=(host, port, auto_increment),
        daemon=True,
    ).start()
    return True

