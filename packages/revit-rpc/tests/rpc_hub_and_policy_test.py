"""
Tests for `RevitHub` outbound WebSocket orchestration, 256 KiB frame chunking,
multi-machine session disambiguation, workstation security policies (`allow_adhoc_exec`,
`write_policy`, `package_policy`), `ES256` bundle signing (`keygen`/`sign`),
two-phase `start_timeout` (`RevitUIBusyError`), and `sys.path` wheelhouse pruning.
"""
import asyncio
import base64
import io
import json
import os
import sys
import threading
import time
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from revit_rpc import (
    AmbiguousSessionError,
    PolicyViolationError,
    RevitHub,
    RevitUIBusyError,
    SessionNotFoundError,
    SignatureVerificationError,
    cli,
    client as client_mod,
    loading as loading_mod,
    safeguard,
    server as server_mod,
)
from revit_rpc.hub import (
    CHUNK_THRESHOLD_BYTES,
    ChunkReassembler,
    split_message_into_chunks,
)


@pytest.fixture(autouse=True)
def _clean_policy_and_safeguard():
    server_mod._reset_host_policy_for_tests()
    safeguard._reset_for_tests()
    yield
    server_mod._reset_host_policy_for_tests()
    safeguard._reset_for_tests()


def test_register_paths_prunes_stale_cached_wheelhouses(tmp_path, monkeypatch):
    """Verify `loading.register_paths` removes prior `<cache_root>/deps/<old>/site-packages` entries."""
    cache_root = tmp_path / "rpc_cache"
    monkeypatch.setenv("REVIT_RPC_CACHE_DIR", str(cache_root))

    sp_a = cache_root / "deps" / "hash_aaa" / "site-packages"
    sp_b = cache_root / "deps" / "hash_bbb" / "site-packages"
    proj_dir = tmp_path / "my_project"
    sp_a.mkdir(parents=True)
    sp_b.mkdir(parents=True)
    proj_dir.mkdir(parents=True)

    orig_sys_path = list(sys.path)
    orig_tracked = set(loading_mod._REGISTERED_DEP_SITE_DIRS)
    try:
        loading_mod._REGISTERED_DEP_SITE_DIRS.clear()
        loading_mod.register_paths([str(sp_a), str(proj_dir)])
        assert str(sp_a) in sys.path
        assert str(proj_dir) in sys.path

        loading_mod.register_paths([str(sp_b), str(proj_dir)])
        assert str(sp_b) in sys.path
        assert str(sp_a) not in sys.path
        assert str(proj_dir) in sys.path
    finally:
        sys.path[:] = orig_sys_path
        loading_mod._REGISTERED_DEP_SITE_DIRS.clear()
        loading_mod._REGISTERED_DEP_SITE_DIRS.update(orig_tracked)


