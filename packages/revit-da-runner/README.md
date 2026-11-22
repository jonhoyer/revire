# `revit-da-runner`

Stateless Autodesk Platform Services (APS) Design Automation for Revit runner + bundled `OmniScript` C# AppBundle (Revit 2026 + embedded CPython 3.12).

Part of the **[`revire`](https://github.com/fireschnupfen/revire)** monorepo and compliant with the shared **[`SPEC.md`](https://github.com/fireschnupfen/revire/blob/HEAD/SPEC.md)** runtime contract — scripts and packages written for [`revit-rpc`](https://pypi.org/project/revit-rpc/) run unchanged in the cloud on APS Design Automation.

## Features
* **Zero-import plain Python scripts & packages:** Run single `.py` scripts, multi-file packages (`__main__.py`), or GitHub repository URLs against ACC / BIM 360 Cloud Models or local `.rvt` files.
* **Pre-bundled `OmniScript` AppBundle:** Automatically deploys and versions the `OmniScript` Revit Design Automation AppBundle and Activity on first run.
* **Content-addressed OSS & local caching:** Scripts (`scripts/script-<sha256>.py`), local `.rvt` input models (`models/<sha256>/<filename>`), extra input files, and Python wheelhouse layers (`deps/dependencies-<hash>.zip`) are content-addressed by SHA-256 in APS OSS and cached locally on disk so unchanged payloads are never re-packaged or re-uploaded.
* **Secure OS Keychain + Environment Credentials:** Reads `APS_CLIENT_ID` and `APS_CLIENT_SECRET` from environment variables (`os.environ`) or the OS native credential manager (`keyring`), auto-prompting inline on first interactive CLI run (`revit-da-runner --configure` to update).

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
3. *(Optional, for `--sync` on Cloud Workshared models)* Authenticate 3-legged OAuth once in your browser:
   ```bash
   python -m revit_da_runner --sync-token
   ```

## CLI Usage

```bash
# Run a local script, package directory, or GitHub repo against a local .rvt file
python -m revit_da_runner -s count_walls.py -m sample.rvt --download -o result.rvt -- --category OST_Doors

# Run a GitHub repo against an ACC Cloud Model (read-only / download result without syncing to central)
python -m revit_da_runner -s "https://github.com/owner/repo" -m "https://acc.autodesk.eu/docs/files/projects/..." --no-sync --download -o inspected.rvt

# Run against an ACC Cloud Workshared Model and synchronize changes directly back to Central
python -m revit_da_runner -s "https://github.com/owner/repo" -m "https://acc.autodesk.eu/docs/files/projects/..." --sync

# Stage extra input files (accessible via `files["mapping.json"]` inside your script) and pip packages
python -m revit_da_runner -s ./my_pkg -m sample.rvt -e mapping.json=./data/mapping.json -d openpyxl pillow

# Cancel a running WorkItem
python -m revit_da_runner --cancel <workitem_id>
```

## Python API

```python
from revit_da_runner import execute_pipeline, main

# High-level runner (streams summary to stdout/stderr, raises RemoteRevitError on script failure, returns `result`)
data = main(
    script="count_walls.py",
    model="sample.rvt",
    cli_args=["--category", "OST_Walls"],
    download_result=False,
)

# Cloud-safe structured pipeline (returns full envelope + run/workitem metadata)
summary = execute_pipeline(
    script="https://github.com/owner/repo",
    model="https://acc.autodesk.eu/docs/files/projects/...",
    sync_with_central=False,
    download_result=False,
)
```
