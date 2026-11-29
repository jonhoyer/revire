"""
Tests that verify `RevitExecutionHandler`, SPEC.md builtins (`doc`, `app`, `files`),
live NDJSON streaming, transaction-group atomicity/cleanup (`safeguard.run_guarded`),
atomic queue cancellation (`_Job`), `/exec` stale `result` clearing, and import side effects.
"""
import builtins
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

import revit_rpc
from revit_rpc import safeguard, server as server_mod
from revit_rpc.server import RevitExecutionHandler, _Job, _queue


def _run_and_get(job, uiapp=None):
    while not _queue.empty():
        _queue.get()
    _queue.put(job)
    RevitExecutionHandler().Execute(uiapp)
    assert job.done.is_set()
    return job.response


def test_revit_execution_handler_success():
    """Verify that `Execute` runs a queued job and stores the result on it."""
    job = _Job(code="result = 5 + 7")
    response = _run_and_get(job)

    assert response["status"] == "success"
    assert response["result"] == 12


def test_revit_execution_handler_clears_stale_exec_result():
    """Verify `/exec` clears any prior `result` in `_interactive_namespace` before statement execution."""
    r1 = _run_and_get(_Job(code="result = 42"))
    assert r1["status"] == "success"
    assert r1["result"] == 42

    r2 = _run_and_get(_Job(code="x = 1"))
    assert r2["status"] == "success"
    assert r2["result"] is None


def test_revit_execution_handler_exception():
    """Verify that `Execute` catches exceptions and stores the error state on the job."""
    job = _Job(code="x = 1\nraise RuntimeError('Something went wrong in Revit')")
    response = _run_and_get(job)

    assert response["status"] == "error"
    assert "Something went wrong in Revit" in response["error"]
    assert response["error_type"] == "RuntimeError"
    assert response["traceback"]
    assert "SyntaxError" not in response["traceback"]


def test_revit_execution_handler_output_capture_and_streaming_events():
    """Verify that `Execute` both buffers stdout/stderr and pushes live chunk events to `job.events`."""
    job = _Job(
        code=(
            "import sys\n"
            "print('Standard Output Message')\n"
            "sys.stderr.write('Error Output Message\\n')\n"
            "result = {'files': files, 'has_app': hasattr(__import__('builtins'), 'app')}\n"
        ),
        files={"mapping.json": "/tmp/mapping.json"},
    )
    response = _run_and_get(job)

    assert response["status"] == "success"
    assert response["result"] == {"files": {"mapping.json": "/tmp/mapping.json"}, "has_app": True}
    assert "Standard Output Message" in response["stdout"]
    assert "Error Output Message" in response["stderr"]

    events = []
    while not job.events.empty():
        events.append(job.events.get_nowait())
    event_types = [e["event"] for e in events]
    assert "stdout" in event_types
    assert "stderr" in event_types
    assert event_types[-1] == "done"
    assert hasattr(builtins, "doc")
    assert hasattr(builtins, "app")
    assert hasattr(builtins, "files")


def test_revit_execution_handler_sanitizes_and_restores_pythonhome_and_pythonpath(monkeypatch, tmp_path):
    """Verify host PYTHONHOME/PYTHONPATH/PYTHONSTARTUP are hidden during execution and restored afterward."""
    bogus_home = str(tmp_path / "bogus_revit_python_home")
    bogus_path = str(tmp_path / "bogus_revit_python_path")
    monkeypatch.setenv("PYTHONHOME", bogus_home)
    monkeypatch.setenv("PYTHONPATH", bogus_path)
    monkeypatch.setenv("PYTHONSTARTUP", str(tmp_path / "startup.py"))

    job = _Job(
        code=(
            "import os, subprocess, sys\n"
            "proc = subprocess.run(\n"
            "    [sys.executable, '-c', 'import encodings, os; print(os.environ.get(\"PYTHONHOME\"))'],\n"
            "    capture_output=True,\n"
            "    text=True,\n"
            ")\n"
            "result = {\n"
            "    'in_job_pythonhome': os.environ.get('PYTHONHOME'),\n"
            "    'in_job_pythonpath': os.environ.get('PYTHONPATH'),\n"
            "    'child_rc': proc.returncode,\n"
            "    'child_out': proc.stdout.strip(),\n"
            "}\n"
        )
    )
    response = _run_and_get(job)

    assert response["status"] == "success", response
    assert response["result"] == {
        "in_job_pythonhome": None,
        "in_job_pythonpath": None,
        "child_rc": 0,
        "child_out": "None",
    }
    assert os.environ.get("PYTHONHOME") == bogus_home
    assert os.environ.get("PYTHONPATH") == bogus_path


