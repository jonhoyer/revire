"""
Live Autodesk Platform Services (APS) Design Automation integration test suite (`pytest -m da -v -s`).

Required setup before running:
  1. Store APS credentials via `revit-da-runner --configure` (or `APS_CLIENT_ID` / `APS_CLIENT_SECRET`).
  2. Set `REVIRE_TEST_LOCAL_RVT` to a disposable local Revit 2026 `.rvt` file path.
  3. (Optional) Set `REVIRE_TEST_ACC_URL` to a disposable ACC Cloud Model URL (Revit 2026) to
     also exercise live 3-legged OAuth keyring caching, `--sync-token`, `OMNI_HEADLESS=1`, and
     ACC Central Model sync suppression on script/transaction errors.

Concurrency & CLI tracking:
  - Deploys the local `OmniScript.bundle.zip` (`update_bundle=True`) and caches the input `.rvt` once up front.
  - Submits all selected local-model WorkItems concurrently so they wait in the APS queue in parallel (1x queue wait),
    printing a live side-by-side status dashboard from the main thread and cancelling all active WorkItems on `Ctrl+C`.
"""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import json
import os
import threading
import time
import uuid
import zipfile

import pytest

from revit_da_runner import (
    RemoteRevitError,
    auth,
    cli_main,
    da,
    get_access_token,
    oss,
    pipeline,
    resolve_aps_credentials,
)

pytestmark = pytest.mark.da


FAILURE_CASES = [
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
]


@pytest.fixture(scope="module")
def da_live_config():
    try:
        cid, _ = resolve_aps_credentials(interactive=False)
    except Exception as exc:
        pytest.fail(
            f"APS credentials are not configured ({exc}). "
            "Run `revit-da-runner --configure` or set APS_CLIENT_ID and APS_CLIENT_SECRET, "
            "then re-run: python -m pytest -m da -v -s"
        )

    local_rvt = os.environ.get("REVIRE_TEST_LOCAL_RVT", "").strip()
    if not local_rvt or not os.path.isfile(local_rvt):
        pytest.fail(
            "Environment variable REVIRE_TEST_LOCAL_RVT must point to an existing disposable "
            "Revit 2026 .rvt file before running `python -m pytest -m da -v -s`."
        )

    acc_url = os.environ.get("REVIRE_TEST_ACC_URL", "").strip() or None
    return {
        "client_id": cid,
        "local_rvt": os.path.abspath(local_rvt),
        "acc_url": acc_url,
    }


