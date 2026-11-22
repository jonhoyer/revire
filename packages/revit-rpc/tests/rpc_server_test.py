"""
Tests that verify `RevitExecutionHandler`, SPEC.md builtins (`doc`, `app`, `files`),
and live NDJSON streaming.
"""
import builtins
from revit_rpc.server import RevitExecutionHandler, _Job, _queue


def _run_and_get(job):
    while not _queue.empty():
        _queue.get()
    _queue.put(job)
    RevitExecutionHandler().Execute(None)
    assert job.done.is_set()
    return job.response


def test_revit_execution_handler_success():
    """Verify that `Execute` runs a queued job and stores the result on it."""
    job = _Job(code="result = 5 + 7")
    response = _run_and_get(job)

    assert response["status"] == "success"
    assert response["result"] == 12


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
    """Verify host PYTHONHOME/PYTHONPATH/PYTHONSTARTUP are hidden during execution (so child Python processes boot cleanly) and restored afterward."""
    import os
    import sys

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
    # Host process environment is restored right after the job finishes
    assert os.environ.get("PYTHONHOME") == bogus_home
    assert os.environ.get("PYTHONPATH") == bogus_path


def test_rpc_server_blocks_browser_csrf_text_plain_and_dns_rebinding(monkeypatch, tmp_path):
    """Verify loopback server blocks browser Origin/Sec-Fetch-Site CSRF, text/plain POSTs, and DNS rebinding."""
    import json
    import threading
    import urllib.error
    import urllib.request
    from revit_rpc import safeguard, server as server_mod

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
        # 1. Legitimate non-browser JSON POST succeeds
        status, data = raw_post({"Content-Type": "application/json"})
        assert status == 200
        assert data["result"] == 2

        # 2. Browser simple-request CSRF with Content-Type: text/plain is rejected (415)
        status_tp, _ = raw_post({"Content-Type": "text/plain"})
        assert status_tp == 415

        # 3. Cross-origin browser POST (Origin or Sec-Fetch-Site: cross-site) is rejected (403)
        status_orig, _ = raw_post({"Content-Type": "application/json", "Origin": "https://evil.example"})
        assert status_orig == 403
        status_sfs, _ = raw_post({"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"})
        assert status_sfs == 403

        # 4. DNS-rebinding non-loopback Host header on loopback server is rejected (403)
        status_dns, _ = raw_post({"Content-Type": "application/json", "Host": "evil.rebind.example:9001"})
        assert status_dns == 403

        # 5. Loopback Host variants (localhost) succeed
        status_lh, data_lh = raw_post({"Content-Type": "application/json", "Host": f"localhost:{port}"})
        assert status_lh == 200
        assert data_lh["result"] == 2
    finally:
        httpd.shutdown()
        httpd.server_close()

    # Verify safeguard accepts static bools as well as callables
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
    from types import SimpleNamespace
    from revit_rpc import server as server_mod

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