def test_rpc_server_blocks_browser_csrf_text_plain_and_dns_rebinding(monkeypatch, tmp_path):
    """Verify loopback server blocks browser Origin/Sec-Fetch-Site CSRF, text/plain POSTs, and DNS rebinding."""
    monkeypatch.setenv("REVIT_RPC_CONFIG_PATH", str(tmp_path / "no_cfg.json"))
    httpd, _, port = server_mod._bind_http_server("127.0.0.1", 19450, auto_increment=True)
    t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()

    def raw_post(headers, body=b'{"code": "1 + 1"}'):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/exec",
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=2) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", errors="replace")

    try:
        status, data = raw_post({"Content-Type": "application/json"})
        assert status == 200
        assert data["result"] == 2

        status_tp, _ = raw_post({"Content-Type": "text/plain"})
        assert status_tp == 415

        status_orig, _ = raw_post({"Content-Type": "application/json", "Origin": "https://evil.example"})
        assert status_orig == 403
        status_sfs, _ = raw_post({"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"})
        assert status_sfs == 403

        status_dns, _ = raw_post({"Content-Type": "application/json", "Host": "evil.rebind.example:9001"})
        assert status_dns == 403

        status_lh, data_lh = raw_post({"Content-Type": "application/json", "Host": f"localhost:{port}"})
        assert status_lh == 200
        assert data_lh["result"] == 2
    finally:
        httpd.shutdown()
        httpd.server_close()

    safeguard.set_checker(False)
    assert safeguard.is_enabled() is False
    safeguard.set_checker(True)
    assert safeguard.is_enabled() is True
    safeguard.set_checker(lambda: False)
    assert safeguard.is_enabled() is False
    safeguard.set_checker(None)
    assert safeguard.is_enabled() is True


def test_live_document_metadata_updates_on_ui_state_change(monkeypatch):
    """Verify `_on_ui_state_changed` updates `_host_metadata['document']` when documents open, switch, or close."""
    monkeypatch.setattr(server_mod, "REVIT_API_AVAILABLE", True)
    fake_docs = SimpleNamespace(Size=1)
    fake_doc = SimpleNamespace(Title="Tower_A.rvt", IsValidObject=True)
    fake_uiapp = SimpleNamespace(
        Application=SimpleNamespace(VersionNumber="2026", Documents=fake_docs),
        ActiveUIDocument=SimpleNamespace(Document=fake_doc),
    )
    monkeypatch.setattr(server_mod, "_bound_uiapp", fake_uiapp)

    server_mod._on_ui_state_changed()
    assert server_mod._host_metadata["version"] == "2026"
    assert server_mod._host_metadata["document"] == "Tower_A.rvt"

    fake_doc.Title = "Hospital_B.rvt"
    server_mod._on_ui_state_changed()
    assert server_mod._host_metadata["document"] == "Hospital_B.rvt"

    fake_docs.Size = 0
    server_mod._on_ui_state_changed()
    assert server_mod._host_metadata["document"] is None