def _run_concurrent_pipeline_batch(job_specs):
    """
    Execute multiple `pipeline.main(...)` calls concurrently with isolated per-job Download directories,
    coordinated main-thread APS polling, a live side-by-side queue status line, and `Ctrl+C` cleanup.

    `job_specs`: list of dicts `{"label": str, "dl_dir": Path, "kwargs": dict}`.
    Returns `{label: {"result": Any, "error": BaseException | None, "dl_dir": Path}}`.
    """
    if not job_specs:
        return {}

    tls = threading.local()
    orig_get_downloads_dir = pipeline._get_downloads_dir
    orig_pipeline_run_workitem = pipeline.run_workitem

    submitted_lock = threading.Lock()
    submitted_entries = {}  # label -> dict with workitem metadata & completion event
    all_submitted_event = threading.Event()
    expected_count = len(job_specs)
    submission_failures = []

    def thread_downloads_dir():
        d = getattr(tls, "dl_dir", None)
        return str(d) if d is not None else orig_get_downloads_dir()

    def coordinated_run_workitem(**wi_kwargs):
        label = getattr(tls, "label", None)
        if not label or not wi_kwargs.get("wait", True):
            return orig_pipeline_run_workitem(**wi_kwargs)

        submit_kwargs = dict(wi_kwargs, wait=False)
        info = orig_pipeline_run_workitem(**submit_kwargs)
        done_evt = threading.Event()
        entry = {
            "label": label,
            "workitemId": info["workitemId"],
            "token": wi_kwargs["token_2legged"],
            "save_report_path": wi_kwargs.get("save_report_path"),
            "status": info.get("status", "pending"),
            "queue_pos": None,
            "done_event": done_evt,
            "wi_result": None,
            "wi_error": None,
        }
        with submitted_lock:
            submitted_entries[label] = entry
            if len(submitted_entries) + len(submission_failures) >= expected_count:
                all_submitted_event.set()

        done_evt.wait()
        if entry["wi_error"] is not None:
            raise entry["wi_error"]
        return entry["wi_result"]

    def worker(spec):
        tls.label = spec["label"]
        tls.dl_dir = spec["dl_dir"]
        out = {"result": None, "error": None, "dl_dir": spec["dl_dir"]}
        try:
            out["result"] = pipeline.main(**spec["kwargs"])
        except BaseException as exc:
            out["error"] = exc
            with submitted_lock:
                if spec["label"] not in submitted_entries:
                    submission_failures.append(spec["label"])
                    if len(submitted_entries) + len(submission_failures) >= expected_count:
                        all_submitted_event.set()
        return spec["label"], out

    pipeline._get_downloads_dir = thread_downloads_dir
    pipeline.run_workitem = coordinated_run_workitem
    outcomes = {}

    try:
        executor = ThreadPoolExecutor(max_workers=len(job_specs))
        futures = [executor.submit(worker, spec) for spec in job_specs]

        # Wait on the main thread for all threads to finish submitting their WorkItems
        while not all_submitted_event.wait(timeout=0.5):
            if all(f.done() for f in futures):
                break

        with submitted_lock:
            ordered_labels = [s["label"] for s in job_specs if s["label"] in submitted_entries]

        if ordered_labels:
            pad = max(len(lbl) for lbl in ordered_labels)
            print(f"\n[DA Batch] Submitted {len(ordered_labels)} concurrent WorkItem(s):", flush=True)
            for lbl in ordered_labels:
                wi_id = submitted_entries[lbl]["workitemId"]
                print(f"  - {lbl:<{pad}} : {wi_id}", flush=True)

            start_ts = time.time()
            try:
                while True:
                    unfinished = [
                        lbl for lbl in ordered_labels if not submitted_entries[lbl]["done_event"].is_set()
                    ]
                    if not unfinished:
                        break

                    time.sleep(5)
                    elapsed = int(time.time() - start_ts)

                    for lbl in unfinished:
                        ent = submitted_entries[lbl]
                        wi_id = ent["workitemId"]
                        tok = ent["token"]
                        poll_status, poll_resp = auth.api_request(
                            "GET",
                            f"{auth.DA_BASE_URL}/workitems/{wi_id}",
                            token=tok,
                        )
                        if poll_status != 200:
                            ent["status"] = f"poll_err({poll_status})"
                            ent["wi_error"] = RuntimeError(
                                f"Failed to poll WorkItem {wi_id} ({poll_status}): {poll_resp}"
                            )
                            ent["done_event"].set()
                            continue

                        wi_status = poll_resp["status"]
                        ent["status"] = wi_status
                        ent["queue_pos"] = poll_resp.get("approximateQueuePosition")

                        if wi_status not in ("pending", "inprogress"):
                            report_url = poll_resp.get("reportUrl")
                            report_text = None
                            report_saved = False
                            save_report_path = ent["save_report_path"]
                            if report_url:
                                _, report_bytes = auth.api_request("GET", report_url)
                                if report_bytes:
                                    report_text = (
                                        report_bytes.decode("utf-8", errors="replace")
                                        if isinstance(report_bytes, bytes)
                                        else json.dumps(report_bytes, indent=2)
                                    )
                                    if save_report_path:
                                        try:
                                            with open(save_report_path, "w", encoding="utf-8") as rf:
                                                rf.write(report_text)
                                            report_saved = True
                                        except OSError:
                                            pass

                            if wi_status != "success":
                                tail = da._extract_report_tail(report_text)
                                if report_saved:
                                    report_ref = f"report={save_report_path}"
                                elif report_url and report_text:
                                    report_ref = f"reportUrl={report_url.split('?', 1)[0]}"
                                else:
                                    report_ref = f"reportUrl={report_url}"
                                ent["wi_error"] = RuntimeError(
                                    f"WorkItem {wi_id} ({lbl}) ended with status '{wi_status}' ({report_ref}).{tail}"
                                )
                            else:
                                ent["wi_result"] = {
                                    "workitemId": wi_id,
                                    "status": wi_status,
                                    "reportUrl": report_url,
                                    "reportText": report_text,
                                }
                            ent["done_event"].set()

                    parts = []
                    for lbl in ordered_labels:
                        ent = submitted_entries[lbl]
                        st = ent["status"]
                        qpos = ent["queue_pos"]
                        if st == "pending" and qpos is not None:
                            parts.append(f"{lbl}: pending(q={qpos})")
                        else:
                            parts.append(f"{lbl}: {st}")
                    print(f"[DA Batch {elapsed:>4}s] " + " | ".join(parts), flush=True)

            except KeyboardInterrupt:
                print("\n[DA Batch] KeyboardInterrupt received — cancelling active WorkItems on APS...", flush=True)
                for lbl in ordered_labels:
                    ent = submitted_entries[lbl]
                    if not ent["done_event"].is_set():
                        try:
                            da.cancel_workitem(ent["token"], ent["workitemId"])
                        except Exception:
                            pass
                        ent["wi_error"] = KeyboardInterrupt("Cancelled by user")
                        ent["done_event"].set()
                executor.shutdown(wait=False, cancel_futures=True)
                raise

        for fut in futures:
            lbl, res_dict = fut.result()
            outcomes[lbl] = res_dict
        executor.shutdown(wait=True)
    finally:
        pipeline._get_downloads_dir = orig_get_downloads_dir
        pipeline.run_workitem = orig_pipeline_run_workitem

    return outcomes


