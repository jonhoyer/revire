"""
Outbound WebSocket Hub (`RevitHub`) for routing RPC execution requests to workstation
`RevitPythonServer` sessions without opening inbound firewall ports on user PCs.

Designed with zero mandatory third-party runtime dependencies (`asyncio` + standard library),
with an optional lazy FastAPI `APIRouter` helper (`hub.router`) when `fastapi` is installed.
"""

import asyncio
import base64
from datetime import datetime, timezone
import hmac
import inspect
import json
import logging
import os
import uuid
from typing import Any, Callable

from revit_wire.packaging import (
    discover_project_lockfile,
    find_client_distribution_spec,
    normalize_dependency_list,
    resolve_target,
)
from revit_wire.protocol import (
    AmbiguousSessionError,
    SessionNotFoundError,
    raise_for_error_envelope,
)

from .client import (
    _normalize_extra_files,
    _remap_cli_args_to_remote,
    _remap_path_to_remote,
    build_initial_stage_request,
    build_retry_stage_request,
    finalize_stage_response,
)
from .safeguard import normalize_execution_mode

logger = logging.getLogger("revit_rpc.hub")

CHUNK_THRESHOLD_BYTES = 262_144  # 256 KiB per WebSocket text frame
MAX_REASSEMBLED_BYTES = 128 * 1024 * 1024  # 128 MiB cap per chunked transfer
MAX_CONCURRENT_TRANSFERS = 16


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def split_message_into_chunks(
    json_text: str,
    threshold_bytes: int = CHUNK_THRESHOLD_BYTES,
) -> list[str]:
    """
    Return `[json_text]` if its UTF-8 byte length is `<= threshold_bytes`, otherwise
    split its UTF-8 bytes into base64-encoded `chunk` envelope JSON strings.
    """
    raw = json_text.encode("utf-8")
    if len(raw) <= threshold_bytes:
        return [json_text]

    # Base64 expands 3 bytes -> 4 chars; keep raw slice size well under threshold_bytes
    raw_slice_size = max(1024, (threshold_bytes * 3) // 4 - 256)
    slices = [raw[i : i + raw_slice_size] for i in range(0, len(raw), raw_slice_size)]
    transfer_id = f"tr_{uuid.uuid4().hex[:16]}"
    total = len(slices)
    frames = []
    for idx, chunk_bytes in enumerate(slices):
        frames.append(
            json.dumps(
                {
                    "type": "chunk",
                    "transfer_id": transfer_id,
                    "index": idx,
                    "total": total,
                    "data_b64": base64.b64encode(chunk_bytes).decode("ascii"),
                },
                separators=(",", ":"),
            )
        )
    return frames


class ChunkReassembler:
    """Bounded in-memory reassembler for chunked WebSocket JSON frames."""

    def __init__(
        self,
        max_bytes: int = MAX_REASSEMBLED_BYTES,
        max_transfers: int = MAX_CONCURRENT_TRANSFERS,
    ):
        self._max_bytes = max_bytes
        self._max_transfers = max_transfers
        self._transfers: dict[str, dict[str, Any]] = {}

    def feed_chunk(self, frame: dict[str, Any]) -> dict[str, Any] | None:
        """
        Process a `{"type": "chunk", ...}` frame.
        Returns the parsed reassembled JSON `dict` once all chunks arrive, or `None` while pending.
        """
        transfer_id = str(frame.get("transfer_id") or "")
        index = int(frame.get("index", -1))
        total = int(frame.get("total", 0))
        if not transfer_id or index < 0 or total <= 0 or index >= total:
            raise ValueError("Invalid WebSocket chunk envelope metadata.")

        if "data_b64" in frame and frame["data_b64"] is not None:
            part_bytes = base64.b64decode(frame["data_b64"])
        elif "data" in frame and frame["data"] is not None:
            part_bytes = str(frame["data"]).encode("utf-8")
        else:
            raise ValueError("WebSocket chunk frame missing 'data_b64'.")

        state = self._transfers.get(transfer_id)
        if state is None:
            if len(self._transfers) >= self._max_transfers:
                oldest_key = next(iter(self._transfers))
                self._transfers.pop(oldest_key, None)
            state = {"total": total, "parts": {}, "bytes": 0}
            self._transfers[transfer_id] = state
        elif state["total"] != total:
            self._transfers.pop(transfer_id, None)
            raise ValueError("Mismatched chunk total for transfer_id.")

        if index not in state["parts"]:
            new_total_bytes = state["bytes"] + len(part_bytes)
            if new_total_bytes > self._max_bytes:
                self._transfers.pop(transfer_id, None)
                raise ValueError(
                    f"Chunked WebSocket message exceeded limit ({self._max_bytes} bytes)."
                )
            state["parts"][index] = part_bytes
            state["bytes"] = new_total_bytes

        if len(state["parts"]) < total:
            return None

        self._transfers.pop(transfer_id, None)
        assembled = b"".join(state["parts"][i] for i in range(total))
        parsed = json.loads(assembled.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Reassembled WebSocket payload must be a JSON object.")
        return parsed


class ConnectedRevitSession:
    """Represents a live outbound WebSocket connection from a Revit workstation."""

    def __init__(
        self,
        websocket: Any,
        initial_state: dict[str, Any],
        *,
        client_ip: str = "unknown",
        chunk_threshold_bytes: int = CHUNK_THRESHOLD_BYTES,
    ):
        self._websocket = websocket
        self._send_lock = asyncio.Lock()
        self._chunk_threshold = chunk_threshold_bytes
        self._pending: dict[str, asyncio.Future] = {}
        self._event_callbacks: dict[str, Callable[[dict[str, Any]], Any]] = {}
        self._closed = False

        self.client_ip = str(client_ip or "unknown")
        self.connected_at_utc = _utc_now_iso()
        self.session_id = str(initial_state.get("session_id") or uuid.uuid4())
        self.user_email: str | None = None
        self.windows_user: str | None = None
        self.machine: str | None = None
        self.machine_id: str | None = None
        self.pid: int | None = None
        self.version: str | None = None
        self.python_version: str = "3.13"
        self.platform: str = "win_amd64"
        self.active_document: str | None = None
        self.open_documents: list[str] = []
        self.safeguard_armed: bool = False
        self.last_focused_utc: str = self.connected_at_utc
        self.update_state(initial_state)

    def update_state(self, state: dict[str, Any]) -> None:
        """Apply fields from an incoming `session_state` frame."""
        if state.get("session_id"):
            self.session_id = str(state["session_id"])
        if "user_email" in state and state["user_email"] is not None:
            self.user_email = str(state["user_email"]).strip() or None
        if "windows_user" in state and state["windows_user"] is not None:
            self.windows_user = str(state["windows_user"]).strip() or None
        if "machine" in state and state["machine"] is not None:
            self.machine = str(state["machine"]).strip() or None
        if "machine_id" in state and state["machine_id"] is not None:
            self.machine_id = str(state["machine_id"]).strip() or None
        if "pid" in state and state["pid"] is not None:
            try:
                self.pid = int(state["pid"])
            except (TypeError, ValueError):
                pass
        if "version" in state and state["version"] is not None:
            self.version = str(state["version"]).strip() or None
        if state.get("python_version"):
            self.python_version = str(state["python_version"]).strip()
        if state.get("platform"):
            self.platform = str(state["platform"]).strip()
        if "active_document" in state:
            self.active_document = (
                str(state["active_document"]).strip() if state["active_document"] else None
            )
        elif "document" in state:
            self.active_document = (
                str(state["document"]).strip() if state["document"] else None
            )
        if "open_documents" in state and isinstance(state["open_documents"], list):
            self.open_documents = [str(d) for d in state["open_documents"] if d]
        elif self.active_document and self.active_document not in self.open_documents:
            self.open_documents = [self.active_document]
        if "safeguard_armed" in state and state["safeguard_armed"] is not None:
            self.safeguard_armed = bool(state["safeguard_armed"])
        if state.get("last_focused_utc"):
            self.last_focused_utc = str(state["last_focused_utc"])

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable summary of this session."""
        return {
            "session_id": self.session_id,
            "user_email": self.user_email,
            "windows_user": self.windows_user,
            "machine": self.machine,
            "machine_id": self.machine_id,
            "client_ip": self.client_ip,
            "pid": self.pid,
            "version": self.version,
            "python_version": self.python_version,
            "platform": self.platform,
            "active_document": self.active_document,
            "open_documents": list(self.open_documents),
            "safeguard_armed": self.safeguard_armed,
            "last_focused_utc": self.last_focused_utc,
            "connected_at_utc": self.connected_at_utc,
        }

    @property
    def state_key(self) -> str:
        ident = self.machine_id or self.machine or self.session_id
        return f"hub://{ident}/{self.session_id}"

    async def _send_json_frame(self, frame: dict[str, Any]) -> None:
        text = json.dumps(frame, separators=(",", ":"))
        chunks = split_message_into_chunks(text, threshold_bytes=self._chunk_threshold)
        async with self._send_lock:
            for chunk_text in chunks:
                await self._websocket.send_text(chunk_text)

    def _deliver_event(self, frame: dict[str, Any]) -> None:
        req_id = str(frame.get("id") or "")
        cb = self._event_callbacks.get(req_id)
        if cb is not None:
            try:
                cb({"event": frame.get("event"), "data": frame.get("data", "")})
            except Exception:
                pass

    def _deliver_response(self, frame: dict[str, Any]) -> None:
        req_id = str(frame.get("id") or "")
        fut = self._pending.get(req_id)
        if fut is not None and not fut.done():
            fut.set_result(frame)

    def _mark_disconnected(self, exc: BaseException | None = None) -> None:
        self._closed = True
        err = ConnectionError(
            f"Revit workstation session {self.session_id} ({self.machine or 'unknown'}) disconnected."
        )
        if exc is not None:
            err.__cause__ = exc
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(err)
        self._pending.clear()
        self._event_callbacks.clear()

    async def request(
        self,
        op: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        start_timeout: float | None = None,
        ws_grace: float = 2.0,
        event_callback: Callable[[dict[str, Any]], Any] | None = None,
        raw_response: bool = False,
    ) -> Any:
        """Send an RPC `request` frame over the WebSocket and await its correlated `response`."""
        if self._closed:
            raise ConnectionError(f"Revit session {self.session_id} is no longer connected.")

        req_id = f"req_{uuid.uuid4().hex[:20]}"
        req_payload = dict(payload or {})
        op_norm = str(op).strip().lstrip("/").lower()

        if op_norm in ("call", "exec"):
            req_payload.setdefault("job_id", req_id)
            if timeout is not None:
                req_payload["timeout"] = float(timeout)
            if start_timeout is not None:
                req_payload["start_timeout"] = float(start_timeout)
            if event_callback is not None:
                req_payload["stream"] = True

        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[req_id] = fut
        if event_callback is not None:
            self._event_callbacks[req_id] = event_callback

        wait_limit = None
        if timeout is not None:
            st_pad = float(start_timeout) if start_timeout is not None else 0.0
            wait_limit = float(timeout) + st_pad + float(ws_grace)

        try:
            await self._send_json_frame(
                {
                    "type": "request",
                    "id": req_id,
                    "op": op_norm,
                    "payload": req_payload,
                }
            )
            if wait_limit is not None:
                resp_frame = await asyncio.wait_for(fut, timeout=wait_limit)
            else:
                resp_frame = await fut
        except (asyncio.TimeoutError, asyncio.CancelledError):
            if not self._closed:
                try:
                    await self._send_json_frame({"type": "cancel", "id": req_id})
                except Exception:
                    pass
            raise
        finally:
            self._pending.pop(req_id, None)
            self._event_callbacks.pop(req_id, None)

        resp_payload = resp_frame.get("payload") if isinstance(resp_frame, dict) else None
        if not isinstance(resp_payload, dict):
            resp_payload = {}

        if raw_response:
            return resp_payload
        if resp_payload.get("status") == "error":
            raise_for_error_envelope(resp_payload)
        return resp_payload.get("result")

    async def info(self) -> dict[str, Any]:
        """Query live runtime info from the connected Revit workstation."""
        data = await self.request("info", {}, timeout=10.0, raw_response=True)
        if isinstance(data, dict):
            if data.get("python_version"):
                self.python_version = str(data["python_version"])
            if data.get("platform"):
                self.platform = str(data["platform"])
            if data.get("version"):
                self.version = str(data["version"])
        return data

    async def stage(
        self,
        project_root: str | None,
        *,
        dependencies: list[str] | None = None,
        extra_files: Any = None,
        force: bool = False,
        skip_unavailable: bool = False,
        lockfile: str | None = None,
        signature: str | None = None,
        timeout: float | None = 120.0,
    ) -> tuple[str | None, str | None, dict[str, str]]:
        """
        Delta-stage `project_root`, hash-locked/wheelhouse `dependencies`, and `extra_files`
        onto this connected Revit workstation over the Hub WebSocket.
        """
        extra_files_map = _normalize_extra_files(extra_files)
        runtime_info = (self.python_version or "3.13", self.platform or "win_amd64")

        stage_req, ctx = await asyncio.to_thread(
            build_initial_stage_request,
            project_root,
            self.state_key,
            dependencies=dependencies,
            extra_files_map=extra_files_map,
            server_runtime_info=runtime_info,
            force=force,
            skip_unavailable=skip_unavailable,
            lockfile=lockfile,
            signature=signature,
        )
        resp = await self.request("stage", stage_req, timeout=timeout, raw_response=True)

        if isinstance(resp, dict) and resp.get("status") == "cache_miss":
            retry_req = await asyncio.to_thread(build_retry_stage_request, resp, ctx)
            resp = await self.request("stage", retry_req, timeout=timeout, raw_response=True)

        return await asyncio.to_thread(finalize_stage_response, resp, ctx)

    async def run(
        self,
        target: str,
        *,
        cli_args: list[str] | None = None,
        mode: str = "read",
        label: str | None = None,
        start_timeout: float | None = 8.0,
        timeout: float | None = 30.0,
        install_deps: bool = True,
        force_deps: bool = False,
        is_module: bool = False,
        extra_files: Any = None,
        github_token: str | None = None,
        dependencies: list[str] | None = None,
        signature: str | None = None,
        lockfile: str | None = None,
        event_callback: Callable[[dict[str, Any]], Any] | None = None,
        raw_response: bool = False,
    ) -> Any:
        """
        Resolve, delta-stage, and execute `target` (local `.py` / package directory or
        GitHub / Forgejo repository URL) on this connected Revit workstation.
        Defaults to `mode='read'` (guaranteed rollback) unless `'write'` or `'dry_run'` is specified.
        """
        norm_mode = normalize_execution_mode(mode)
        resolved = await asyncio.to_thread(
            resolve_target,
            target,
            cli_args=cli_args,
            is_module=is_module,
            github_token=github_token,
            force_cache=force_deps,
        )

        explicit_deps = normalize_dependency_list(dependencies)
        extra_deps = list(explicit_deps)
        if resolved.module_name and install_deps:
            mod_spec = find_client_distribution_spec(resolved.module_name)
            if mod_spec and mod_spec not in extra_deps:
                extra_deps.append(mod_spec)

        declared_deps = normalize_dependency_list(list(resolved.dependencies) + extra_deps)
        eff_lockfile = lockfile or (
            discover_project_lockfile(resolved.project_root) if resolved.project_root else None
        )

        stage_root = resolved.project_root or (
            os.path.dirname(resolved.entry_file) if resolved.entry_file else None
        )
        remote_proj_dir, remote_site_pkgs, remote_files_map = await self.stage(
            stage_root,
            dependencies=declared_deps if (install_deps and (declared_deps or eff_lockfile)) else None,
            extra_files=extra_files,
            force=force_deps,
            lockfile=eff_lockfile if install_deps else None,
            signature=signature,
        )

        paths: list[str] = []
        if remote_site_pkgs:
            paths.append(remote_site_pkgs)
        for p in resolved.sys_paths:
            mapped_p = _remap_path_to_remote(p, stage_root, remote_proj_dir)
            if mapped_p and mapped_p not in paths:
                paths.append(mapped_p)

        mapped_entry = _remap_path_to_remote(resolved.entry_file, stage_root, remote_proj_dir)
        mapped_args = _remap_cli_args_to_remote(cli_args, stage_root, remote_proj_dir)
        argv = [mapped_entry] + mapped_args if mapped_entry else None

        call_payload: dict[str, Any] = {
            "file": mapped_entry,
            "module": resolved.module_name,
            "argv": argv,
            "cli_args": mapped_args,
            "cwd": remote_proj_dir,
            "paths": paths,
            "files": remote_files_map,
        }
        if norm_mode is not None:
            call_payload["mode"] = norm_mode
        if label is not None:
            call_payload["label"] = label

        return await self.request(
            "call",
            call_payload,
            timeout=timeout,
            start_timeout=start_timeout,
            event_callback=event_callback,
            raw_response=raw_response,
        )

    async def exec_code(
        self,
        code: str,
        *,
        mode: str = "read",
        label: str | None = None,
        start_timeout: float | None = 8.0,
        timeout: float | None = 30.0,
        event_callback: Callable[[dict[str, Any]], Any] | None = None,
        raw_response: bool = False,
    ) -> Any:
        """Execute ad-hoc Python `code` on this session (if permitted by workstation security policy)."""
        norm_mode = normalize_execution_mode(mode)
        payload: dict[str, Any] = {"code": code}
        if norm_mode is not None:
            payload["mode"] = norm_mode
        if label is not None:
            payload["label"] = label
        return await self.request(
            "exec",
            payload,
            timeout=timeout,
            start_timeout=start_timeout,
            event_callback=event_callback,
            raw_response=raw_response,
        )


def _extract_header(headers: Any, name: str) -> str:
    target = name.lower()
    if headers is None:
        return ""
    if hasattr(headers, "get"):
        val = headers.get(name) or headers.get(target)
        if val:
            return str(val)
    try:
        for k, v in headers.items():
            if str(k).lower() == target:
                return str(v)
    except Exception:
        pass
    return ""


class RevitHub:
    """
    Central WebSocket coordinator accepting outbound workstation connections and routing
    authenticated user requests to the matching `ConnectedRevitSession`.
    """

    def __init__(
        self,
        token: str | None = None,
        *,
        verify_token: Callable[[str, Any], Any] | None = None,
        path: str = "/ws",
        handshake_timeout: float = 10.0,
        chunk_threshold_bytes: int = CHUNK_THRESHOLD_BYTES,
    ):
        self._token = token if token is not None else os.environ.get("REVIT_RPC_HUB_TOKEN")
        self._verify_token = verify_token
        self._path = path
        self._handshake_timeout = handshake_timeout
        self._chunk_threshold = chunk_threshold_bytes
        self._sessions: dict[str, ConnectedRevitSession] = {}
        self._router = None

    @property
    def router(self):
        """Return a FastAPI `APIRouter` exposing the Hub WebSocket endpoint at `self._path`."""
        if self._router is None:
            from fastapi import APIRouter, WebSocket

            router = APIRouter()

            @router.websocket(self._path)
            async def _revit_hub_ws_endpoint(websocket: WebSocket):
                await self.handle_websocket(websocket)

            self._router = router
        return self._router

    async def _authenticate(self, websocket: Any) -> bool:
        auth_header = _extract_header(getattr(websocket, "headers", None), "authorization").strip()
        if not auth_header.lower().startswith("bearer "):
            return False
        supplied_token = auth_header[7:].strip()
        if not supplied_token:
            return False

        if self._verify_token is not None:
            verdict = self._verify_token(supplied_token, websocket)
            if inspect.isawaitable(verdict):
                verdict = await verdict
            return bool(verdict)

        expected = (self._token or "").strip()
        if not expected:
            return False
        return hmac.compare_digest(
            supplied_token.encode("utf-8"),
            expected.encode("utf-8"),
        )

    async def _reject_unauthorized(self, websocket: Any) -> None:
        scope = getattr(websocket, "scope", None)
        extensions = scope.get("extensions", {}) if isinstance(scope, dict) else {}
        if hasattr(websocket, "send_denial_response") and "websocket.http.response" in extensions:
            try:
                from starlette.responses import PlainTextResponse

                await websocket.send_denial_response(
                    PlainTextResponse("Unauthorized", status_code=401)
                )
                return
            except Exception:
                pass
        await websocket.close(code=4401)

    async def handle_websocket(self, websocket: Any) -> None:
        """
        Authenticate, accept, and service a workstation WebSocket lifecycle.
        Compatible with FastAPI/Starlette `WebSocket` and any async WebSocket adapter
        implementing `accept()`, `receive_text()`, `send_text()`, and `close()`.
        """
        if not await self._authenticate(websocket):
            await self._reject_unauthorized(websocket)
            return

        await websocket.accept()
        client_obj = getattr(websocket, "client", None)
        client_ip = getattr(client_obj, "host", None) or "unknown"
        reassembler = ChunkReassembler()
        session: ConnectedRevitSession | None = None

        try:
            first_frame = await asyncio.wait_for(
                self._receive_full_frame(websocket, reassembler),
                timeout=self._handshake_timeout,
            )
            if not isinstance(first_frame, dict) or first_frame.get("type") != "session_state":
                await websocket.close(code=1002)
                return

            session = ConnectedRevitSession(
                websocket,
                first_frame,
                client_ip=client_ip,
                chunk_threshold_bytes=self._chunk_threshold,
            )
            self._sessions[session.session_id] = session

            while True:
                frame = await self._receive_full_frame(websocket, reassembler)
                if frame is None:
                    break
                msg_type = frame.get("type")
                if msg_type == "session_state":
                    old_id = session.session_id
                    session.update_state(frame)
                    if session.session_id != old_id:
                        self._sessions.pop(old_id, None)
                        self._sessions[session.session_id] = session
                elif msg_type == "event":
                    session._deliver_event(frame)
                elif msg_type == "response":
                    session._deliver_response(frame)
        except asyncio.TimeoutError:
            try:
                await websocket.close(code=1008)
            except Exception:
                pass
        except Exception as exc:
            # Normal WebSocketDisconnect or transport closure
            if session is not None:
                session._mark_disconnected(exc)
        finally:
            if session is not None:
                if self._sessions.get(session.session_id) is session:
                    self._sessions.pop(session.session_id, None)
                session._mark_disconnected()

    async def _receive_full_frame(
        self,
        websocket: Any,
        reassembler: ChunkReassembler,
    ) -> dict[str, Any] | None:
        while True:
            raw_text = await websocket.receive_text()
            if raw_text is None:
                return None
            frame = json.loads(raw_text)
            if not isinstance(frame, dict):
                raise ValueError("Expected JSON object WebSocket frame.")
            if frame.get("type") == "chunk":
                assembled = reassembler.feed_chunk(frame)
                if assembled is not None:
                    return assembled
                continue
            return frame

    def _matches_user(self, session: ConnectedRevitSession, user: str) -> bool:
        q = user.strip().lower()
        if not q:
            return False
        if session.user_email and session.user_email.lower() == q:
            return True
        if "@" not in q and session.windows_user:
            win_low = session.windows_user.lower()
            short_user = win_low.split("\\")[-1]
            if win_low == q or short_user == q:
                return True
        return False

    def list_sessions(self, user: str | None = None) -> list[dict[str, Any]]:
        """List currently connected Revit sessions (optionally filtered to `user`)."""
        sessions = list(self._sessions.values())
        if user is not None:
            sessions = [s for s in sessions if self._matches_user(s, user)]
        return [s.to_dict() for s in sessions]

    def get_session(
        self,
        user: str,
        *,
        document: str | None = None,
        machine_id: str | None = None,
        machine: str | None = None,
        session_id: str | None = None,
        strict_document: bool = False,
    ) -> ConnectedRevitSession:
        """
        Resolve the target `ConnectedRevitSession` for `user`:
          - Raises `SessionNotFoundError` when no connected Revit workstation matches.
          - Raises `AmbiguousSessionError` (with `.candidates`) whenever `> 1` distinct physical
            machines (`(machine_id, client_ip)`) claim the same `user` without an explicit
            `machine_id`, `machine`, or `session_id` selector.
          - Within a single workstation running multiple Revit windows, filters by `document`
            substring if provided, or selects the most recently focused window (`last_focused_utc`).
        """
        matches = [s for s in self._sessions.values() if self._matches_user(s, user)]
        if session_id is not None:
            matches = [s for s in matches if s.session_id == str(session_id)]
        if machine_id is not None:
            m_id = str(machine_id).strip().lower()
            matches = [s for s in matches if (s.machine_id or "").lower() == m_id]
        if machine is not None:
            m_name = str(machine).strip().lower()
            matches = [s for s in matches if (s.machine or "").lower() == m_name]

        if not matches:
            raise SessionNotFoundError(
                f"No connected Revit session found for user {user!r}. "
                "Please ensure Autodesk Revit is open on your workstation."
            )

        explicit_machine_selector = any(
            x is not None for x in (session_id, machine_id, machine)
        )
        if not explicit_machine_selector:
            distinct_machines = {
                ((s.machine_id or s.machine or s.session_id).lower(), s.client_ip)
                for s in matches
            }
            if len(distinct_machines) > 1:
                candidates = [s.to_dict() for s in matches]
                machine_desc = ", ".join(
                    f"{s.machine or 'unknown'} ({s.client_ip}, doc={s.active_document or 'none'})"
                    for s in matches
                )
                logger.warning(
                    "Ambiguous Revit sessions for user %r across %d distinct machines: %s",
                    user,
                    len(distinct_machines),
                    machine_desc,
                )
                raise AmbiguousSessionError(
                    f"Multiple workstations are connected for user {user!r} ({machine_desc}). "
                    "Please specify which machine_id or machine name to target.",
                    candidates=candidates,
                )

        if document is not None:
            doc_q = str(document).strip().lower()
            doc_matches = [
                s
                for s in matches
                if (s.active_document and doc_q in s.active_document.lower())
                or any(doc_q in d.lower() for d in s.open_documents)
            ]
            if not doc_matches:
                avail_docs = sorted(
                    {
                        d
                        for s in matches
                        for d in ([s.active_document] if s.active_document else []) + s.open_documents
                        if d
                    }
                )
                raise SessionNotFoundError(
                    f"No Revit session for {user!r} has a document matching {document!r} open "
                    f"(open documents: {avail_docs or 'none'})."
                )
            matches = doc_matches

        if len(matches) == 1:
            return matches[0]

        if strict_document:
            raise AmbiguousSessionError(
                f"Multiple Revit windows ({len(matches)}) are open on {matches[0].machine or 'workstation'} "
                f"for {user!r}; specify `document` or `session_id`.",
                candidates=[s.to_dict() for s in matches],
            )

        if document is not None:
            doc_q = str(document).strip().lower()
            active_hits = [
                s for s in matches if s.active_document and doc_q in s.active_document.lower()
            ]
            if len(active_hits) == 1:
                return active_hits[0]
            if active_hits:
                matches = active_hits

        matches.sort(key=lambda s: s.last_focused_utc or "", reverse=True)
        return matches[0]


__all__ = [
    "CHUNK_THRESHOLD_BYTES",
    "ChunkReassembler",
    "ConnectedRevitSession",
    "RevitHub",
    "split_message_into_chunks",
]
