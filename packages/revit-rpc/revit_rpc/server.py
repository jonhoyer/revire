import base64
import builtins
from datetime import datetime, timezone
import hmac
import io
import json
import os
import queue
import random
import shutil
import socket
import socketserver
import string
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from revit_wire.packaging import (
    compute_bytes_sha256,
    compute_file_sha256,
    get_local_runtime_info,
    safe_extract_zip,
)
from revit_wire.protocol import (
    PolicyViolationError,
    RevitUIBusyError,
    SignatureVerificationError,
    make_error_response as _wire_make_error,
    make_success_response as _wire_make_success,
    reject_non_json,
)
from revit_wire.signing import canonicalize_bundle_manifest, verify_bytes_es256

from . import REVIT_API_AVAILABLE, ExternalEvent, IExternalEventHandler
from .loading import register_paths, run_as_main, run_named_module
from .safeguard import normalize_execution_mode, run_guarded
from .utils import _get_clean_traceback, ensure_valid_std_streams

HOST = "127.0.0.1"
PORT = 9001
DEFAULT_PORT_SCAN_COUNT = 10
CONFIG_WATCH_INTERVAL = 1.0

_queue = queue.Queue()
_startup_lock = threading.Lock()
_jobs_lock = threading.Lock()
_active_jobs = {}
_verified_staged_roots = set()

_bridge_handler = None
_bridge_event = None
_bound_uiapp = None
_events_registered = False
_httpd = None
_active_port = None
_server_token = None
_last_startup_error = None
_in_flight_startup = None
_stop_server = threading.Event()

_host_policy = {}
_execution_guard = None
_signature_verifier = None
_state_listener = None

_host_metadata = {
    "version": None,
    "document": None,
    "active_document": None,
    "open_documents": [],
    "last_focused_utc": None,
}

_interactive_namespace = {"__builtins__": builtins}


def _utc_now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def set_host_policy(
    policy=None,
    *,
    execution_guard=None,
    signature_verifier=None,
    state_listener=None,
):
    """Register immutable host policy and C# runtime callbacks (or reset when `None`)."""
    global _host_policy, _execution_guard, _signature_verifier, _state_listener
    _host_policy = dict(policy) if isinstance(policy, dict) else {}
    _execution_guard = execution_guard
    _signature_verifier = signature_verifier
    _state_listener = state_listener


def _reset_host_policy_for_tests():
    """Clear host policy, callbacks, and verified staged roots for unit tests."""
    set_host_policy(None)
    _verified_staged_roots.clear()


def _get_nested_dict(mapping, key):
    if isinstance(mapping, dict):
        sub = mapping.get(key)
        if isinstance(sub, dict):
            return sub
    return {}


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


def _is_http_server_enabled(cfg=None):
    """Return whether the local HTTP listener is enabled (defaults to True unless disabled in config/policy)."""
    if cfg is None:
        _, cfg = _get_global_config_stat_and_data()
    pol_srv = _get_nested_dict(_host_policy, "server")
    if "enabled" in pol_srv and pol_srv["enabled"] is not None:
        return bool(pol_srv["enabled"])
    cfg_srv = _get_nested_dict(cfg, "server")
    if "enabled" in cfg_srv and cfg_srv["enabled"] is not None:
        return bool(cfg_srv["enabled"])
    return True


def _get_effective_security_policy(cfg=None):
    """Resolve merged `security` settings, giving immutable `_host_policy` precedence over user `config.json`."""
    if cfg is None:
        _, cfg = _get_global_config_stat_and_data()
    cfg_sec = _get_nested_dict(cfg, "security")
    pol_sec = _get_nested_dict(_host_policy, "security")

    allow_adhoc = True
    if "allow_adhoc_exec" in cfg_sec and cfg_sec["allow_adhoc_exec"] is not None:
        allow_adhoc = bool(cfg_sec["allow_adhoc_exec"])
    if "allow_adhoc_exec" in pol_sec and pol_sec["allow_adhoc_exec"] is not None:
        allow_adhoc = bool(pol_sec["allow_adhoc_exec"])

    write_policy = str(
        pol_sec.get("write_policy")
        or cfg_sec.get("write_policy")
        or "allow"
    ).strip().lower()
    if write_policy not in ("allow", "confirm", "deny"):
        write_policy = "allow"

    package_policy = str(
        pol_sec.get("package_policy")
        or cfg_sec.get("package_policy")
        or "allow"
    ).strip().lower()
    if package_policy not in ("allow", "signed_only", "stdlib_only"):
        package_policy = "allow"

    raw_keys = (
        pol_sec.get("trusted_public_keys")
        if "trusted_public_keys" in pol_sec and pol_sec["trusted_public_keys"] is not None
        else cfg_sec.get("trusted_public_keys")
    )
    trusted_keys = [str(k).strip() for k in (raw_keys or []) if str(k).strip()]

    return {
        "allow_adhoc_exec": allow_adhoc,
        "write_policy": write_policy,
        "package_policy": package_policy,
        "trusted_public_keys": trusted_keys,
    }