@pytest.fixture(scope="module")
def da_local_batch(request, da_live_config, tmp_path_factory):
    """
    Deploy `OmniScript.bundle.zip` once (`update_bundle=True`), cache the input `.rvt` in OSS once,
    and run all selected local-model WorkItems concurrently in a single parallel wave.
    """
    batch_root = tmp_path_factory.mktemp("da_live_batch")
    local_rvt = da_live_config["local_rvt"]
    cid, csecret = resolve_aps_credentials(interactive=False)

    # Selected pytest item names (respects `-k` filtering so targeted runs only submit needed WorkItems)
    selected_names = [it.name for it in request.session.items]
    need_deploy_inline = any(
        "test_live_da_deploy_bundle_freshness_warning_and_inline_expression" in n for n in selected_names
    )
    need_local_edit = any(
        "test_live_da_local_model_edit_per_run_dirs_files_mapping_and_exit0" in n for n in selected_names
    )
    needed_failures = [
        (case_name, script_body, expected_err_substr)
        for (case_name, script_body, expected_err_substr) in FAILURE_CASES
        if any(f"[{case_name}-" in n or n.endswith(f"[{case_name}]") for n in selected_names)
    ]

    if not (need_deploy_inline or need_local_edit or needed_failures):
        return {}

    # 1. Deploy fresh AppBundle & Activity once + pre-cache the local `.rvt` in OSS once
    print("\n[DA Batch] Deploying latest OmniScript AppBundle & Activity (--update-bundle)...", flush=True)
    token_2lo = get_access_token(cid, csecret)
    _, _, _, bucket_key = da.ensure_da_infrastructure(token_2lo, cid, update_bundle=True)
    oss.ensure_oss_file_cached(token_2lo, bucket_key, local_rvt, prefix="models")

    job_specs = []
    marker_value = f"DA_SAVED_{uuid.uuid4().hex[:8]}"

    if need_deploy_inline:
        dl_inline = batch_root / "Downloads_Deploy"
        dl_inline.mkdir()
        job_specs.append(
            {
                "label": "inline_eval",
                "dl_dir": dl_inline,
                "kwargs": {
                    "script": "21 / 2",
                    "model": local_rvt,
                    "download_result": False,
                    "update_bundle": False,
                },
            }
        )

    if need_local_edit:
        dl_edit = batch_root / "Downloads_Edit"
        dl_edit.mkdir()
        extra_json = batch_root / "input_meta.json"
        extra_json.write_text(json.dumps({"building": marker_value}), encoding="utf-8")

        edit_script = batch_root / "da_edit_exit0.py"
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
        job_specs.append(
            {
                "label": "local_edit",
                "dl_dir": dl_edit,
                "kwargs": {
                    "script": str(edit_script),
                    "model": local_rvt,
                    "extra_files": [str(extra_json)],
                    "dependencies": ["colorama"],
                    "download_result": True,
                    "output_path": None,
                },
            }
        )

    for case_name, script_body, _ in needed_failures:
        dl_fail = batch_root / f"Downloads_{case_name}"
        dl_fail.mkdir()
        script_file = batch_root / f"{case_name}.py"
        script_file.write_text(script_body, encoding="utf-8")
        job_specs.append(
            {
                "label": case_name,
                "dl_dir": dl_fail,
                "kwargs": {
                    "script": str(script_file),
                    "model": local_rvt,
                    "download_result": True,
                    "output_path": None,
                },
            }
        )

    outcomes = _run_concurrent_pipeline_batch(job_specs)
    outcomes["_marker_value"] = marker_value
    return outcomes


