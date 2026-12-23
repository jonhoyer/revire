---
name: revit-da-runner
description: Run plain Python scripts, multi-file packages (__main__.py), and GitHub repositories headlessly in the cloud on Autodesk Platform Services (APS) Design Automation for Revit against ACC Cloud Models or local .rvt files.
---

# `revit-da-runner` — APS Design Automation for Revit Runner

Use `revit-da-runner` to execute Python scripts, packages (`__main__.py`), or GitHub repositories headlessly in the cloud on APS Design Automation for Revit (Revit 2026) against Autodesk Construction Cloud (ACC) / BIM 360 models or local `.rvt` files.

---

## 1. Runtime Contract (`SPEC.md`)

`revit-da-runner` shares the exact same portable runtime contract as `revit-rpc`:

* **Built-in Globals:**
  * `doc`: Opened `Autodesk.Revit.DB.Document`
  * `app`: `Autodesk.Revit.ApplicationServices.Application`
  * `files`: `dict[str, str]` mapping any `-e` / `--extra-files` filenames to their local paths in the DA working directory
* **No UI Globals:** `uidoc`, `view`, and `selection` are desktop-only and are not available in headless Design Automation.
* **Returning Data (`result`):** Assign JSON-serialisable data to `result = ...` (written to `results.json` and returned by the runner).
* **Transactions:** Wrap all model modifications in `Autodesk.Revit.DB.Transaction(doc, "...")`.
* **Dependencies:** Automatically discovered from `pyproject.toml` or `requirements.txt` (or passed via `-d`), built as `win_amd64` wheels, and cached by SHA-256 in APS OSS and locally on disk.

---

## 2. Authentication & Credentials

* Reads `APS_CLIENT_ID` and `APS_CLIENT_SECRET` from `os.environ` or the OS native credential store (`keyring` under service `"aps-wire"`, with transparent fallback read from `"revit-da-runner"`).
* On an interactive terminal, if credentials are not yet configured, `revit-da-runner` automatically prompts once and saves them to the OS keychain.
* To update stored credentials explicitly:
  ```bash
  python -m revit_da_runner --configure
  ```
* To authenticate 3-legged OAuth (required only when `--sync` is used on RCW Cloud Models):
  ```bash
  python -m revit_da_runner --sync-token
  ```

---

## 3. CLI Commands

```bash
# Run a local script, package directory, or GitHub repo against a local .rvt file
python -m revit_da_runner -s path/to/package_dir -m sample.rvt --download -o result.rvt -- --level "Level 1"

# Run a GitHub repo against an ACC Cloud Model (read-only / download result without syncing to central)
python -m revit_da_runner -s "https://github.com/owner/repo" -m "https://acc.autodesk.eu/docs/files/projects/..." --no-sync --download -o inspected.rvt

# Run against an ACC Cloud Workshared Model and synchronize changes back to Central
python -m revit_da_runner -s "https://github.com/owner/repo" -m "https://acc.autodesk.eu/docs/files/projects/..." --sync

# Cancel a running WorkItem
python -m revit_da_runner --cancel <workitem_id>
```