def _get_effective_server_token(cfg=None):
    """Resolve the active server Bearer token from `_host_policy`, `_server_token`, `REVIT_RPC_TOKEN`, or `cfg`."""
    pol_srv = _get_nested_dict(_host_policy, "server")
    pol_tok = pol_srv.get("token")
    cfg_srv = _get_nested_dict(cfg, "server")
    cfg_tok = (
        cfg_srv.get("token")
        if cfg_srv.get("token") is not None
        else (cfg.get("token") if isinstance(cfg, dict) else None)
    )
    raw = (
        pol_tok
        if pol_tok is not None
        else (_server_token or os.environ.get("REVIT_RPC_TOKEN") or cfg_tok or "")
    )
    tok = str(raw).strip()
    return tok or None


def _resolve_server_bind_config(host=None, port=None, cfg=None):
    """
    Resolve desired server `(bind_host, port)`.
    Uses `_host_policy`, explicit `host=`, `REVIT_RPC_BIND_HOST`, `cfg['server']['bind_host']` / `cfg['bind_host']`, then `127.0.0.1`.
    Never reads client-side `REVIT_RPC_HOST` or `cfg['host']`.
    """
    if cfg is None:
        _, cfg = _get_global_config_stat_and_data()

    pol_srv = _get_nested_dict(_host_policy, "server")
    cfg_srv = _get_nested_dict(cfg, "server")

    h = (
        pol_srv.get("bind_host")
        or host
        or os.environ.get("REVIT_RPC_BIND_HOST")
        or cfg_srv.get("bind_host")
        or (cfg.get("bind_host") if isinstance(cfg, dict) else None)
        or HOST
    )
    raw_port = (
        pol_srv.get("port")
        or port
        or os.environ.get("REVIT_RPC_PORT")
        or cfg_srv.get("port")
        or (cfg.get("port") if isinstance(cfg, dict) else None)
        or PORT
    )
    return str(h).strip(), int(raw_port)


def _resolve_effective_bind_target(host=None, port=None, cfg=None):
    """
    Apply mandatory non-loopback authentication policy:
    if the desired bind address is non-loopback and no Bearer token is configured,
    downgrade to `127.0.0.1` and report the rejected address.
    Returns `(effective_host, effective_port, rejected_unauth_host)`.
    """
    if cfg is None:
        _, cfg = _get_global_config_stat_and_data()
    desired_host, desired_port = _resolve_server_bind_config(host=host, port=port, cfg=cfg)
    if not _is_loopback_bind_host(desired_host) and not _get_effective_server_token(cfg):
        return "127.0.0.1", desired_port, desired_host
    return desired_host, desired_port, None