def test_per_call_execution_modes_labels_and_safeguard_lock(monkeypatch):
    """Verify `mode` (`read`, `dry_run`, `write`), Undo labels, and `safeguard.set_checker(..., lock=True)`."""
    tg_calls = []

    class FakeTG:
        def __init__(self, doc, name):
            self.doc = doc
            self.name = name
            tg_calls.append(("init", name))

        def Start(self):
            tg_calls.append(("start", self.name))
            return "Started"

        def Assimilate(self):
            tg_calls.append(("assimilate", self.name))
            return "Committed"

        def RollBack(self):
            tg_calls.append(("rollback", self.name))
            self.doc.edits.clear()
            return "RolledBack"

        def Dispose(self):
            tg_calls.append(("dispose", self.name))

    monkeypatch.setattr(safeguard, "TransactionGroup", FakeTG)
    monkeypatch.setattr(server_mod, "REVIT_API_AVAILABLE", True)

    def make_uiapp():
        fake_doc = SimpleNamespace(
            Title="Office_ARC.rvt",
            IsValidObject=True,
            IsModifiable=False,
            ActiveView=None,
            edits=[],
            GetElement=lambda _id: None,
        )
        fake_uidoc = SimpleNamespace(
            Document=fake_doc,
            Selection=SimpleNamespace(GetElementIds=lambda: []),
        )
        return (
            SimpleNamespace(
                Application=SimpleNamespace(VersionNumber="2026", Documents=[fake_doc]),
                ActiveUIDocument=fake_uidoc,
            ),
            fake_doc,
        )

    # Safeguard disarmed (False), locked against script tampering
    safeguard.set_checker(False, lock=True)
    with pytest.raises(PolicyViolationError):
        safeguard.set_checker(True)

    # 1. mode='read' ALWAYS rolls back even when safeguard is False
    tg_calls.clear()
    uiapp, doc = make_uiapp()
    job_read = server_mod._Job(code="doc.edits.append('temp')\nresult = len(doc.edits)", mode="read")
    resp_read = server_mod._execute_job(job_read, uiapp)
    assert resp_read["status"] == "success"
    assert resp_read["result"] == 1
    assert resp_read["committed"] is False
    assert resp_read["rolled_back_by_safeguard"] is False
    assert doc.edits == []
    assert ("rollback", "revit-rpc call") in tg_calls

    # 2. mode='dry-run' ALWAYS rolls back
    tg_calls.clear()
    uiapp, doc = make_uiapp()
    job_dry = server_mod._Job(code="doc.edits.append('preview')\nresult = 'ok'", mode="dry-run", label="Tag Doors")
    resp_dry = server_mod._execute_job(job_dry, uiapp)
    assert resp_dry["status"] == "success"
    assert resp_dry["committed"] is False
    assert doc.edits == []
    assert ("rollback", "revit-rpc: Tag Doors") in tg_calls

    # 3. mode='write' commits with custom TransactionGroup label when safeguard is False
    tg_calls.clear()
    uiapp, doc = make_uiapp()
    job_write = server_mod._Job(code="doc.edits.append('persisted')\nresult = 'saved'", mode="write", label="Tag Doors")
    resp_write = server_mod._execute_job(job_write, uiapp)
    assert resp_write["status"] == "success"
    assert resp_write["committed"] is True
    assert resp_write["rolled_back_by_safeguard"] is False
    assert doc.edits == ["persisted"]
    assert ("assimilate", "revit-rpc: Tag Doors") in tg_calls

    # 4. mode='write' with safeguard ON rolls back and flags rolled_back_by_safeguard=True
    safeguard._reset_for_tests()
    safeguard.set_checker(True)
    uiapp, doc = make_uiapp()
    job_sg = server_mod._Job(code="doc.edits.append('blocked')\nresult = 'preview'", mode="write")
    resp_sg = server_mod._execute_job(job_sg, uiapp)
    assert resp_sg["status"] == "success"
    assert resp_sg["committed"] is False
    assert resp_sg["rolled_back_by_safeguard"] is True
    assert doc.edits == []


