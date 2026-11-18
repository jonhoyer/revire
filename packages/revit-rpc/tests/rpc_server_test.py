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