class _ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that prevents duplicate port binding on Windows and hot-reloads global `config.json`."""

    allow_reuse_address = sys.platform != "win32"

    def __init__(self, server_address, RequestHandlerClass, bind_and_activate=True):
        self._watch_config = False
        self._explicit_host = None
        self._explicit_port = None
        self._effective_target = None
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
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host or "127.0.0.1")
        self.server_port = int(port)

    def _trigger_rebind(self):
        if not self._watch_config or self._rebind_requested or self._shutdown_triggered:
            return
        self._rebind_requested = True
        self._shutdown_triggered = True
        threading.Thread(target=self.shutdown, daemon=True).start()

    def _check_config_reload(self):
        sig, cfg = _get_global_config_stat_and_data(self._config_sig, self._config_data)
        if sig == self._config_sig and self._config_data is not None:
            return
        self._config_sig = sig
        self._config_data = cfg
        if not self._watch_config or self._rebind_requested or self._shutdown_triggered:
            return

        eff_host, eff_port, rejected = _resolve_effective_bind_target(
            host=self._explicit_host,
            port=self._explicit_port,
            cfg=cfg,
        )
        if rejected is not None:
            print(
                f"ERROR: Refusing to bind Revit RPC server on non-loopback address {rejected} "
                "without a Bearer token; using 127.0.0.1 instead.",
                file=sys.stderr,
            )

        desired_effective = (eff_host, eff_port)
        actual_bound_host = str(self.server_address[0])
        # Trigger rebind if effective target changed OR if currently on non-loopback without a token
        if (
            (self._effective_target is not None and desired_effective != self._effective_target)
            or (not _is_loopback_bind_host(actual_bound_host) and not _get_effective_server_token(cfg))
        ):
            self._trigger_rebind()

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
    """Capture Revit version, active document, and open non-linked documents on the main thread."""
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
            _host_metadata["active_document"] = None
            _host_metadata["open_documents"] = []
            _host_metadata["last_focused_utc"] = _utc_now_iso()
            return

        uidoc = getattr(uiapp, "ActiveUIDocument", None)
        doc = getattr(uidoc, "Document", None) if uidoc else None
        active_title = None
        if doc is not None and getattr(doc, "IsValidObject", True):
            active_title = str(getattr(doc, "Title", None) or "") or None

        open_titles = []
        if docs is not None:
            try:
                for d in docs:
                    if d is None or not getattr(d, "IsValidObject", True):
                        continue
                    if getattr(d, "IsLinked", False):
                        continue
                    t = str(getattr(d, "Title", None) or "").strip()
                    if t and t not in open_titles:
                        open_titles.append(t)
            except TypeError:
                pass
        if active_title and active_title not in open_titles:
            open_titles.append(active_title)

        _host_metadata["document"] = active_title
        _host_metadata["active_document"] = active_title
        _host_metadata["open_documents"] = open_titles
        _host_metadata["last_focused_utc"] = _utc_now_iso()
    except Exception:
        pass


def get_session_state_snapshot(extra=None):
    """Build a serialisable `session_state` dictionary describing the current Revit runtime."""
    from . import safeguard

    py_ver, plat = get_local_runtime_info()
    state = {
        "type": "session_state",
        "pid": os.getpid(),
        "version": _host_metadata.get("version"),
        "python_version": py_ver,
        "platform": plat,
        "active_document": _host_metadata.get("active_document") or _host_metadata.get("document"),
        "open_documents": list(_host_metadata.get("open_documents") or []),
        "safeguard_armed": bool(safeguard.is_enabled()),
        "last_focused_utc": _host_metadata.get("last_focused_utc") or _utc_now_iso(),
    }
    if isinstance(extra, dict):
        state.update(extra)
    return state


def _on_ui_state_changed(sender=None, args=None):
    """Refresh cached document metadata whenever documents are opened, switched, or closed on Revit's main thread."""
    if _bound_uiapp is not None:
        _update_host_metadata(_bound_uiapp)
    listener = _state_listener
    if callable(listener):
        try:
            listener(get_session_state_snapshot())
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
        "active_document": _host_metadata.get("active_document") or _host_metadata.get("document"),
        "open_documents": list(_host_metadata.get("open_documents") or []),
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
    _interactive_namespace.pop("result", None)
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
        mode=None,
        label=None,
        job_id=None,
    ):
        self.job_id = str(job_id or f"job_{uuid.uuid4().hex[:16]}")
        self.file = file
        self.module = module
        self.argv = argv
        self.cli_args = cli_args
        self.cwd = cwd
        self.code = code
        self.paths = paths or []
        self.files = files or {}
        self.mode = normalize_execution_mode(mode)
        self.label = str(label) if label is not None else None
        self.started = threading.Event()
        self.done = threading.Event()
        self.events = queue.Queue()
        self.response = None
        self._state_lock = threading.Lock()
        self._state = "queued"  # "queued" -> "running" | "cancelled"

    def try_start(self):
        """Atomically transition from `'queued'` to `'running'`. Returns False if cancelled."""
        with self._state_lock:
            if self._state != "queued":
                return False
            self._state = "running"
            self.started.set()
            return True

    def try_cancel(
        self,
        reason="Timed out waiting in queue before Revit started execution; job cancelled.",
        error=None,
    ):
        """Atomically cancel a still-queued job before execution starts. Returns True if cancelled."""
        with self._state_lock:
            if self._state != "queued":
                return False
            self._state = "cancelled"
            err_obj = error if error is not None else TimeoutError(reason)
            self.response = _make_error_response(err_obj)
            self.done.set()
            self.events.put({"event": "done", "response": self.response})
            return True


def cancel_job(job_id, reason="Job cancelled by remote caller before Revit started execution."):
    """Cancel an in-queue job by `job_id` if Revit has not started executing it yet."""
    if not job_id:
        return False
    with _jobs_lock:
        job = _active_jobs.get(str(job_id))
    if job is None:
        return False
    cancelled = job.try_cancel(reason=reason)
    if cancelled:
        with _jobs_lock:
            _active_jobs.pop(str(job_id), None)
    return cancelled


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
                res = run_named_module(job.module, cli_args=job.cli_args, cwd=job.cwd)
            elif job.code is not None:
                res = _run_code(job.code)
            else:
                res = run_as_main(job.file, argv=job.argv, cwd=job.cwd)
            json.dumps(res, default=_reject_non_json)
            return res

        guard_cb = _execution_guard
        with _SanitizedPythonEnv():
            if callable(guard_cb):
                guard_meta = guard_cb(uiapp, doc, job.mode, job.label or "", call)
                if not isinstance(guard_meta, dict):
                    guard_meta = dict(guard_meta)
                return _wire_make_success(
                    result=guard_meta.get("result"),
                    stdout=stdout_capture.getvalue(),
                    stderr=stderr_capture.getvalue(),
                    warning=guard_meta.get("warning"),
                    committed=guard_meta.get("committed"),
                    rolled_back_by_safeguard=guard_meta.get("rolled_back_by_safeguard"),
                    changes=guard_meta.get("changes"),
                    warnings=guard_meta.get("warnings"),
                )

            if job.mode is not None:
                guard_meta = run_guarded(
                    doc,
                    uiapp,
                    call,
                    mode=job.mode,
                    label=job.label,
                    return_meta=True,
                )
                return _wire_make_success(
                    result=guard_meta.get("result"),
                    stdout=stdout_capture.getvalue(),
                    stderr=stderr_capture.getvalue(),
                    warning=guard_meta.get("warning"),
                    committed=guard_meta.get("committed"),
                    rolled_back_by_safeguard=guard_meta.get("rolled_back_by_safeguard"),
                    warnings=guard_meta.get("warnings"),
                )

            result, warning = run_guarded(doc, uiapp, call, label=job.label)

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
    """Run a job to completion unless already cancelled while queued. Never raises."""
    if not job.try_start():
        with _jobs_lock:
            _active_jobs.pop(job.job_id, None)
        return
    try:
        job.response = _execute_job(job, uiapp)
    except BaseException as e:
        job.response = _make_error_response(e)
    finally:
        with _jobs_lock:
            _active_jobs.pop(job.job_id, None)
        job.done.set()
        job.events.put({"event": "done", "response": job.response})


