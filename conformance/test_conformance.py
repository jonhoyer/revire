"""
Dual-runner conformance test suite (`SPEC.md` v1).

Executes the portable fixture scripts under `conformance/fixtures/` against BOTH:
  1. `revit-rpc` (`_Job` + `RevitExecutionHandler` + `resolve_target`)
  2. `revit-da-runner` (`resolve_da_script` + `OmniScript`'s `_run_omniscript_file` bootstrapper from `Python.cs`)

and asserts that both runners produce identical `status`, `result`, `stdout`, `stderr`, and `error_type`.
"""
import builtins
import json
import os
import re

from revit_wire import resolve_da_script, resolve_target
from revit_rpc.server import RevitExecutionHandler, _Job, _queue

FIXTURES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
PYTHON_CS_PATH = os.path.abspath(
    os.path.join(
        os.path.dirname(__file__),
        "..",
        "packages",
        "revit-da-runner",
        "dotnet",
        "OmniScript",
        "Python.cs",
    )
)


def _extract_omniscript_runner_code():
    with open(PYTHON_CS_PATH, "r", encoding="utf-8") as fh:
        cs_source = fh.read()
    m = re.search(r'RunnerBootstrapCode\s*=\s*@"([\s\S]*?)";', cs_source)
    assert m is not None, "Could not extract RunnerBootstrapCode from Python.cs"
    return m.group(1)


def _run_on_revit_rpc(target_path, cli_args=None, files=None, inline=False):
    if inline:
        job = _Job(code=target_path, files=files or {})
    else:
        resolved = resolve_target(target_path, cli_args=cli_args)
        argv = [resolved.entry_file] + list(cli_args or [])
        job = _Job(
            file=resolved.entry_file,
            argv=argv,
            cwd=resolved.project_root,
            paths=resolved.sys_paths,
            files=files or {},
        )
    while not _queue.empty():
        _queue.get()
    _queue.put(job)
    RevitExecutionHandler().Execute(None)
    return job.response


def _run_on_da_runner(target_path, tmp_path, cli_args=None, files=None, return_raw=False):
    script_bytes, _ = resolve_da_script(target_path, cli_args=cli_args)
    work_dir = tmp_path / "da_sandbox"
    work_dir.mkdir(parents=True, exist_ok=True)
    script_file = work_dir / "script.py"
    script_file.write_bytes(script_bytes)

    runner_code = _extract_omniscript_runner_code()
    scope = {}
    exec(compile(runner_code, "<Python.cs:RunnerBootstrapCode>", "exec"), scope)
    run_fn = scope["_run_omniscript_file"]

    old_cwd = os.getcwd()
    try:
        builtins.doc = None
        builtins.app = None
        builtins.__revit__ = None
        builtins.files = dict(files or {})
        raw_json = run_fn(str(script_file))
        if return_raw:
            return raw_json, json.loads(raw_json)
        return json.loads(raw_json)
    finally:
        os.chdir(old_cwd)


def test_conformance_portable_globals_and_files(tmp_path):
    fixture = os.path.join(FIXTURES_DIR, "inspect_globals.py")
    extra = {"a.ifc": "/tmp/a.ifc", "b.json": "/tmp/b.json"}

    rpc_env = _run_on_revit_rpc(fixture, files=extra)
    da_env = _run_on_da_runner(fixture, tmp_path, files=extra)

    assert rpc_env["status"] == da_env["status"] == "success"
    assert rpc_env["result"] == da_env["result"] == {
        "has_doc": True,
        "has_app": True,
        "files_keys": ["a.ifc", "b.json"],
    }
    assert rpc_env["stdout"] == da_env["stdout"] == "Inspecting SPEC.md globals...\n"


def test_conformance_package_layout_imports_and_sys_argv(tmp_path):
    fixture_pkg = os.path.join(FIXTURES_DIR, "sample_pkg")
    cli_args = ["--value", "9", "--mult", "5"]

    rpc_env = _run_on_revit_rpc(fixture_pkg, cli_args=cli_args)
    da_env = _run_on_da_runner(fixture_pkg, tmp_path, cli_args=cli_args)

    assert rpc_env["status"] == da_env["status"] == "success"
    assert rpc_env["result"] == da_env["result"] == {"tag": "PORTABLE", "computed": 45}
    assert rpc_env["stdout"] == da_env["stdout"] == "PORTABLE=45\n"


def test_conformance_non_json_result_rejected_with_type_error(tmp_path):
    fixture = os.path.join(FIXTURES_DIR, "non_json_result.py")

    rpc_env = _run_on_revit_rpc(fixture)
    da_env = _run_on_da_runner(fixture, tmp_path)

    assert rpc_env["status"] == da_env["status"] == "error"
    assert rpc_env["error_type"] == da_env["error_type"] == "TypeError"
    assert "not JSON-serialisable" in rpc_env["error"]
    assert "not JSON-serialisable" in da_env["error"]


