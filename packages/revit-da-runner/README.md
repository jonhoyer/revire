# `revit-da-runner`

Stateless Autodesk Platform Services (APS) Design Automation for Revit runner + bundled `OmniScript` C# AppBundle (`Autodesk.Revit+2026` + embedded CPython `3.12.9`, requires `Python >= 3.10` on the client).

Part of the **[`revire`](https://github.com/jonhoyer/revire)** monorepo and compliant with the shared **[`SPEC.md`](https://github.com/jonhoyer/revire/blob/HEAD/SPEC.md)** runtime contract — scripts and packages written for [`revit-rpc`](https://pypi.org/project/revit-rpc/) run unchanged in the cloud on APS Design Automation.

## Features
* **Zero-import plain Python scripts & packages:** Run single `.py` scripts, multi-file packages (`__main__.py`), inline expressions/statements, or GitHub repository URLs against ACC / BIM 360 Cloud Models or local `.rvt` files.
* **Pre-bundled `OmniScript` AppBundle (Revit 2026):** Automatically provisions the `OmniScript` AppBundle and Activity on first run, stamps `[bundle:<sha12>]` metadata on deployment, and warns on `stderr` when your local wheel ships a newer AppBundle than the active `prod` alias (`--update-bundle` to upgrade explicitly).
  > **Revit 2026 Engine Note:** WorkItems execute on `Autodesk.Revit+2026`. Older `.rvt` inputs (such as Revit 2024/2025 models) are upgraded in memory by Revit 2026 and saved as Revit 2026 files when downloaded.
* **Content-addressed OSS & local caching:** Scripts (`scripts/script-<sha256>.py`), local `.rvt` models (`models/<sha256>/<filename>`), extra input files, and `win_amd64` CPython 3.12 wheelhouse layers (`deps/dependencies-<hash>.zip`) are cached by SHA-256 in APS OSS (`omniscript-test-<app_hash>`, 24h transient retention) and locally on disk.
* **App-Scoped OS Keychain Credentials & Explicit Cloud Sync:**
  * `APS_CLIENT_ID` and `APS_CLIENT_SECRET` resolve from `os.environ` or the OS native credential store via [`aps-wire`](https://pypi.org/project/aps-wire/) (`keyring` service `"aps-wire"`, with transparent fallback read from `"revit-da-runner"`).
  * 3-legged OAuth credentials (used for `--sync` on Revit Cloud Workshared models) are isolated per `APS_CLIENT_ID` (`<app_hash>`): the long-lived `refresh_token` is stored in OS `keyring` (`APS_3LO_REFRESH_<app_hash>`), while only the short-lived `access_token` + expiry is cached in `<cache_root>/token_cache_<app_hash>.json` (falling back to owner-only file permissions with a `stderr` notice if no OS keychain backend is available).
  * Ordinary desktop runs never upload 3-legged tokens to cloud storage. Running `revit-da-runner --sync-token` explicitly persists a refresh-capable token to `omniscript-state-<app_hash>/token_cache.json` so serverless hosts (`OMNI_HEADLESS=1`) can rotate tokens unattended.
* **Hosting Region vs Processing Endpoint:** ACC / BIM 360 Cloud Models hosted in either `US` or `EMEA` hubs are resolved automatically; Design Automation WorkItems execute via Autodesk's global `da/us-east/v3` service endpoint (consuming APS cloud credits / flex tokens on your Autodesk account).

## Installation & One-Time APS Setup

```bash
pip install revit-da-runner
```

1. **Create an APS Application** at <https://aps.autodesk.com/myapps>:
   * Enable the **Design Automation API** and **Data Management API**.
   * If you plan to synchronize changes back to Revit Cloud Workshared models (`--sync`), choose **Traditional Web App** and set the Callback URL to `http://localhost:8080/`.
   * To access ACC / BIM 360 projects, register your APS Client ID under **ACC Account Admin -> Custom Integrations**.
2. **Save your credentials once** to your OS keychain (or export `APS_CLIENT_ID` and `APS_CLIENT_SECRET`):
   ```bash
   python -m revit_da_runner --configure
   ```
3. *(Optional, for serverless/headless `--sync` deployments)* Explicitly authenticate and push a 3-legged refresh token to your app's OSS state bucket:
   ```bash
   python -m revit_da_runner --sync-token
   ```

## CLI Usage

By default on non-sync runs, downloaded `.rvt` outputs, `results.json`, and `workitem_report.txt` are written into a unique per-run folder `<Downloads>/revit-da-<run_id>/` (printed to stdout) so consecutive runs never overwrite earlier outputs. Pass `-o <path>` for a specific output `.rvt` location, or `--no-download` for read-only queries.

```bash
# Modify a local .rvt model (downloads output to <Downloads>/revit-da-<run_id>/output_model.rvt, or -o result.rvt)
python -m revit_da_runner -s edit_model.py -m sample.rvt -o result.rvt -- --level "Level 1"

# Read-only query or inline expression without saving/downloading result.rvt
python -m revit_da_runner -s "doc.Title" -m sample.rvt --no-download

# Run a GitHub repo against an ACC Cloud Model (read-only / download copy without syncing to central)
python -m revit_da_runner -s "https://github.com/owner/repo" -m "https://acc.autodesk.eu/docs/files/projects/..." --no-sync --download -o inspected.rvt

# Run against an ACC Cloud Workshared Model and synchronize changes directly back to Central
python -m revit_da_runner -s "https://github.com/owner/repo" -m "https://acc.autodesk.eu/docs/files/projects/..." --sync

# Explicitly publish an updated OmniScript AppBundle version to the shared `prod` alias
python -m revit_da_runner -s "doc.Title" -m sample.rvt --no-download --update-bundle

# Stage extra input files (`files["mapping.json"]`) and pip packages
python -m revit_da_runner -s ./my_pkg -m sample.rvt -e mapping.json=./data/mapping.json -d openpyxl,pillow

# Cancel a running WorkItem
python -m revit_da_runner --cancel <workitem_id>
```

## Python API

```python
from revit_da_runner import execute_pipeline, main

# High-level CLI-equivalent runner (writes per-run artifacts, raises RemoteRevitError on script error, returns `result`)
data = main(
    script="count_walls.py",
    model="sample.rvt",
    cli_args=["--category", "OST_Walls"],
    download_result=False,
)

# Serverless-safe structured pipeline (returns full envelope + run/workitem metadata)
summary = execute_pipeline(
    script="https://github.com/owner/repo",
    model="https://acc.autodesk.eu/docs/files/projects/...",
    sync_with_central=False,
    download_result=False,
)
```