def _make_ui_busy_error(start_timeout):
    return RevitUIBusyError(
        f"Revit did not start execution within {float(start_timeout):.1f}s "
        "(an open modal dialog or active command may be blocking Revit's UI thread). "
        "Please close any open Revit dialog and try again."
    )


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
    mode=None,
    label=None,
    start_timeout=None,
    job_id=None,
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
        mode=mode,
        label=label,
        job_id=job_id,
    )
    with _jobs_lock:
        _active_jobs[job.job_id] = job

    if _bridge_event is not None:
        _queue.put(job)
        _bridge_event.Raise()
        if stream:
            return job

        if start_timeout is not None:
            if not job.started.wait(timeout=float(start_timeout)):
                if job.try_cancel(error=_make_ui_busy_error(start_timeout)):
                    with _jobs_lock:
                        _active_jobs.pop(job.job_id, None)
                    return job.response

        if job.done.wait(timeout=timeout):
            return job.response
        if job.try_cancel():
            with _jobs_lock:
                _active_jobs.pop(job.job_id, None)
            return job.response
        if job.done.wait(timeout=0.01) and job.response is not None:
            return job.response
        return _make_error_response(
            TimeoutError(
                "Timed out waiting for Revit execution after the job already started; final outcome is unknown."
            )
        )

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


