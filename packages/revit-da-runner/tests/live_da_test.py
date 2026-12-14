"""
Live Autodesk Platform Services (APS) Design Automation integration test suite (`pytest -m da -v`).

Required setup before running:
  1. Store APS credentials via `revit-da-runner --configure` (or `APS_CLIENT_ID` / `APS_CLIENT_SECRET`).
  2. Set `REVIRE_TEST_LOCAL_RVT` to a disposable local Revit 2026 `.rvt` file path.
  3. (Optional) Set `REVIRE_TEST_ACC_URL` to a disposable ACC Cloud Model URL (Revit 2026) to
     also exercise live 3-legged OAuth keyring caching, `--sync-token`, `OMNI_HEADLESS=1`, and
     ACC Central Model sync suppression on script/transaction errors.
"""
import contextlib
import io
import json
import os
import uuid
import zipfile

import pytest

from revit_da_runner import (
    RemoteRevitError,
    auth,
    cli_main,
    da,
    get_access_token,
    pipeline,
    resolve_aps_credentials,
)

pytestmark = pytest.mark.da


@pytest.fixture(scope="module")
def da_live_config():
    try:
        cid, csecret = resolve_aps_credentials(interactive=False)
    except Exception as exc:
        pytest.fail(
            f"APS credentials are not configured ({exc}). "
            "Run `revit-da-runner --configure` or set APS_CLIENT_ID and APS_CLIENT_SECRET, "
            "then re-run: python -m pytest -m da -v"
        )

    local_rvt = os.environ.get("REVIRE_TEST_LOCAL_RVT", "").strip()
    if not local_rvt or not os.path.isfile(local_rvt):
        pytest.fail(
            "Environment variable REVIRE_TEST_LOCAL_RVT must point to an existing disposable "
            "Revit 2026 .rvt file before running `python -m pytest -m da -v`."
        )

    acc_url = os.environ.get("REVIRE_TEST_ACC_URL", "").strip() or None
    return {
        "client_id": cid,
        "client_secret": csecret,
        "local_rvt": os.path.abspath(local_rvt),
        "acc_url": acc_url,
    }