def test_transaction_group_atomicity_and_cleanup_paths(monkeypatch):
    """
    Exercise Issue 1 transaction-group handling across safeguard ON/OFF, committed edits followed
    by exceptions or non-JSON results, open inner transactions (`doc.IsModifiable`), and status/exception
    failures in `Start`, `Assimilate`, `RollBack`, and `Dispose`.
    """
    events = []

    class FakeTG:
        start_return = "Started"
        start_exc = None
        assim_return = "Committed"
        assim_exc = None
        rb_return = "RolledBack"
        rb_exc = None
        dispose_exc = None

        def __init__(self, doc, name):
            self.doc = doc
            self.name = name
            events.append("init")

        def Start(self):
            events.append("start")
            if self.start_exc:
                raise self.start_exc
            return self.start_return

        def Assimilate(self):
            events.append("assimilate")
            if self.assim_exc:
                raise self.assim_exc
            return self.assim_return

        def RollBack(self):
            events.append("rollback")
            if self.rb_exc:
                raise self.rb_exc
            self.doc.committed_edits.clear()
            self.doc.IsModifiable = False
            return self.rb_return

        def Dispose(self):
            events.append("dispose")
            if self.dispose_exc:
                raise self.dispose_exc

    monkeypatch.setattr(safeguard, "TransactionGroup", FakeTG)
    monkeypatch.setattr(server_mod, "REVIT_API_AVAILABLE", True)

    def make_uiapp():
        fake_doc = SimpleNamespace(
            Title="Model.rvt",
            IsValidObject=True,
            IsModifiable=False,
            ActiveView=None,
            committed_edits=[],
            GetElement=lambda _id: None,
        )
        fake_uidoc = SimpleNamespace(
            Document=fake_doc,
            Selection=SimpleNamespace(GetElementIds=lambda: []),
        )
        fake_uiapp = SimpleNamespace(
            Application=SimpleNamespace(VersionNumber="2026", Documents=SimpleNamespace(Size=1)),
            ActiveUIDocument=fake_uidoc,
        )
        return fake_uiapp, fake_doc

    try:
        # 1. Clean commit with safeguard OFF -> Assimilate + Dispose, edits persist
        events.clear()
        safeguard.set_checker(False)
        uiapp, doc = make_uiapp()
        resp = _run_and_get(_Job(code="doc.committed_edits.append('wall-1')\nresult = {'edited': len(doc.committed_edits)}"), uiapp=uiapp)
        assert resp["status"] == "success"
        assert resp["result"] == {"edited": 1}
        assert doc.committed_edits == ["wall-1"]
        assert events == ["init", "start", "assimilate", "dispose"]

        # 2. Clean commit with safeguard ON -> RollBack + Dispose, returns result while rolling back edits
        events.clear()
        safeguard.set_checker(True)
        uiapp, doc = make_uiapp()
        resp = _run_and_get(_Job(code="doc.committed_edits.append('wall-2')\nresult = 'preview-ok'"), uiapp=uiapp)
        assert resp["status"] == "success"
        assert resp["result"] == "preview-ok"
        assert doc.committed_edits == []
        assert events == ["init", "start", "rollback", "dispose"]

        # 3. Committed edit followed by unhandled exception with safeguard OFF -> RollBack + original error preserved
        events.clear()
        safeguard.set_checker(False)
        uiapp, doc = make_uiapp()
        resp = _run_and_get(
            _Job(code="doc.committed_edits.append('partial')\nraise ValueError('boom after commit')"),
            uiapp=uiapp,
        )
        assert resp["status"] == "error"
        assert resp["error_type"] == "ValueError"
        assert "boom after commit" in resp["error"]
        assert doc.committed_edits == []
        assert events == ["init", "start", "rollback", "dispose"]

        # 4. Non-JSON `result` after committed edit with safeguard OFF -> RollBack + TypeError
        events.clear()
        safeguard.set_checker(False)
        uiapp, doc = make_uiapp()
        resp = _run_and_get(
            _Job(code="doc.committed_edits.append('bad-ret')\nresult = object()"),
            uiapp=uiapp,
        )
        assert resp["status"] == "error"
        assert resp["error_type"] == "TypeError"
        assert "not JSON-serialisable" in resp["error"]
        assert doc.committed_edits == []
        assert events == ["init", "start", "rollback", "dispose"]

        # 5a. Script leaves inner transaction open (`doc.IsModifiable = True`) and RollBack succeeds -> error confirms rollback
        events.clear()
        safeguard.set_checker(False)
        uiapp, doc = make_uiapp()
        resp = _run_and_get(_Job(code="doc.IsModifiable = True\nresult = 1"), uiapp=uiapp)
        assert resp["status"] == "error"
        assert "left a Revit Transaction open" in resp["error"]
        assert "rollback was confirmed" in resp["error"]
        assert events == ["init", "start", "rollback", "dispose"]

        # 5b. Script leaves inner transaction open and RollBack throws (Revit cannot roll back outer group while inner tx is open)
        events.clear()
        FakeTG.rb_exc = RuntimeError("Cannot rollback TransactionGroup with open Transaction")
        try:
            uiapp, doc = make_uiapp()
            resp = _run_and_get(_Job(code="doc.IsModifiable = True\nresult = 1"), uiapp=uiapp)
            assert resp["status"] == "error"
            assert "rollback could NOT be confirmed" in resp["error"]
            assert "Cannot rollback TransactionGroup" in resp["error"]
            assert events == ["init", "start", "rollback", "dispose"]

            # 5c. Script raises primary exception AND leaves open transaction -> primary exception preserved + diagnostic in stderr
            events.clear()
            uiapp, doc = make_uiapp()
            resp = _run_and_get(
                _Job(code="doc.IsModifiable = True\nraise KeyError('primary-script-failure')"),
                uiapp=uiapp,
            )
            assert resp["status"] == "error"
            assert resp["error_type"] == "KeyError"
            assert "primary-script-failure" in resp["error"]
            assert "rollback could NOT be confirmed" in resp["stderr"]
        finally:
            FakeTG.rb_exc = None

        # 6. Unexpected status on Start / Assimilate / RollBack and exceptions in Assimilate / Dispose
        FakeTG.start_return = "Error"
        try:
            uiapp, _ = make_uiapp()
            resp = _run_and_get(_Job(code="result = 1"), uiapp=uiapp)
            assert resp["status"] == "error"
            assert "Failed to start Revit TransactionGroup" in resp["error"]
        finally:
            FakeTG.start_return = "Started"

        FakeTG.assim_return = "RolledBack"
        try:
            safeguard.set_checker(False)
            uiapp, _ = make_uiapp()
            resp = _run_and_get(_Job(code="result = 1"), uiapp=uiapp)
            assert resp["status"] == "error"
            assert "Assimilate() returned unexpected status" in resp["error"]
        finally:
            FakeTG.assim_return = "Committed"

        FakeTG.assim_exc = RuntimeError("Assimilate exploded")
        try:
            safeguard.set_checker(False)
            events.clear()
            uiapp, _ = make_uiapp()
            resp = _run_and_get(_Job(code="result = 1"), uiapp=uiapp)
            assert resp["status"] == "error"
            assert "Assimilate() failed: Assimilate exploded" in resp["error"]
            assert "rollback" in events and "dispose" in events
        finally:
            FakeTG.assim_exc = None

        FakeTG.dispose_exc = RuntimeError("Dispose boom")
        try:
            safeguard.set_checker(False)
            uiapp, _ = make_uiapp()
            resp_clean = _run_and_get(_Job(code="result = 1"), uiapp=uiapp)
            assert resp_clean["status"] == "error"
            assert "Dispose() failed: Dispose boom" in resp_clean["error"]

            uiapp, _ = make_uiapp()
            resp_both = _run_and_get(_Job(code="raise ValueError('script-err')"), uiapp=uiapp)
            assert resp_both["status"] == "error"
            assert resp_both["error_type"] == "ValueError"
            assert "Dispose() failed: Dispose boom" in resp_both["stderr"]
        finally:
            FakeTG.dispose_exc = None
    finally:
        safeguard.set_checker(None)