def _read_dep_marker_sha256(marker_path):
    if not os.path.isfile(marker_path):
        return None
    try:
        with open(marker_path, "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
        if raw.startswith("{"):
            data = json.loads(raw)
            if isinstance(data, dict):
                return data.get("deps_zip_sha256")
    except Exception:
        pass
    return None


def _verify_stage_bundle_signature(manifest, deps_zip_sha256, signature, trusted_keys):
    if not signature or not isinstance(signature, str):
        raise SignatureVerificationError(
            "Staged bundle signature is required by workstation security policy."
        )
    canonical_bytes = canonicalize_bundle_manifest(manifest, deps_zip_sha256=deps_zip_sha256)
    verifier = _signature_verifier
    if callable(verifier):
        ok = bool(verifier(canonical_bytes, signature))
    elif trusted_keys:
        ok = verify_bytes_es256(canonical_bytes, signature, trusted_keys)
    else:
        ok = False
    if not ok:
        raise SignatureVerificationError("Bundle ES256 signature verification failed.")


def _handle_stage_request(payload):
    """
    Process an incremental content-addressed remote staging request (`POST /stage`).
    Enforces `package_policy`, `deps_zip_sha256` archive integrity, and optional `ES256`
    bundle signature verification before writing files or extracting dependency archives.
    """
    sec = _get_effective_security_policy()
    package_policy = sec["package_policy"]
    trusted_keys = sec["trusted_public_keys"]
    sig_required = bool(
        _signature_verifier is not None
        or trusted_keys
        or package_policy == "signed_only"
    )

    cache_root = get_server_cache_root()
    project_id = payload.get("project_id")
    manifest = payload.get("manifest") or {}
    files_b64 = payload.get("files_b64") or {}
    dep_hash = payload.get("dep_hash")
    deps_zip_b64 = payload.get("deps_zip_b64")
    deps_zip_sha256 = payload.get("deps_zip_sha256")
    if deps_zip_sha256 is not None:
        deps_zip_sha256 = str(deps_zip_sha256).strip().lower() or None
    signature = payload.get("signature")
    extra_files = payload.get("extra_files") or {}

    if package_policy == "stdlib_only" and (dep_hash or deps_zip_b64):
        raise PolicyViolationError(
            "Third-party Python package staging is disabled by workstation security policy "
            "(package_policy='stdlib_only')."
        )

    if sig_required:
        if dep_hash and not deps_zip_sha256:
            raise SignatureVerificationError(
                "deps_zip_sha256 is required when staging third-party dependencies under signature verification."
            )
        _verify_stage_bundle_signature(
            manifest,
            deps_zip_sha256 if dep_hash else None,
            signature,
            trusted_keys,
        )

    # Pre-validate uploaded zip bytes against deps_zip_sha256 BEFORE touching disk
    decoded_zip_bytes = None
    computed_zip_sha = None
    if deps_zip_b64:
        decoded_zip_bytes = base64.b64decode(deps_zip_b64)
        computed_zip_sha = compute_bytes_sha256(decoded_zip_bytes)
        if deps_zip_sha256 and computed_zip_sha != deps_zip_sha256:
            raise SignatureVerificationError(
                f"Uploaded wheelhouse archive SHA-256 mismatch: expected {deps_zip_sha256}, "
                f"got {computed_zip_sha}."
            )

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
            raw_bytes = base64.b64decode(b64_data)
            expected_file_sha = manifest.get(rel_path) or manifest.get(norm_rel)
            if sig_required and (
                not expected_file_sha or compute_bytes_sha256(raw_bytes) != str(expected_file_sha).lower()
            ):
                raise SignatureVerificationError(
                    f"Uploaded file {norm_rel!r} does not match signed manifest SHA-256."
                )
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with open(dest_path, "wb") as fh:
                fh.write(raw_bytes)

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
        dep_dir = os.path.abspath(os.path.join(cache_root, "deps", safe_dep))
        site_packages_dir = os.path.join(dep_dir, "site-packages")
        marker = os.path.join(dep_dir, ".complete")

        if decoded_zip_bytes is not None:
            if os.path.isdir(site_packages_dir):
                shutil.rmtree(site_packages_dir, ignore_errors=True)
            os.makedirs(site_packages_dir, exist_ok=True)
            with zipfile.ZipFile(io.BytesIO(decoded_zip_bytes), "r") as zf:
                safe_extract_zip(zf, site_packages_dir)
            with open(marker, "w", encoding="utf-8") as mf:
                json.dump(
                    {
                        "dep_hash": safe_dep,
                        "deps_zip_sha256": computed_zip_sha,
                    },
                    mf,
                )

        if not os.path.isfile(marker) or not os.path.isdir(site_packages_dir):
            need_deps = True
        elif deps_zip_sha256:
            cached_sha = _read_dep_marker_sha256(marker)
            if cached_sha != deps_zip_sha256:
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

    if sig_required:
        if project_dir:
            _verified_staged_roots.add(os.path.normcase(os.path.abspath(project_dir)))
        if site_packages_dir:
            _verified_staged_roots.add(os.path.normcase(os.path.abspath(site_packages_dir)))

    return {
        "status": "ok",
        "project_dir": project_dir,
        "site_packages": site_packages_dir,
        "files_map": files_map,
    }


def _is_within_verified_roots(candidate_path):
    if not candidate_path or not _verified_staged_roots:
        return False
    abs_cand = os.path.abspath(candidate_path)
    return any(_is_safe_subpath(root, abs_cand) for root in _verified_staged_roots)


def _enforce_execution_policy(op_name, req):
    """Validate `op_name` (`'call'` or `'exec'`) and `req` against active workstation security policy."""
    sec = _get_effective_security_policy()
    sig_required = bool(
        _signature_verifier is not None
        or sec["trusted_public_keys"]
        or sec["package_policy"] == "signed_only"
    )
    req_mode = normalize_execution_mode(req.get("mode"))

    if req_mode == "write" and sec["write_policy"] == "deny":
        raise PolicyViolationError(
            "Model write execution (mode='write') is disabled by workstation security policy "
            "(write_policy='deny')."
        )

    if op_name == "exec":
        if not sec["allow_adhoc_exec"]:
            raise PolicyViolationError(
                "Ad-hoc code execution ('exec') is disabled by workstation security policy."
            )
        if sig_required:
            raise PolicyViolationError(
                "Ad-hoc code execution ('exec') is disabled when bundle signature verification is enforced."
            )
        return req_mode

    if op_name == "call":
        if not sec["allow_adhoc_exec"] and req.get("code") is not None:
            raise PolicyViolationError(
                "Inline code execution in 'call' is disabled by workstation security policy."
            )
        if sig_required:
            if req.get("code") is not None:
                raise PolicyViolationError(
                    "Inline code execution in 'call' is disabled when bundle signature verification is enforced."
                )
            file_target = req.get("file")
            cwd_target = req.get("cwd")
            if not file_target and not cwd_target:
                raise SignatureVerificationError(
                    "Execution requires a signature-verified staged bundle."
                )
            if file_target and not _is_within_verified_roots(file_target):
                raise SignatureVerificationError(
                    f"Refusing to execute unverified target path: {file_target!r}"
                )
            if cwd_target and not _is_within_verified_roots(cwd_target):
                raise SignatureVerificationError(
                    f"Refusing to execute with unverified working directory: {cwd_target!r}"
                )
            for p in req.get("paths") or []:
                if not _is_within_verified_roots(p):
                    raise SignatureVerificationError(
                        f"Refusing to register unverified sys.path entry: {p!r}"
                    )
    return req_mode


def _drain_job_with_callback(job, timeout=None, start_timeout=None, event_callback=None):
    """Consume `job.events`, forwarding `stdout`/`stderr` chunks to `event_callback` and returning final response."""
    start_time = time.monotonic()
    while True:
        if start_timeout is not None and not job.started.is_set():
            st_elapsed = time.monotonic() - start_time
            st_rem = float(start_timeout) - st_elapsed
            if st_rem <= 0.0:
                if job.try_cancel(error=_make_ui_busy_error(start_timeout)):
                    with _jobs_lock:
                        _active_jobs.pop(job.job_id, None)
                    return job.response
            wait_slice = max(0.01, min(0.25, st_rem))
        else:
            remaining = None
            if timeout is not None:
                exec_elapsed = time.monotonic() - start_time
                remaining = max(0.0, float(timeout) - exec_elapsed)
                if remaining <= 0.0:
                    if job.try_cancel():
                        with _jobs_lock:
                            _active_jobs.pop(job.job_id, None)
                        return job.response
                    if job.done.is_set() and job.response is not None:
                        return job.response
                    return _make_error_response(
                        TimeoutError(
                            "Timed out waiting for Revit execution after the job already started; final outcome is unknown."
                        )
                    )
            wait_slice = 5.0 if remaining is None else min(5.0, remaining)

        try:
            evt = job.events.get(timeout=wait_slice)
        except queue.Empty:
            continue

        kind = evt.get("event")
        if kind in ("stdout", "stderr") and callable(event_callback):
            try:
                event_callback(evt)
            except Exception:
                pass
        elif kind == "done":
            return evt.get("response") or job.response


def dispatch_rpc_request(
    op,
    payload=None,
    source="http",
    server_port=None,
    event_callback=None,
):
    """
    Transport-agnostic entry point for executing `'info'`, `'stage'`, `'call'`, and `'exec'`
    requests from either the local HTTP listener (`source='http'`) or outbound `HubWebSocketClient`
    (`source='hub'`). Never raises; returns a JSON-serialisable response dictionary.
    """
    op_name = str(op or "").strip().lstrip("/").lower()
    req = dict(payload or {})
    try:
        if op_name == "info":
            return _build_info_payload(server_port=server_port)
        if op_name == "stage":
            return _handle_stage_request(req)
        if op_name not in ("call", "exec"):
            raise ValueError(f"Unknown RPC operation: {op!r}")

        req_mode = _enforce_execution_policy(op_name, req)
        want_stream = bool(req.get("stream")) and callable(event_callback)
        timeout = req.get("timeout")
        start_timeout = req.get("start_timeout")
        job_id = req.get("job_id")

        if op_name == "exec":
            dispatched = _dispatch(
                code=req.get("code", ""),
                paths=req.get("paths") or [],
                timeout=timeout,
                stream=want_stream,
                mode=req_mode,
                label=req.get("label"),
                start_timeout=start_timeout,
                job_id=job_id,
            )
        else:
            dispatched = _dispatch(
                file=req.get("file"),
                module=req.get("module"),
                argv=req.get("argv"),
                cli_args=req.get("cli_args"),
                cwd=req.get("cwd"),
                code=req.get("code"),
                paths=req.get("paths") or [],
                files=req.get("files") or {},
                timeout=timeout,
                stream=want_stream,
                mode=req_mode,
                label=req.get("label"),
                start_timeout=start_timeout,
                job_id=job_id,
            )

        if want_stream:
            return _drain_job_with_callback(
                dispatched,
                timeout=timeout,
                start_timeout=start_timeout,
                event_callback=event_callback,
            )
        return dispatched
    except BaseException as exc:
        return _make_error_response(exc)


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
        """
        Return `(authorized, used_token)`.
        Re-stats `config.json` on each check so token edits/removals take effect immediately,
        and strictly rejects unauthenticated requests on non-loopback sockets even if the
        effective token was removed or fallback rebind failed.
        """
        prev_sig = getattr(self.server, "_auth_config_sig", None)
        prev_cfg = getattr(self.server, "_auth_config_data", None)
        sig, srv_cfg = _get_global_config_stat_and_data(prev_sig, prev_cfg)
        self.server._auth_config_sig = sig
        self.server._auth_config_data = srv_cfg

        srv_addr = getattr(self.server, "server_address", ("127.0.0.1", PORT))
        bound_host = str(srv_addr[0]) if isinstance(srv_addr, tuple) else "127.0.0.1"
        bound_port = int(srv_addr[1]) if isinstance(srv_addr, tuple) and len(srv_addr) > 1 else PORT
        expected = _get_effective_server_token(srv_cfg)

        if not expected:
            if not _is_loopback_bind_host(bound_host):
                if (
                    hasattr(self.server, "_trigger_rebind")
                    and getattr(self.server, "_effective_target", None) != ("127.0.0.1", bound_port)
                ):
                    self.server._trigger_rebind()
                return False, False
            return True, False

        auth_header = self.headers.get("Authorization") or ""
        expected_header = f"Bearer {expected}"
        if hmac.compare_digest(auth_header.encode("utf-8"), expected_header.encode("utf-8")):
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

        # 2. Enforce Bearer token authentication (mandatory on all non-loopback sockets)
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

    def _stream_job(self, job, timeout=None, start_timeout=None):
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        start_time = time.monotonic()
        try:
            while True:
                if start_timeout is not None and not job.started.is_set():
                    st_rem = float(start_timeout) - (time.monotonic() - start_time)
                    if st_rem <= 0.0:
                        if job.try_cancel(error=_make_ui_busy_error(start_timeout)):
                            with _jobs_lock:
                                _active_jobs.pop(job.job_id, None)
                            line = json.dumps({"event": "done", "response": job.response}) + "\n"
                            self.wfile.write(line.encode("utf-8"))
                            self.wfile.flush()
                            break

                remaining = None
                if timeout is not None:
                    elapsed = time.monotonic() - start_time
                    remaining = max(0.0, float(timeout) - elapsed)
                    if remaining <= 0.0:
                        if job.try_cancel():
                            with _jobs_lock:
                                _active_jobs.pop(job.job_id, None)
                            err_resp = job.response
                        elif job.done.is_set() and job.response is not None:
                            err_resp = job.response
                        else:
                            err_resp = _make_error_response(
                                TimeoutError(
                                    "Timed out waiting for Revit execution after the job already started; final outcome is unknown."
                                )
                            )
                        line = json.dumps({"event": "done", "response": err_resp}) + "\n"
                        self.wfile.write(line.encode("utf-8"))
                        self.wfile.flush()
                        break

                wait_slice = 15.0 if remaining is None else min(15.0, remaining)
                if start_timeout is not None and not job.started.is_set():
                    wait_slice = min(wait_slice, max(0.02, float(start_timeout) - (time.monotonic() - start_time)))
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
                    if start_timeout is not None and not job.started.is_set():
                        continue
                    ping_line = json.dumps({"event": "ping"}) + "\n"
                    self.wfile.write(ping_line.encode("utf-8"))
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            if job.try_cancel("Streaming client disconnected before Revit started execution; job cancelled."):
                with _jobs_lock:
                    _active_jobs.pop(job.job_id, None)

    def do_POST(self):
        if not self._check_request_guards(require_json_post=True):
            return
        try:
            if self.path == "/call":
                request = self._read_json()
                req_mode = _enforce_execution_policy("call", request)
                want_stream = bool(request.get("stream")) or (
                    "application/x-ndjson" in (self.headers.get("Accept") or "")
                )
                timeout = request.get("timeout")
                start_timeout = request.get("start_timeout")
                extra_dispatch_kw = {}
                if req_mode is not None:
                    extra_dispatch_kw["mode"] = req_mode
                if request.get("label") is not None:
                    extra_dispatch_kw["label"] = request.get("label")
                if start_timeout is not None:
                    extra_dispatch_kw["start_timeout"] = start_timeout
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
                    **extra_dispatch_kw,
                )
                if want_stream:
                    self._stream_job(dispatched, timeout=timeout, start_timeout=start_timeout)
                else:
                    self._respond(dispatched)
            elif self.path == "/exec":
                request = self._read_json()
                req_mode = _enforce_execution_policy("exec", request)
                want_stream = bool(request.get("stream")) or (
                    "application/x-ndjson" in (self.headers.get("Accept") or "")
                )
                timeout = request.get("timeout")
                start_timeout = request.get("start_timeout")
                extra_dispatch_kw = {}
                if req_mode is not None:
                    extra_dispatch_kw["mode"] = req_mode
                if request.get("label") is not None:
                    extra_dispatch_kw["label"] = request.get("label")
                if start_timeout is not None:
                    extra_dispatch_kw["start_timeout"] = start_timeout
                dispatched = _dispatch(
                    code=request.get("code", ""),
                    paths=request.get("paths") or [],
                    timeout=timeout,
                    stream=want_stream,
                    **extra_dispatch_kw,
                )
                if want_stream:
                    self._stream_job(dispatched, timeout=timeout, start_timeout=start_timeout)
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

    with _startup_lock:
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
                (_stop_uiapp_ref := _bound_uiapp, "ApplicationClosing", _cleanup_server),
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
    ready_event=None,
    startup_state=None,
):
    global _httpd, _active_port, _last_startup_error
    sig, cfg = _get_global_config_stat_and_data()

    if host is None and port is None and not _is_http_server_enabled(cfg):
        _last_startup_error = None
        _httpd = None
        _active_port = None
        if startup_state is not None:
            startup_state["ok"] = True
        if ready_event is not None:
            ready_event.set()
        while not _stop_server.is_set() and (stop_event is None or not stop_event.is_set()):
            _stop_server.wait(timeout=poll_interval)
        return

    eff_host, eff_port, rejected = _resolve_effective_bind_target(host=host, port=port, cfg=cfg)
    if rejected is not None:
        print(
            f"ERROR: Refusing to bind Revit RPC server on non-loopback address {rejected} "
            "without a Bearer token; falling back to 127.0.0.1. "
            "Set a token via 'python -m revit_rpc config set token <secret>' first.",
            file=sys.stderr,
        )

    effective_target = (eff_host, eff_port)
    try:
        httpd, bound_host, bound_port = _bind_http_server(
            host=eff_host,
            port=eff_port,
            auto_increment=auto_increment,
            max_port_tries=max_port_tries,
        )
    except BaseException as exc:
        _last_startup_error = exc
        print(
            f"ERROR: Failed to bind Revit RPC server on {eff_host}:{eff_port}: {exc}",
            file=sys.stderr,
        )
        if startup_state is not None:
            startup_state["error"] = exc
        if ready_event is not None:
            ready_event.set()
        return

    _last_startup_error = None
    _httpd = httpd
    _active_port = bound_port
    if startup_state is not None:
        startup_state["ok"] = True
    if ready_event is not None:
        ready_event.set()

    while True:
        httpd._watch_config = True
        httpd._explicit_host = host
        httpd._explicit_port = port
        httpd._effective_target = effective_target
        httpd._config_sig = sig
        httpd._config_data = cfg
        httpd._stop_event = stop_event
        httpd._last_config_check = time.monotonic()

        _httpd = httpd
        _active_port = bound_port
        print("Revit RPC server listening on {}:{}...".format(bound_host, bound_port))

        try:
            httpd.serve_forever(poll_interval=poll_interval)
        except BaseException as exc:
            print(f"ERROR: Revit RPC server loop stopped unexpectedly: {exc}", file=sys.stderr)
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
        next_host, next_port, rejected = _resolve_effective_bind_target(host=host, port=port, cfg=cfg)
        if rejected is not None:
            print(
                f"ERROR: Refusing to bind Revit RPC server on non-loopback address {rejected} "
                "without a Bearer token; falling back to 127.0.0.1.",
                file=sys.stderr,
            )
        desired_effective = (next_host, next_port)
        try:
            new_httpd, new_bound_host, new_bound_port = _bind_http_server(
                host=next_host,
                port=next_port,
                auto_increment=auto_increment,
                max_port_tries=max_port_tries,
            )
            httpd = new_httpd
            bound_host = new_bound_host
            bound_port = new_bound_port
            effective_target = desired_effective
        except OSError as exc:
            need_loopback_fallback = (
                not _is_loopback_bind_host(bound_host) and not _get_effective_server_token(cfg)
            )
            fallback_candidates = (
                [("127.0.0.1", bound_port), (bound_host, bound_port)]
                if need_loopback_fallback
                else [(bound_host, bound_port)]
            )
            recovered = False
            for fb_host, fb_port in fallback_candidates:
                if (fb_host, fb_port) == (next_host, next_port):
                    continue
                print(
                    "WARNING: Failed to rebind Revit RPC server to {}:{} ({}); recovering on {}:{}.".format(
                        next_host, next_port, exc, fb_host, fb_port
                    ),
                    file=sys.stderr,
                )
                try:
                    httpd, bound_host, bound_port = _bind_http_server(
                        host=fb_host,
                        port=fb_port,
                        auto_increment=auto_increment,
                        max_port_tries=max_port_tries,
                    )
                    effective_target = desired_effective
                    recovered = True
                    break
                except OSError as fallback_exc:
                    exc = fallback_exc
            if not recovered:
                print(
                    f"ERROR: Fallback rebind after {next_host}:{next_port} also failed: {exc}",
                    file=sys.stderr,
                )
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
    *,
    policy=None,
    execution_guard=None,
    signature_verifier=None,
    state_listener=None,
    lock_safeguard=False,
):
    """
    Start the RPC server (and/or Revit ExternalEvent bridge for Hub mode) inside Revit.

    Synchronizes concurrent startup calls so only one listener and one set of Revit
    event subscriptions are created, and waits for initial socket binding so bind
    failures return `False` (logged to `sys.stderr`) and allow a subsequent retry.
    """
    global _bridge_handler, _bridge_event, _server_token, _bound_uiapp, _events_registered, _in_flight_startup
    if not REVIT_API_AVAILABLE or not uiapp:
        return False

    from . import safeguard

    existing_startup = None
    with _startup_lock:
        if (
            policy is not None
            or execution_guard is not None
            or signature_verifier is not None
            or state_listener is not None
        ):
            set_host_policy(
                policy,
                execution_guard=execution_guard,
                signature_verifier=signature_verifier,
                state_listener=state_listener,
            )
        if token is not None:
            _server_token = token
        if safeguard_checker is not None or (_httpd is None and _in_flight_startup is None):
            safeguard.set_checker(safeguard_checker, lock=bool(lock_safeguard))

        if (_httpd is not None or (_bridge_event is not None and not _is_http_server_enabled())) and not _stop_server.is_set():
            return True

        if _in_flight_startup is not None:
            existing_startup = _in_flight_startup
        else:
            _stop_server.clear()
            _bound_uiapp = uiapp
            _update_host_metadata(uiapp)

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

            ready_evt = threading.Event()
            startup_state = {"ok": False, "error": None, "ready": ready_evt}
            _in_flight_startup = startup_state

            def _run_serve_with_state():
                global _in_flight_startup
                try:
                    _serve(
                        host=host,
                        port=port,
                        auto_increment=auto_increment,
                        ready_event=ready_evt,
                        startup_state=startup_state,
                    )
                finally:
                    with _startup_lock:
                        if _in_flight_startup is startup_state:
                            _in_flight_startup = None
                    ready_evt.set()

            threading.Thread(target=_run_serve_with_state, daemon=True).start()
            existing_startup = startup_state

    existing_startup["ready"].wait(timeout=10.0)
    with _startup_lock:
        if _in_flight_startup is existing_startup and existing_startup["ready"].is_set():
            _in_flight_startup = None
    return bool(existing_startup["ok"])