def test_live_da_deploy_bundle_freshness_warning_and_inline_expression(da_live_config, da_local_batch, tmp_path):
    """
    1. Explicitly deploy the local `OmniScript.bundle.zip` (`update_bundle=True`) and evaluate `'21 / 2'` (`10.5`).
    2. Verify `ensure_appbundle` with a mismatched local zip prints the `[bundle:<sha12>]` warning on `stderr`
       and leaves the active `prod` alias untouched.
    """
    entry = da_local_batch["inline_eval"]
    if entry["error"] is not None:
        raise entry["error"]
    assert entry["result"] == 10.5

    # Check live AppBundle freshness warning against APS without replacing `prod`
    cid, csecret = resolve_aps_credentials(interactive=False)
    token_2lo = get_access_token(cid, csecret)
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


def test_live_da_local_model_edit_per_run_dirs_files_mapping_and_exit0(da_live_config, da_local_batch, monkeypatch):
    """
    Verify on a disposable local Revit 2026 `.rvt` model:
      - `Transaction.Commit()` persists into the downloaded `output_model.rvt`.
      - `sys.exit(0)` is treated as `status == 'success'`.
      - `files` exposes user `-e` inputs while hiding internal `dependencies.zip`.
      - Each CLI `main()` run creates a unique `<Downloads>/revit-da-<run_id>/` directory.
      - Re-opening the downloaded `output_model.rvt` confirms the saved model edit.
    """
    entry = da_local_batch["local_edit"]
    if entry["error"] is not None:
        raise entry["error"]

    marker_value = da_local_batch["_marker_value"]
    dl_dir = entry["dl_dir"]

    assert entry["result"] == {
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
    monkeypatch.setattr(pipeline, "_get_downloads_dir", lambda: str(dl_dir))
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
    FAILURE_CASES,
)
def test_live_da_failure_cases_skip_model_save_and_report_cleanup(
    da_live_config, da_local_batch, case_name, script_body, expected_err_substr
):
    """Verify failing scripts, invalid results, and open transactions suppress DA model save and report errors."""
    entry = da_local_batch[case_name]
    err = entry["error"]
    if err is None:
        pytest.fail(f"Expected RemoteRevitError for {case_name!r}, but run succeeded with result={entry['result']!r}")
    if not isinstance(err, RemoteRevitError):
        raise err

    msg = str(err)
    assert expected_err_substr in msg
    if case_name == "unclosed_transaction":
        assert "rollback was confirmed" in msg

    dl_dir = entry["dl_dir"]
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

    cid, csecret = resolve_aps_credentials(interactive=False)

    # 1. Obtain/refresh desktop 3LO token locally and verify refresh_token is in keyring, not JSON
    auth.get_3legged_token(cid, csecret, headless=False, sync_to_cloud=False)
    local_cache_file = auth._get_local_token_cache_path(cid)
    if os.path.isfile(local_cache_file) and auth._keyring_get(auth._get_3lo_keyring_username(cid)):
        with open(local_cache_file, "r", encoding="utf-8") as cf:
            cache_json = json.load(cf)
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

    # 4. Failing `--sync` and open-transaction `--sync` runs must NOT sync partial edits to ACC (`concurrent`!)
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
    open_tx_sync_script = tmp_path / "acc_open_tx_sync.py"
    open_tx_sync_script.write_text(
        "from Autodesk.Revit.DB import Transaction\n"
        "LEAKED = Transaction(doc, 'ACC Unclosed Edit')\n"
        "LEAKED.Start()\n"
        "doc.ProjectInformation.BuildingName = 'ACC_UNCLOSED_MUST_NOT_SYNC'\n",
        encoding="utf-8",
    )

    dl_acc_fail = tmp_path / "Downloads_ACC_Fail"
    dl_acc_fail.mkdir()
    dl_acc_open = tmp_path / "Downloads_ACC_OpenTx"
    dl_acc_open.mkdir()
    acc_batch = _run_concurrent_pipeline_batch(
        [
            {
                "label": "acc_fail_sync",
                "dl_dir": dl_acc_fail,
                "kwargs": {
                    "script": str(fail_sync_script),
                    "model": acc_url,
                    "sync_with_central": True,
                    "download_result": False,
                },
            },
            {
                "label": "acc_open_tx_sync",
                "dl_dir": dl_acc_open,
                "kwargs": {
                    "script": str(open_tx_sync_script),
                    "model": acc_url,
                    "sync_with_central": True,
                    "download_result": False,
                },
            },
        ]
    )

    assert isinstance(acc_batch["acc_fail_sync"]["error"], RemoteRevitError)
    assert "abort ACC sync" in str(acc_batch["acc_fail_sync"]["error"])
    assert isinstance(acc_batch["acc_open_tx_sync"]["error"], RemoteRevitError)
    assert "left a Revit Transaction open" in str(acc_batch["acc_open_tx_sync"]["error"])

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
