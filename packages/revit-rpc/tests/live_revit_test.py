"""
Live desktop Autodesk Revit integration test suite (`pytest -m revit -v`).

Requires an open Autodesk Revit session running the `revit-rpc` background server
(installed via `RevitPythonServer.msi` or pyRevit `startup.py`).

Safety guarantees:
  - Creates its own disposable `.rvt` project files inside `tmp_path` via
    `app.NewProjectDocument(UnitSystem.Metric)` so user documents are never mutated.
  - Saves and restores the host add-in's `revit_rpc.safeguard` checker callback on teardown.
  - Closes temporary `.rvt` documents cleanly on teardown (respecting Revit's rule
    that the currently active UI document cannot be closed before activating another).
"""
import io
import json
from unittest.mock import patch

import pytest

from revit_rpc import (
    RemoteRevitError,
    cli,
    discover_instances,
    exec_code,
    run,
)

pytestmark = pytest.mark.revit


def _set_remote_safeguard(enabled):
    """Temporarily set `revit_rpc.safeguard` inside the live Revit session (`True` or `False`)."""
    exec_code(f"import revit_rpc.safeguard as _sg\n_sg.set_checker({bool(enabled)!r})")


@pytest.fixture(scope="module")
def live_revit_session(tmp_path_factory):
    instances = discover_instances()
    if not instances:
        pytest.fail(
            "No active Revit RPC instance found on the configured host/port range. "
            "Open Autodesk Revit with RevitPythonServer (or pyRevit startup.py) running, "
            "then re-run: python -m pytest -m revit -v"
        )

    scratch_dir = tmp_path_factory.mktemp("revire_live_revit")
    primary_rvt = str(scratch_dir / "Disposable_RPC_Primary.rvt")

    # Record original safeguard callback. If no document is open (`doc is None`), create and
    # activate a disposable blank metric .rvt file (safe because `run_guarded` skips starting a
    # `TransactionGroup` when `doc is None`). If a `Disposable_RPC_*` document is already open
    # from a prior run, reuse it without calling `OpenAndActivateDocument` (which Revit rejects
    # with `InternalException` while a `TransactionGroup` is active on an open document).
    setup_code = f"""
import revit_rpc.safeguard as _sg
from Autodesk.Revit.DB import SaveAsOptions, UnitSystem

_revire_orig_checker = _sg._checker_fn
_cur_title = doc.Title if doc is not None else None

if _cur_title is None:
    _d = app.NewProjectDocument(UnitSystem.Metric)
    _opts = SaveAsOptions()
    _opts.OverwriteExistingFile = True
    _d.SaveAs({primary_rvt!r}, _opts)
    _d.Close(False)
    __revit__.OpenAndActivateDocument({primary_rvt!r})
    _active_title = __revit__.ActiveUIDocument.Document.Title
    _reused_user_doc = False
elif "Disposable_RPC_" in _cur_title:
    _active_title = _cur_title
    _reused_user_doc = False
else:
    _active_title = _cur_title
    _reused_user_doc = True

result = {{
    "version": str(app.VersionNumber),
    "active_title": _active_title,
    "reused_user_doc": _reused_user_doc,
    "initial_safeguard_enabled": bool(_sg.is_enabled()),
}}
"""
    info = exec_code(setup_code)
    if info.get("reused_user_doc"):
        pytest.fail(
            f"Revit currently has non-disposable document {info['active_title']!r} open. "
            "Close open documents in Revit before running `pytest -m revit -v` so the suite "
            "can create and mutate a disposable `.rvt` file safely."
        )

    try:
        yield {
            "scratch_dir": scratch_dir,
            "primary_rvt": primary_rvt,
            "active_title": info["active_title"],
            "info": info,
        }
    finally:
        # Restore original safeguard checker and close any non-active Disposable_RPC_* docs
        try:
            exec_code("import revit_rpc.safeguard as _sg\n_sg.set_checker(_revire_orig_checker)")
        except Exception:
            pass

        try:
            exec_code(
                """
_active = __revit__.ActiveUIDocument.Document if __revit__.ActiveUIDocument else None
for _doc in list(app.Documents):
    if _active is not None and _doc.Equals(_active):
        continue
    if "Disposable_RPC_" in (_doc.Title or ""):
        try:
            _doc.Close(False)
        except Exception:
            pass
"""
            )
        except Exception:
            pass