def test_queued_job_timeout_cancels_before_start_and_reports_unknown_after_start(monkeypatch):
    """Exercise timeout on both sides of the queued-to-running transition (Issue 2.2)."""
    while not _queue.empty():
        _queue.get()

    fake_event = SimpleNamespace(Raise=lambda: None)
    monkeypatch.setattr(server_mod, "_bridge_event", fake_event)

    # 1. Timeout BEFORE Revit drains `_queue`: job is atomically cancelled and never executes later!
    executed_marker = []
    monkeypatch.setitem(server_mod._interactive_namespace, "_marker", executed_marker)
    resp_before = server_mod._dispatch(code="_marker.append('ran')\nresult = 99", timeout=0.02, stream=False)
    assert resp_before["status"] == "error"
    assert resp_before["error_type"] == "TimeoutError"
    assert "job cancelled" in resp_before["error"]

    # Now Revit's main thread drains `_queue` -> cancelled job MUST NOT run!
    RevitExecutionHandler().Execute(None)
    assert executed_marker == []

    # 2. Timeout AFTER `job.try_start()` transitioned to `'running'`: cannot cancel; reports outcome unknown!
    started_evt = threading.Event()
    finish_evt = threading.Event()

    def fake_bridge_raise():
        def worker():
            q_job = _queue.get(timeout=1.0)
            assert q_job.try_start() is True
            started_evt.set()
            finish_evt.wait(timeout=2.0)
            q_job.response = {"status": "success", "result": 1, "stdout": "", "stderr": ""}
            q_job.done.set()

        threading.Thread(target=worker, daemon=True).start()
        started_evt.wait(timeout=1.0)

    monkeypatch.setattr(server_mod, "_bridge_event", SimpleNamespace(Raise=fake_bridge_raise))
    try:
        resp_after = server_mod._dispatch(code="1 + 1", timeout=0.03, stream=False)
        assert resp_after["status"] == "error"
        assert resp_after["error_type"] == "TimeoutError"
        assert "final outcome is unknown" in resp_after["error"]
    finally:
        finish_evt.set()


def test_library_import_preserves_excepthook_and_hides_host_port_from_all():
    """Verify `revit_rpc` keeps `HOST`/`PORT` out of `__all__` and does not clobber `sys.excepthook` on import."""
    assert "HOST" not in revit_rpc.__all__
    assert "PORT" not in revit_rpc.__all__
    assert hasattr(revit_rpc, "HOST")
    assert hasattr(revit_rpc, "PORT")

    import importlib

    def custom_hook(exc_type, exc_val, exc_tb):
        pass

    prev = sys.excepthook
    sys.excepthook = custom_hook
    try:
        importlib.reload(revit_rpc)
        assert sys.excepthook is custom_hook
    finally:
        sys.excepthook = prev