def test_two_phase_start_timeout_raises_ui_busy_while_allowing_running_job(monkeypatch):
    """Verify `start_timeout` fails fast with `RevitUIBusyError` only when Revit fails to start the job."""
    while not server_mod._queue.empty():
        server_mod._queue.get()

    # 1. Blocked Revit UI thread (ExternalEvent.Raise never drains queue) -> RevitUIBusyError
    monkeypatch.setattr(server_mod, "_bridge_event", SimpleNamespace(Raise=lambda: None))
    ran_flag = []
    monkeypatch.setitem(server_mod._interactive_namespace, "_ran_flag", ran_flag)

    t0 = time.monotonic()
    resp_busy = server_mod._dispatch(
        code="_ran_flag.append(1)\nresult = 1",
        start_timeout=0.05,
        timeout=5.0,
        stream=False,
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0
    assert resp_busy["status"] == "error"
    assert resp_busy["error_type"] == "RevitUIBusyError"

    # Draining queue after dialog closes must NOT execute the cancelled job
    server_mod.RevitExecutionHandler().Execute(None)
    assert ran_flag == []

    # 2. Responsive Revit UI thread starts job within 0.01s, then job runs for 0.12s (> start_timeout 0.05s) -> succeeds!
    def responsive_raise():
        def worker():
            q_job = server_mod._queue.get(timeout=1.0)
            assert q_job.try_start() is True
            time.sleep(0.12)
            q_job.response = {"status": "success", "result": "completed", "stdout": "", "stderr": ""}
            q_job.done.set()

        threading.Thread(target=worker, daemon=True).start()

    monkeypatch.setattr(server_mod, "_bridge_event", SimpleNamespace(Raise=responsive_raise))
    resp_ok = server_mod._dispatch(
        code="result = 'completed'",
        start_timeout=0.05,
        timeout=2.0,
        stream=False,
    )
    assert resp_ok["status"] == "success"
    assert resp_ok["result"] == "completed"


def test_security_policies_and_es256_signed_bundle_staging(tmp_path, monkeypatch):
    """Verify `allow_adhoc_exec`, `write_policy`, `package_policy`, `deps_zip_sha256`, and `keygen`/`sign` CLI."""
    monkeypatch.setenv("REVIT_RPC_CACHE_DIR", str(tmp_path / "srv_cache"))
    monkeypatch.setenv("REVIT_WIRE_CACHE_DIR", str(tmp_path / "wire_cache"))
    monkeypatch.setenv("REVIT_RPC_CONFIG_PATH", str(tmp_path / "cfg.json"))

    # 1. Dotted CLI config set/get redacts hub.token
    buf = io.StringIO()
    with patch("sys.stdout", buf):
        cli.main(["config", "set", "hub.url", "wss://ki.example.internal/ws"])
        cli.main(["config", "set", "hub.token", "super-secret-hub-token"])
    assert "super-secret-hub-token" not in buf.getvalue()

    get_buf = io.StringIO()
    with patch("sys.stdout", get_buf):
        cli.main(["config", "get", "hub.token"])
    assert get_buf.getvalue().strip() == "***"

    # 2. Generate ES256 keypair via `revit-rpc keygen`
    priv_path = tmp_path / "signing.pem"
    pub_path = tmp_path / "signing.pub"
    kg_buf = io.StringIO()
    with patch("sys.stdout", kg_buf):
        cli.main(["keygen", "--out-private", str(priv_path), "--out-public", str(pub_path)])
    kg_meta = json.loads(kg_buf.getvalue())
    pub_key = kg_meta["public_key"]
    assert priv_path.is_file()
    assert pub_path.read_text(encoding="utf-8").strip() == pub_key

    # 3. Create a tool project and sign it via `revit-rpc sign`
    proj = tmp_path / "approved_tool"
    pkg = proj / "door_tagger"
    pkg.mkdir(parents=True)
    (proj / "pyproject.toml").write_text('[project]\nname = "door-tagger"\ndependencies = []\n', encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text("result = {'tool': 'door-tagger', 'status': 'verified'}\n", encoding="utf-8")

    sign_buf = io.StringIO()
    with patch("sys.stdout", sign_buf):
        cli.main(["sign", str(proj), "--key", str(priv_path)])
    sign_meta = json.loads(sign_buf.getvalue())
    assert os.path.isfile(sign_meta["signature_file"])

    # 4. Enforce enterprise host policy: no adhoc exec, write_policy='deny', signed_only with pub_key
    server_mod.set_host_policy(
        {
            "security": {
                "allow_adhoc_exec": False,
                "write_policy": "deny",
                "package_policy": "signed_only",
                "trusted_public_keys": [pub_key],
            }
        }
    )

    # Ad-hoc exec blocked
    exec_resp = server_mod.dispatch_rpc_request("exec", {"code": "1 + 1"})
    assert exec_resp["status"] == "error"
    assert exec_resp["error_type"] == "PolicyViolationError"

    # Inline code in call blocked
    inline_call_resp = server_mod.dispatch_rpc_request("call", {"code": "1 + 1"})
    assert inline_call_resp["status"] == "error"
    assert inline_call_resp["error_type"] == "PolicyViolationError"

    # Unsigned staging rejected before writing to disk
    stage_req, ctx = client_mod.build_initial_stage_request(str(proj), "test://signed")
    unsigned_req = dict(stage_req)
    unsigned_req.pop("signature", None)
    unsigned_resp = server_mod.dispatch_rpc_request("stage", unsigned_req)
    assert unsigned_resp["status"] == "error"
    assert unsigned_resp["error_type"] == "SignatureVerificationError"

    # Signed staging succeeds!
    signed_stage_resp = server_mod.dispatch_rpc_request("stage", stage_req)
    assert signed_stage_resp["status"] == "ok"
    staged_dir = signed_stage_resp["project_dir"]
    entry_file = os.path.join(staged_dir, "door_tagger", "__main__.py")

    # Write mode blocked by write_policy='deny'
    write_resp = server_mod.dispatch_rpc_request(
        "call",
        {"file": entry_file, "cwd": staged_dir, "paths": [staged_dir], "mode": "write"},
    )
    assert write_resp["status"] == "error"
    assert write_resp["error_type"] == "PolicyViolationError"

    # Read mode on verified signed bundle succeeds!
    read_resp = server_mod.dispatch_rpc_request(
        "call",
        {"file": entry_file, "cwd": staged_dir, "paths": [staged_dir], "mode": "read"},
    )
    assert read_resp["status"] == "success"
    assert read_resp["result"] == {"tool": "door-tagger", "status": "verified"}

    # Unverified path outside staged root is rejected!
    unverified_script = tmp_path / "rogue.py"
    unverified_script.write_text("result = 'hacked'\n", encoding="utf-8")
    rogue_resp = server_mod.dispatch_rpc_request(
        "call",
        {"file": str(unverified_script), "cwd": str(tmp_path), "mode": "read"},
    )
    assert rogue_resp["status"] == "error"
    assert rogue_resp["error_type"] == "SignatureVerificationError"

    # 5. Wheelhouse deps_zip_sha256 tamper check & stdlib_only policy
    server_mod.set_host_policy({"security": {"package_policy": "stdlib_only"}})
    stdlib_resp = server_mod.dispatch_rpc_request(
        "stage",
        {"project_id": "p1", "manifest": {}, "dep_hash": "abc123"},
    )
    assert stdlib_resp["status"] == "error"
    assert stdlib_resp["error_type"] == "PolicyViolationError"

    server_mod.set_host_policy({"security": {"package_policy": "allow"}})
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("demo_dep.py", "X = 1\n")
    tampered_resp = server_mod.dispatch_rpc_request(
        "stage",
        {
            "project_id": "p2",
            "manifest": {},
            "dep_hash": "deadbeef",
            "deps_zip_b64": base64.b64encode(zbuf.getvalue()).decode("ascii"),
            "deps_zip_sha256": "0" * 64,
        },
    )
    assert tampered_resp["status"] == "error"
    assert tampered_resp["error_type"] == "SignatureVerificationError"


class _InMemoryWebSocketPair:
    """Pure-asyncio bidirectional WebSocket test double (runs in CI without external web frameworks)."""

    def __init__(self, headers=None, client_host="192.168.10.25"):
        self.headers = dict(headers or {})
        self.client = SimpleNamespace(host=client_host)
        self.accepted = False
        self.close_code = None
        self._c2s: asyncio.Queue = asyncio.Queue()
        self._s2c: asyncio.Queue = asyncio.Queue()

    async def accept(self):
        self.accepted = True

    async def receive_text(self):
        msg = await self._c2s.get()
        if msg is None:
            raise EOFError("WebSocket closed")
        return msg

    async def send_text(self, text: str):
        await self._s2c.put(text)

    async def close(self, code: int = 1000):
        self.close_code = code
        await self._c2s.put(None)
        await self._s2c.put(None)

    async def client_send_json(self, obj: dict, chunk_threshold: int = CHUNK_THRESHOLD_BYTES):
        raw = json.dumps(obj, separators=(",", ":"))
        for frame_text in split_message_into_chunks(raw, threshold_bytes=chunk_threshold):
            await self._c2s.put(frame_text)

    async def client_recv_json(self, reassembler: ChunkReassembler):
        while True:
            raw = await self._s2c.get()
            if raw is None:
                return None
            frame = json.loads(raw)
            if frame.get("type") == "chunk":
                done = reassembler.feed_chunk(frame)
                if done is not None:
                    return done
                continue
            return frame


def test_revit_hub_auth_chunking_disambiguation_and_cancel_pure_asyncio(tmp_path, monkeypatch):
    """End-to-end pure-asyncio verification of `RevitHub` auth, >256 KiB chunking, multi-machine disambiguation, and timeout cancel."""
    monkeypatch.setenv("REVIT_RPC_CACHE_DIR", str(tmp_path / "ws_srv_cache"))
    monkeypatch.setenv("REVIT_WIRE_CACHE_DIR", str(tmp_path / "ws_wire_cache"))

    async def scenario():
        hub = RevitHub(token="office-shared-secret", chunk_threshold_bytes=4096)

        # 1. Reject wrong/missing Bearer token before accept()
        bad_ws = _InMemoryWebSocketPair(headers={"Authorization": "Bearer wrong-token"})
        await hub.handle_websocket(bad_ws)
        assert bad_ws.accepted is False
        assert bad_ws.close_code == 4401
        assert hub.list_sessions() == []

        # 2. Connect Workstation A (PC-014) and run a mock workstation loop backed by `dispatch_rpc_request`
        ws_a = _InMemoryWebSocketPair(
            headers={"Authorization": "Bearer office-shared-secret"},
            client_host="10.20.0.14",
        )
        hub_task_a = asyncio.create_task(hub.handle_websocket(ws_a))
        await ws_a.client_send_json(
            {
                "type": "session_state",
                "session_id": "sess-a1",
                "user_email": "m.mueller@buero.de",
                "windows_user": "BUERO\\m.mueller",
                "machine": "PC-014",
                "machine_id": "guid-pc-014",
                "version": "2026",
                "python_version": f"{sys.version_info[0]}.{sys.version_info[1]}",
                "platform": "linux_x86_64",
                "active_document": "Schulbau_ARC.rvt",
                "open_documents": ["Schulbau_ARC.rvt", "Fassade.rfa"],
                "last_focused_utc": "2026-12-31T10:00:00Z",
            }
        )

        # Wait until registered
        for _ in range(50):
            if hub.list_sessions("m.mueller@buero.de"):
                break
            await asyncio.sleep(0.01)
        assert len(hub.list_sessions("m.mueller@buero.de")) == 1

        cancelled_ids = []
        hold_slow_request = asyncio.Event()
        sub_tasks = []

        async def handle_one_request(ws_pair, frame):
            req_id = frame["id"]
            op = frame["op"]
            payload = frame.get("payload") or {}
            if payload.get("label") == "SIMULATE_HANG":
                await hold_slow_request.wait()
                return

            events_to_send = []
            resp = await asyncio.to_thread(
                server_mod.dispatch_rpc_request,
                op,
                payload,
                "hub",
                None,
                lambda evt: events_to_send.append(evt),
            )
            for evt in events_to_send:
                await ws_pair.client_send_json(
                    {"type": "event", "id": req_id, "event": evt["event"], "data": evt["data"]},
                    chunk_threshold=4096,
                )
            await ws_pair.client_send_json(
                {"type": "response", "id": req_id, "status": 200, "payload": resp},
                chunk_threshold=4096,
            )

        async def workstation_worker(ws_pair):
            reasm = ChunkReassembler()
            while True:
                frame = await ws_pair.client_recv_json(reasm)
                if frame is None:
                    break
                if frame.get("type") == "cancel":
                    cancelled_ids.append(frame.get("id"))
                    server_mod.cancel_job(frame.get("id"))
                    continue
                if frame.get("type") == "request":
                    sub_tasks.append(asyncio.create_task(handle_one_request(ws_pair, frame)))

        worker_a = asyncio.create_task(workstation_worker(ws_pair=ws_a))

        # 3. Stage & run a tool project with a large (> 4096 byte chunk threshold) payload + streamed stdout!
        tool_dir = tmp_path / "large_tool"
        tool_pkg = tool_dir / "analyzer"
        tool_pkg.mkdir(parents=True)
        large_blob = "X" * 20_000
        (tool_dir / "pyproject.toml").write_text('[project]\nname = "analyzer"\n', encoding="utf-8")
        (tool_pkg / "__init__.py").write_text(f"BLOB = {large_blob!r}\n", encoding="utf-8")
        (tool_pkg / "__main__.py").write_text(
            "import sys\n"
            "from analyzer import BLOB\n"
            "print('progress: 50%')\n"
            "result = {'blob_len': len(BLOB), 'args': sys.argv[1:], 'echo_blob': BLOB}\n",
            encoding="utf-8",
        )

        sess = hub.get_session("m.mueller@buero.de", document="Schulbau")
        streamed_chunks = []
        raw_out = await sess.run(
            str(tool_dir),
            cli_args=["--level", "EG"],
            mode="read",
            label="Analyze Rooms",
            install_deps=False,
            event_callback=lambda e: streamed_chunks.append(e),
            raw_response=True,
        )
        assert raw_out["status"] == "success"
        assert raw_out["result"]["blob_len"] == 20_000
        assert raw_out["result"]["echo_blob"] == large_blob
        assert raw_out["result"]["args"] == ["--level", "EG"]
        assert any("progress: 50%" in c["data"] for c in streamed_chunks)

        # 4. Multi-machine disambiguation: connect Workstation B claiming SAME user_email (even behind same NAT IP!)
        ws_b = _InMemoryWebSocketPair(
            headers={"Authorization": "Bearer office-shared-secret"},
            client_host="10.20.0.14",  # Same NAT IP, different machine_id!
        )
        hub_task_b = asyncio.create_task(hub.handle_websocket(ws_b))
        await ws_b.client_send_json(
            {
                "type": "session_state",
                "session_id": "sess-b1",
                "user_email": "m.mueller@buero.de",
                "windows_user": "BUERO\\m.mueller",
                "machine": "LAPTOP-099",
                "machine_id": "guid-laptop-099",
                "version": "2026",
                "active_document": "Wettbewerb.rvt",
                "open_documents": ["Wettbewerb.rvt"],
                "last_focused_utc": "2026-12-31T10:05:00Z",
            }
        )
        for _ in range(50):
            if len(hub.list_sessions("m.mueller@buero.de")) == 2:
                break
            await asyncio.sleep(0.01)

        with pytest.raises(AmbiguousSessionError) as amb_exc:
            hub.get_session("m.mueller@buero.de")
        assert amb_exc.value.candidates is not None
        assert len(amb_exc.value.candidates) == 2
        assert {c["machine"] for c in amb_exc.value.candidates} == {"PC-014", "LAPTOP-099"}

        # Explicit machine_id resolves cleanly!
        chosen = hub.get_session("m.mueller@buero.de", machine_id="guid-pc-014")
        assert chosen.machine == "PC-014"

        # Disconnect Workstation B; Connect second Revit window on Workstation A (same machine_id + IP)
        await ws_b.close()
        await hub_task_b

        ws_a2 = _InMemoryWebSocketPair(
            headers={"Authorization": "Bearer office-shared-secret"},
            client_host="10.20.0.14",
        )
        hub_task_a2 = asyncio.create_task(hub.handle_websocket(ws_a2))
        await ws_a2.client_send_json(
            {
                "type": "session_state",
                "session_id": "sess-a2",
                "user_email": "m.mueller@buero.de",
                "machine": "PC-014",
                "machine_id": "guid-pc-014",
                "version": "2027",
                "active_document": "Tragwerk_TWP.rvt",
                "open_documents": ["Tragwerk_TWP.rvt"],
                "last_focused_utc": "2026-12-31T10:30:00Z",
            }
        )
        for _ in range(50):
            if len(hub.list_sessions("m.mueller@buero.de")) == 2:
                break
            await asyncio.sleep(0.01)

        # Same physical machine -> selects most recently focused window or matching document without error
        assert hub.get_session("m.mueller@buero.de").session_id == "sess-a2"
        assert hub.get_session("m.mueller@buero.de", document="Schulbau").session_id == "sess-a1"
        with pytest.raises(SessionNotFoundError):
            hub.get_session("nobody@buero.de")

        # 5. Timeout propagation automatically sends `cancel` frame to workstation
        with pytest.raises(asyncio.TimeoutError):
            await sess.request(
                "exec",
                {"code": "1+1", "label": "SIMULATE_HANG"},
                timeout=0.05,
                start_timeout=0.05,
                ws_grace=0.0,
            )
        for _ in range(50):
            if cancelled_ids:
                break
            await asyncio.sleep(0.01)
        assert len(cancelled_ids) == 1

        hold_slow_request.set()
        if sub_tasks:
            await asyncio.gather(*sub_tasks, return_exceptions=True)
        await ws_a2.close()
        await ws_a.close()
        await hub_task_a2
        await hub_task_a
        worker_a.cancel()

    asyncio.run(scenario())


def test_revit_hub_fastapi_router_integration():
    """Verify `hub.router` mounts cleanly in FastAPI and enforces Bearer authentication over ASGI WebSocket."""
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    app = fastapi.FastAPI()
    hub = RevitHub(token="fastapi-secret")
    app.include_router(hub.router)

    client = TestClient(app)

    # 1. Unauthorized connection rejected
    with pytest.raises(Exception):
        with client.websocket_connect("/ws", headers={"Authorization": "Bearer invalid"}) as ws:
            ws.receive_text()

    # 2. Authorized workstation registers and answers `info`
    with client.websocket_connect("/ws", headers={"Authorization": "Bearer fastapi-secret"}) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "session_state",
                    "session_id": "fastapi-sess-1",
                    "user_email": "j.hoyer@buero.de",
                    "machine": "DEV-WS",
                    "machine_id": "guid-dev-ws",
                    "version": "2026",
                    "active_document": "Test.rvt",
                    "open_documents": ["Test.rvt"],
                }
            )
        )
        # Yield briefly so background ASGI task processes session_state
        for _ in range(50):
            if hub.list_sessions("j.hoyer@buero.de"):
                break
            time.sleep(0.01)
        sessions = hub.list_sessions("j.hoyer@buero.de")
        assert len(sessions) == 1
        assert sessions[0]["machine"] == "DEV-WS"
        assert sessions[0]["active_document"] == "Test.rvt"

    for _ in range(50):
        if not hub.list_sessions("j.hoyer@buero.de"):
            break
        time.sleep(0.01)
    assert hub.list_sessions("j.hoyer@buero.de") == []