def test_live_revit_discovery_inline_eval_stale_result_and_document_metadata(live_revit_session):
    """Verify `status` discovery, inline expression evaluation (`21 / 2`), stale `result` clearing, and live `/info` document tracking."""
    active_title = live_revit_session["active_title"]

    # 1. Inline expressions and active document title
    title = exec_code("doc.Title")
    assert active_title in title
    assert exec_code("21 / 2") == 10.5

    # 2. `/exec` statement clearing stale `result`
    assert exec_code("result = 'transient_value'") == "transient_value"
    assert exec_code("_unused = 123") is None

    # 3. `revit-rpc status` and `/info` reflect the active document
    buf1 = io.StringIO()
    with patch("sys.stdout", buf1):
        cli.main(["status"])
    assert active_title in buf1.getvalue()

    instances = discover_instances()
    assert any(active_title in (inst.get("document") or "") for inst in instances)


def test_live_revit_safeguard_on_rolls_back_clean_commit(live_revit_session, tmp_path):
    """When safeguard is ON, a script that commits a `Transaction` returns its `result` while rolling back the model."""
    _set_remote_safeguard(True)

    baseline = exec_code("doc.ProjectInformation.BuildingName") or ""
    script = tmp_path / "safeguard_on_edit.py"
    script.write_text(
        "from Autodesk.Revit.DB import Transaction\n"
        "t = Transaction(doc, 'Safeguard ON Edit')\n"
        "t.Start()\n"
        "doc.ProjectInformation.BuildingName = 'SAFEGUARD_ON_TEMP_VALUE'\n"
        "t.Commit()\n"
        "result = doc.ProjectInformation.BuildingName\n",
        encoding="utf-8",
    )

    returned = run(str(script), install_deps=False)
    assert returned == "SAFEGUARD_ON_TEMP_VALUE"

    # Model state must be unchanged because outer TransactionGroup rolled back!
    after = exec_code("doc.ProjectInformation.BuildingName") or ""
    assert after == baseline


