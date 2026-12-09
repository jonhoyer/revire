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
    secondary_rvt = str(scratch_dir / "Disposable_RPC_Secondary.rvt")
    open_tx_rvt = str(scratch_dir / "Disposable_RPC_OpenTx.rvt")

    # Record original safeguard callback + original active document path (if saved on disk),
    # create disposable blank metric .rvt files, and activate `primary_rvt`.
    setup_code = f"""
import os
import revit_rpc.safeguard as _sg
from Autodesk.Revit.DB import SaveAsOptions, UnitSystem

_revire_orig_checker = _sg._checker_fn
_revire_orig_doc_path = ""
if uidoc is not None and uidoc.Document is not None and uidoc.Document.PathName:
    if os.path.isfile(uidoc.Document.PathName):
        _revire_orig_doc_path = uidoc.Document.PathName

for _p in ({primary_rvt!r}, {secondary_rvt!r}, {open_tx_rvt!r}):
    _d = app.NewProjectDocument(UnitSystem.Metric)
    _opts = SaveAsOptions()
    _opts.OverwriteExistingFile = True
    _d.SaveAs(_p, _opts)
    _d.Close(False)

__revit__.OpenAndActivateDocument({primary_rvt!r})
result = {{
    "version": str(app.VersionNumber),
    "active_title": __revit__.ActiveUIDocument.Document.Title,
    "orig_doc_path": _revire_orig_doc_path,
    "initial_safeguard_enabled": bool(_sg.is_enabled()),
}}
"""
    info = exec_code(setup_code)

    try:
        yield {
            "scratch_dir": scratch_dir,
            "primary_rvt": primary_rvt,
            "secondary_rvt": secondary_rvt,
            "open_tx_rvt": open_tx_rvt,
            "info": info,
        }
    finally:
        # Restore original safeguard checker and clean up temporary documents safely
        orig_path = info.get("orig_doc_path") or ""
        try:
            exec_code("import revit_rpc.safeguard as _sg\n_sg.set_checker(_revire_orig_checker)")
        except Exception:
            pass

        try:
            # Activate original user document if available, else activate `secondary_rvt`
            # so `primary_rvt` and `open_tx_rvt` are non-active and can be closed cleanly.
            fallback_active = orig_path if orig_path else secondary_rvt
            exec_code(f"__revit__.OpenAndActivateDocument({fallback_active!r})")
            close_targets = [primary_rvt, open_tx_rvt]
            if orig_path:
                close_targets.append(secondary_rvt)
            exec_code(
                f"""
_targets = set({[p.lower() for p in close_targets]!r})
_active = __revit__.ActiveUIDocument.Document if __revit__.ActiveUIDocument else None
for _doc in list(app.Documents):
    if _active is not None and _doc.Equals(_active):
        continue
    if (_doc.PathName or "").lower() in _targets:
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
    # 1. Inline expressions and active document title
    title = exec_code("doc.Title")
    assert "Disposable_RPC_Primary" in title
    assert exec_code("21 / 2") == 10.5

    # 2. `/exec` statement clearing stale `result`
    assert exec_code("result = 'transient_value'") == "transient_value"
    assert exec_code("_unused = 123") is None

    # 3. `revit-rpc status` reflects the active document (`Disposable_RPC_Primary`)
    buf1 = io.StringIO()
    with patch("sys.stdout", buf1):
        cli.main(["status"])
    assert "Disposable_RPC_Primary" in buf1.getvalue()

    # 4. Switching active document updates `/info` metadata (`ViewActivated` / `DocumentOpened`)
    sec_rvt = live_revit_session["secondary_rvt"]
    prim_rvt = live_revit_session["primary_rvt"]
    exec_code(f"__revit__.OpenAndActivateDocument({sec_rvt!r})")
    try:
        instances = discover_instances()
        assert any("Disposable_RPC_Secondary" in (inst.get("document") or "") for inst in instances)
    finally:
        exec_code(f"__revit__.OpenAndActivateDocument({prim_rvt!r})")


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

    # 4. Script leaves inner `Transaction` open (`doc.IsModifiable == True`) on dedicated scratch model
    open_tx_rvt = live_revit_session["open_tx_rvt"]
    prim_rvt = live_revit_session["primary_rvt"]
    exec_code(f"__revit__.OpenAndActivateDocument({open_tx_rvt!r})")
    try:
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
    finally:
        exec_code(f"__revit__.OpenAndActivateDocument({prim_rvt!r})")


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
    assert "Disposable_RPC_Primary" in res["doc_title"]
    assert res["arg"] == "--verify"
    assert res["scale"] == 7
    assert res["env_leaked"] is False