def test_live_da_deploy_bundle_freshness_warning_and_inline_expression(da_live_config, tmp_path):
    """
    1. Explicitly deploy the local `OmniScript.bundle.zip` (`update_bundle=True`) and evaluate `'21 / 2'` (`10.5`).
    2. Verify `ensure_appbundle` with a mismatched local zip prints the `[bundle:<sha12>]` warning on `stderr`
       and leaves the active `prod` alias untouched.
    """
    local_rvt = da_live_config["local_rvt"]
    dl_dir = tmp_path / "Downloads_Deploy"
    dl_dir.mkdir()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pipeline, "_get_downloads_dir", lambda: str(dl_dir))
        res = pipeline.main(
            script="21 / 2",
            model=local_rvt,
            download_result=False,
            update_bundle=True,
        )
    assert res == 10.5

    # Check live AppBundle freshness warning against APS without replacing `prod`
    token_2lo = get_access_token(da_live_config["client_id"], da_live_config["client_secret"])
    nickname = da.get_nickname(token_2lo)
    status_before, alias_before = auth.api_request(
        "GET",
        f"{auth.DA_BASE_URL}/appbundles/{da.APPBUNDLE_NAME}/aliases/{da.ALIAS}",
        token=token_2lo,
    )
    assert status_before == 200
    prod_ver_before = alias_before["version"]

    dummy_zip = tmp_path / "DifferentClientBundle.zip"
    with zipfile.ZipFile(dummy_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("dummy.txt", "different-client-bundle-bytes")

    err_buf = io.StringIO()
    with contextlib.redirect_stderr(err_buf):
        da.ensure_appbundle(token_2lo, nickname, zip_path=str(dummy_zip), force_update=False)
    err_out = err_buf.getvalue()
    assert "WARNING: Deployed AppBundle" in err_out
    assert "--update-bundle" in err_out

    status_after, alias_after = auth.api_request(
        "GET",
        f"{auth.DA_BASE_URL}/appbundles/{da.APPBUNDLE_NAME}/aliases/{da.ALIAS}",
        token=token_2lo,
    )
    assert status_after == 200
    assert alias_after["version"] == prod_ver_before


def test_live_da_local_model_edit_per_run_dirs_files_mapping_and_exit0(da_live_config, tmp_path, monkeypatch):
    """
    Verify on a disposable local Revit 2026 `.rvt` model:
      - `Transaction.Commit()` persists into the downloaded `output_model.rvt`.
      - `sys.exit(0)` is treated as `status == 'success'`.
      - `files` exposes user `-e` inputs while hiding internal `dependencies.zip`.
      - Each CLI `main()` run creates a unique `<Downloads>/revit-da-<run_id>/` directory.
      - Re-opening the downloaded `output_model.rvt` confirms the saved model edit.
    """
    dl_dir = tmp_path / "Downloads_Edit"
    dl_dir.mkdir()
    monkeypatch.setattr(pipeline, "_get_downloads_dir", lambda: str(dl_dir))

    marker_value = f"DA_SAVED_{uuid.uuid4().hex[:8]}"
    extra_json = tmp_path / "input_meta.json"
    extra_json.write_text(json.dumps({"building": marker_value}), encoding="utf-8")

    edit_script = tmp_path / "da_edit_exit0.py"
    edit_script.write_text(
        "import colorama\n"
        "import json\n"
        "import sys\n"
        "from Autodesk.Revit.DB import Transaction\n\n"
        "with open(files['input_meta.json'], 'r', encoding='utf-8') as fh:\n"
        "    meta = json.load(fh)\n\n"
        "t = Transaction(doc, 'DA Live Test Edit')\n"
        "t.Start()\n"
        "doc.ProjectInformation.BuildingName = meta['building']\n"
        "t.Commit()\n\n"
        "result = {\n"
        "    'visible_files': sorted(files.keys()),\n"
        "    'building': doc.ProjectInformation.BuildingName,\n"
        "    'colorama_loaded': hasattr(colorama, '__name__'),\n"
        "}\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )

    res1 = pipeline.main(
        script=str(edit_script),
        model=da_live_config["local_rvt"],
        extra_files=[str(extra_json)],
        dependencies=["colorama"],
        download_result=True,
        output_path=None,
    )
    assert res1 == {
        "visible_files": ["input_meta.json"],
        "building": marker_value,
        "colorama_loaded": True,
    }

    run_dirs_after_1 = sorted(d for d in dl_dir.iterdir() if d.is_dir() and d.name.startswith("revit-da-"))
    assert len(run_dirs_after_1) == 1
    saved_rvt = run_dirs_after_1[0] / "output_model.rvt"
    assert saved_rvt.is_file() and saved_rvt.stat().st_size > 0
    assert (run_dirs_after_1[0] / "workitem_report.txt").is_file()

    # Read back `BuildingName` from the downloaded `output_model.rvt` to prove persistence
    readback = pipeline.main(
        script="doc.ProjectInformation.BuildingName",
        model=str(saved_rvt),
        download_result=False,
    )
    assert readback == marker_value

    run_dirs_after_2 = sorted(d for d in dl_dir.iterdir() if d.is_dir() and d.name.startswith("revit-da-"))
    assert len(run_dirs_after_2) == 2


@pytest.mark.parametrize(
    "case_name,script_body,expected_err_substr",
    [
        (
            "commit_then_exception",
            "from Autodesk.Revit.DB import Transaction\n"
            "t = Transaction(doc, 'Partial Edit')\n"
            "t.Start()\n"
            "doc.ProjectInformation.BuildingName = 'SHOULD_NOT_SAVE_EXC'\n"
            "t.Commit()\n"
            "raise RuntimeError('abort after commit')\n",
            "abort after commit",
        ),
        (
            "commit_then_non_json",
            "from Autodesk.Revit.DB import Transaction\n"
            "t = Transaction(doc, 'Bad Result Edit')\n"
            "t.Start()\n"
            "doc.ProjectInformation.BuildingName = 'SHOULD_NOT_SAVE_JSON'\n"
            "t.Commit()\n"
            "result = doc.ProjectInformation\n",
            "not JSON-serialisable",
        ),
        (
            "unclosed_transaction",
            "from Autodesk.Revit.DB import Transaction\n"
            "LEAKED_TX = Transaction(doc, 'Unclosed Edit')\n"
            "LEAKED_TX.Start()\n"
            "doc.ProjectInformation.BuildingName = 'SHOULD_NOT_SAVE_OPEN_TX'\n"
            "result = 'unexpected'\n",
            "left a Revit Transaction open",
        ),
    ],
)
def test_live_da_failure_cases_skip_model_save_and_report_cleanup(
    da_live_config, tmp_path, monkeypatch, case_name, script_body, expected_err_substr
):
    """Verify failing scripts, invalid results, and open transactions suppress DA model save and report errors."""
    dl_dir = tmp_path / f"Downloads_{case_name}"
    dl_dir.mkdir()
    monkeypatch.setattr(pipeline, "_get_downloads_dir", lambda: str(dl_dir))

    script_file = tmp_path / f"{case_name}.py"
    script_file.write_text(script_body, encoding="utf-8")

    with pytest.raises(RemoteRevitError) as exc_info:
        pipeline.main(
            script=str(script_file),
            model=da_live_config["local_rvt"],
            download_result=True,
            output_path=None,
        )

    msg = str(exc_info.value)
    assert expected_err_substr in msg
    if case_name == "unclosed_transaction":
        assert "rollback was confirmed" in msg or "rollback could NOT be confirmed" in msg

    run_dirs = [d for d in dl_dir.iterdir() if d.is_dir() and d.name.startswith("revit-da-")]
    assert len(run_dirs) == 1
    assert not (run_dirs[0] / "output_model.rvt").exists()
    report_txt = (run_dirs[0] / "workitem_report.txt").read_text(encoding="utf-8", errors="replace")
    assert "Skipping model save/sync" in report_txt


def test_live_da_acc_cloud_model_keyring_sync_token_headless_and_sync_suppression(
    da_live_config, tmp_path, monkeypatch
):
    """
    Optional ACC Cloud Model check (runs when `REVIRE_TEST_ACC_URL` is set):
      1. Verifies local app-scoped `token_cache_<hash>.json` omits `refresh_token` when `keyring` is active.
      2. Runs `revit-da-runner --sync-token` to publish the refresh token to persistent OSS state.
      3. Verifies `OMNI_HEADLESS=1` authenticates from cloud state and reads baseline `BuildingName`.
      4. Verifies failing and unclosed-transaction `--sync` runs skip `SynchronizeWithCentral` / `SaveCloudModel`
         and leave the ACC Cloud Model untouched.
    """
    acc_url = da_live_config["acc_url"]
    if not acc_url:
        pytest.skip("Set REVIRE_TEST_ACC_URL to a disposable ACC Cloud Model URL to run live ACC tests.")

    dl_dir = tmp_path / "Downloads_ACC"
    dl_dir.mkdir()
    monkeypatch.setattr(pipeline, "_get_downloads_dir", lambda: str(dl_dir))

    cid = da_live_config["client_id"]
    csecret = da_live_config["client_secret"]

    # 1. Obtain/refresh desktop 3LO token locally and verify refresh_token is in keyring, not JSON
    auth.get_3legged_token(cid, csecret, headless=False, sync_to_cloud=False)
    local_cache_file = auth._get_local_token_cache_path(cid)
    if os.path.isfile(local_cache_file) and auth._keyring_get(auth._get_3lo_keyring_username(cid)):
        cache_json = json.loads(open(local_cache_file, "r", encoding="utf-8").read())
        assert "refresh_token" not in cache_json

    # 2. Explicit `--sync-token`
    cli_main(["--sync-token"])

    # 3. Headless read of baseline `BuildingName` from ACC Cloud Model
    monkeypatch.setenv("OMNI_HEADLESS", "1")
    baseline_building = (
        pipeline.main(
            script="doc.ProjectInformation.BuildingName",
            model=acc_url,
            sync_with_central=False,
            download_result=False,
        )
        or ""
    )

    # 4. Failing `--sync` and open-transaction `--sync` runs must NOT sync partial edits to ACC!
    fail_sync_script = tmp_path / "acc_fail_sync.py"
    fail_sync_script.write_text(
        "from Autodesk.Revit.DB import Transaction\n"
        "t = Transaction(doc, 'ACC Partial Edit')\n"
        "t.Start()\n"
        "doc.ProjectInformation.BuildingName = 'ACC_MUST_NOT_SYNC'\n"
        "t.Commit()\n"
        "raise RuntimeError('abort ACC sync')\n",
        encoding="utf-8",
    )
    with pytest.raises(RemoteRevitError, match="abort ACC sync"):
        pipeline.main(
            script=str(fail_sync_script),
            model=acc_url,
            sync_with_central=True,
            download_result=False,
        )

    open_tx_sync_script = tmp_path / "acc_open_tx_sync.py"
    open_tx_sync_script.write_text(
        "from Autodesk.Revit.DB import Transaction\n"
        "LEAKED = Transaction(doc, 'ACC Unclosed Edit')\n"
        "LEAKED.Start()\n"
        "doc.ProjectInformation.BuildingName = 'ACC_UNCLOSED_MUST_NOT_SYNC'\n",
        encoding="utf-8",
    )
    with pytest.raises(RemoteRevitError, match="left a Revit Transaction open"):
        pipeline.main(
            script=str(open_tx_sync_script),
            model=acc_url,
            sync_with_central=True,
            download_result=False,
        )

    after_building = (
        pipeline.main(
            script="doc.ProjectInformation.BuildingName",
            model=acc_url,
            sync_with_central=False,
            download_result=False,
        )
        or ""
    )
    assert after_building == baseline_building