def test_conformance_exception_captures_stdout_stderr_and_traceback(tmp_path):
    fixture = os.path.join(FIXTURES_DIR, "failing_script.py")

    rpc_env = _run_on_revit_rpc(fixture)
    da_env = _run_on_da_runner(fixture, tmp_path)

    assert rpc_env["status"] == da_env["status"] == "error"
    assert rpc_env["error_type"] == da_env["error_type"] == "ValueError"
    assert rpc_env["error"] == da_env["error"] == "portable failure message"
    assert rpc_env["stdout"] == da_env["stdout"] == "stdout before crash\n"
    assert rpc_env["stderr"] == da_env["stderr"] == "stderr before crash\n"
    assert "ValueError: portable failure message" in rpc_env["traceback"]
    assert "ValueError: portable failure message" in da_env["traceback"]


def test_conformance_future_annotations_and_sibling_imports(tmp_path):
    proj_dir = tmp_path / "standalone_with_sibling"
    proj_dir.mkdir()
    (proj_dir / "local_helper.py").write_text(
        "def format_label(cat: str, count: int) -> str:\n    return f'{cat}:{count}'\n",
        encoding="utf-8",
    )
    script = proj_dir / "check_future.py"
    script.write_text(
        "from __future__ import annotations\n"
        "import argparse\n"
        "import local_helper\n\n"
        "parser = argparse.ArgumentParser()\n"
        "parser.add_argument('--cat', default='OST_Walls')\n"
        "parser.add_argument('--n', type=int, default=3)\n"
        "args = parser.parse_args()\n"
        "result = local_helper.format_label(args.cat, args.n)\n",
        encoding="utf-8",
    )

    cli_args = ["--cat", "OST_Doors", "--n", "12"]
    rpc_env = _run_on_revit_rpc(str(script), cli_args=cli_args)
    da_env = _run_on_da_runner(str(script), tmp_path, cli_args=cli_args)

    assert rpc_env["status"] == da_env["status"] == "success"
    assert rpc_env["result"] == da_env["result"] == "OST_Doors:12"


def test_conformance_inline_expression_system_exit_argparse_help_and_null_result(tmp_path):
    """
    Verify Issue 7.5 parity across `revit-rpc` and `revit-da-runner`:
      - Inline expression `'21 / 2'` returns `10.5`
      - `sys.exit(0)` and `argparse --help` succeed (`status == 'success'`)
      - `sys.exit(2)` fails (`status == 'error'`, `error_type == 'SystemExit'`)
      - `result = None` preserves explicit `'result': None` key on both runners
    """
    # 1. Inline expression with division slash: `21 / 2` -> `10.5`
    rpc_expr = _run_on_revit_rpc("21 / 2", inline=True)
    da_expr = _run_on_da_runner("21 / 2", tmp_path / "expr")
    assert rpc_expr["status"] == da_expr["status"] == "success"
    assert rpc_expr["result"] == da_expr["result"] == 10.5

    # 2. `sys.exit(0)` -> clean success, explicit `"result": null` serialized
    exit0_script = tmp_path / "exit0.py"
    exit0_script.write_text("import sys\nprint('done cleanly')\nsys.exit(0)\n", encoding="utf-8")
    rpc_exit0 = _run_on_revit_rpc(str(exit0_script))
    raw_da_exit0, da_exit0 = _run_on_da_runner(str(exit0_script), tmp_path / "e0", return_raw=True)
    assert rpc_exit0["status"] == da_exit0["status"] == "success"
    assert "result" in rpc_exit0 and rpc_exit0["result"] is None
    assert "result" in da_exit0 and da_exit0["result"] is None
    assert '"result": null' in raw_da_exit0 or '"result":null' in raw_da_exit0
    assert rpc_exit0["stdout"] == da_exit0["stdout"] == "done cleanly\n"

    # 3. `argparse --help` (raises `SystemExit(0)`) -> clean success with help text on stdout
    help_script = tmp_path / "cli_help.py"
    help_script.write_text(
        "import argparse\n"
        "p = argparse.ArgumentParser(prog='wall-tool')\n"
        "p.add_argument('--level')\n"
        "p.parse_args()\n",
        encoding="utf-8",
    )
    rpc_help = _run_on_revit_rpc(str(help_script), cli_args=["--help"])
    da_help = _run_on_da_runner(str(help_script), tmp_path / "hlp", cli_args=["--help"])
    assert rpc_help["status"] == da_help["status"] == "success"
    assert "--level" in rpc_help["stdout"] and "--level" in da_help["stdout"]

    # 4. Non-zero `sys.exit(2)` -> error envelope (`SystemExit`)
    exit2_script = tmp_path / "exit2.py"
    exit2_script.write_text("import sys\nsys.exit(2)\n", encoding="utf-8")
    rpc_exit2 = _run_on_revit_rpc(str(exit2_script))
    da_exit2 = _run_on_da_runner(str(exit2_script), tmp_path / "e2")
    assert rpc_exit2["status"] == da_exit2["status"] == "error"
    assert rpc_exit2["error_type"] == da_exit2["error_type"] == "SystemExit"