def test_live_revit_safeguard_off_persists_clean_commit_and_rolls_back_failures(live_revit_session, tmp_path):
    """
    When safeguard is OFF:
      1. Clean committed `Transaction` persists in the model (`TransactionGroup.Assimilate()`).
      2. Committed `Transaction` followed by an unhandled exception rolls back cleanly.
      3. Committed `Transaction` followed by a non-JSON `result` rolls back cleanly with `TypeError`.
      4. Leaving an inner `Transaction` open fails with an explicit rollback confirmation report.
    """
    _set_remote_safeguard(False)

    # 1. Clean commit persists
    persist_script = tmp_path / "persist_edit.py"
    persist_script.write_text(
        "from Autodesk.Revit.DB import Transaction\n"
        "t = Transaction(doc, 'Persist Baseline')\n"
        "t.Start()\n"
        "doc.ProjectInformation.BuildingName = 'PERSISTED_V1_OK'\n"
        "t.Commit()\n"
        "result = doc.ProjectInformation.BuildingName\n",
        encoding="utf-8",
    )
    assert run(str(persist_script), install_deps=False) == "PERSISTED_V1_OK"
    assert exec_code("doc.ProjectInformation.BuildingName") == "PERSISTED_V1_OK"

    # 2. Committed edit followed by unhandled exception -> rolled back!
    crash_script = tmp_path / "commit_then_crash.py"
    crash_script.write_text(
        "from Autodesk.Revit.DB import Transaction\n"
        "t = Transaction(doc, 'Partial Before Exception')\n"
        "t.Start()\n"
        "doc.ProjectInformation.BuildingName = 'MUST_ROLLBACK_ON_EXCEPTION'\n"
        "t.Commit()\n"
        "raise ValueError('intentional failure after commit')\n",
        encoding="utf-8",
    )
    with pytest.raises(RemoteRevitError) as exc_info:
        run(str(crash_script), install_deps=False)
    assert exc_info.value.error_type == "ValueError"
    assert "intentional failure after commit" in str(exc_info.value)
    assert exec_code("doc.ProjectInformation.BuildingName") == "PERSISTED_V1_OK"

    # 3. Committed edit followed by non-JSON `result` -> rolled back!
    bad_json_script = tmp_path / "commit_then_non_json.py"
    bad_json_script.write_text(
        "from Autodesk.Revit.DB import Transaction\n"
        "t = Transaction(doc, 'Partial Before Non-JSON')\n"
        "t.Start()\n"
        "doc.ProjectInformation.BuildingName = 'MUST_ROLLBACK_ON_BAD_RESULT'\n"
        "t.Commit()\n"
        "result = doc.ProjectInformation\n",
        encoding="utf-8",
    )
    with pytest.raises(RemoteRevitError) as json_exc:
        run(str(bad_json_script), install_deps=False)
    assert json_exc.value.error_type == "TypeError"
    assert "not JSON-serialisable" in str(json_exc.value)
    assert exec_code("doc.ProjectInformation.BuildingName") == "PERSISTED_V1_OK"

    # 4. Script leaves inner `Transaction` open (`doc.IsModifiable == True`); outer TransactionGroup rolls back cleanly
    open_tx_script = tmp_path / "leave_tx_open.py"
    open_tx_script.write_text(
        "from Autodesk.Revit.DB import Transaction\n"
        "GLOBAL_LEAKED_TX = Transaction(doc, 'Unclosed Inner Transaction')\n"
        "GLOBAL_LEAKED_TX.Start()\n"
        "doc.ProjectInformation.BuildingName = 'UNCLOSED_EDIT'\n"
        "result = 'should_not_succeed'\n",
        encoding="utf-8",
    )
    with pytest.raises(RemoteRevitError) as open_exc:
        run(str(open_tx_script), install_deps=False)
    err_msg = str(open_exc.value)
    assert "left a Revit Transaction open" in err_msg
    assert "rollback was confirmed" in err_msg or "rollback could NOT be confirmed" in err_msg
    assert exec_code("doc.ProjectInformation.BuildingName") == "PERSISTED_V1_OK"


def test_live_revit_package_extra_files_and_remote_staging(live_revit_session, tmp_path):
    """Verify multi-file package execution, `files` builtin, `sys.exit(0)`, and `--remote` delta staging against live Revit."""
    _set_remote_safeguard(True)

    proj = tmp_path / "live_pkg_proj"
    pkg = proj / "checker_pkg"
    pkg.mkdir(parents=True)
    (proj / "pyproject.toml").write_text('[project]\nname = "checker-pkg"\ndependencies = []\n', encoding="utf-8")
    # Secret `.env` must be excluded from remote staging without breaking package execution
    (proj / ".env").write_text("SHOULD_NOT_STAGE=secret\n", encoding="utf-8")
    (pkg / "__init__.py").write_text("TAG = 'LIVE_PKG'\n", encoding="utf-8")
    (pkg / "__main__.py").write_text(
        "import json, os, sys\n"
        "from checker_pkg import TAG\n"
        "with open(files['params.json'], 'r', encoding='utf-8') as f:\n"
        "    cfg = json.load(f)\n"
        "result = {\n"
        "    'tag': TAG,\n"
        "    'doc_title': doc.Title,\n"
        "    'arg': sys.argv[1],\n"
        "    'scale': cfg['scale'],\n"
        "    'env_leaked': os.path.exists(os.path.join(os.getcwd(), '.env')),\n"
        "}\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )

    extra_json = tmp_path / "params.json"
    extra_json.write_text(json.dumps({"scale": 7}), encoding="utf-8")

    res = run(
        str(proj),
        cli_args=["--verify"],
        extra_files=[str(extra_json)],
        remote=True,
        install_deps=False,
    )
    assert res["tag"] == "LIVE_PKG"
    assert live_revit_session["active_title"] in res["doc_title"]
    assert res["arg"] == "--verify"
    assert res["scale"] == 7
    assert res["env_leaked"] is False
