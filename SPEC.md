# Revit Script Runtime Contract (`SPEC.md` v1)

This document defines the canonical runtime contract shared by **`revit-rpc`** (live Autodesk Revit desktop execution) and **`revit-da-runner`** (headless cloud execution on Autodesk Platform Services Design Automation for Revit), mediated by **`revit-wire`**.

Any Python script or package that adheres to the **Portable Contract** below runs identically on both live Revit and cloud Design Automation without code changes or runner-specific imports.

---

## 1. Zero-Import Plain Python Philosophy

User scripts and packages do **not** import `revit_rpc`, `revit_da_runner`, or `revit_wire`.
Scripts are authored as standard Python `.py` files or multi-file Python packages (`__main__.py`) that execute inside Revit's embedded CPython (`pythonnet`) runtime with pre-injected Revit builtins.

---

## 2. Built-in Globals (`builtins`)

Before executing user code, the runner populates Python's `builtins` module with the following globals:

### 2.1 Portable Builtins (Guaranteed in BOTH `revit-rpc` and `revit-da-runner`)

| Name | Type | Description |
| :--- | :--- | :--- |
| `doc` | `Autodesk.Revit.DB.Document` (or `None`) | The active or opened Revit `Document`. |
| `app` | `Autodesk.Revit.ApplicationServices.Application` | The underlying Revit `Application` service (`uiapp.Application` on desktop, `data.RevitApp` on Design Automation). |
| `files` | `dict[str, str]` | Mapping of user-staged auxiliary input filenames (e.g. `"mapping.json"`) to their absolute local file paths on the Revit host. Empty `{}` when no extra files were staged (internal runner artifacts such as `dependencies.zip` are never exposed in `files`). |

### 2.2 Desktop-Only Builtins (`revit-rpc` Live UI Extensions)

The following globals require an interactive Revit UI session and are **only** populated by `revit-rpc` (`None` or absent in headless Design Automation):

| Name | Type | Description |
| :--- | :--- | :--- |
| `uidoc` | `Autodesk.Revit.UI.UIDocument` (or `None`) | Active UI document in desktop Revit. |
| `view` | `Autodesk.Revit.DB.View` (or `None`) | `doc.ActiveView` in desktop Revit. |
| `selection` | `list[Autodesk.Revit.DB.Element]` | Currently selected elements in the desktop Revit UI. |
| `__revit__` | Host application handle | Legacy compatibility alias (`UIApplication` on desktop, `Application` in DA). Portable scripts should always prefer `doc` and `app`. |

---

## 3. Target Layout, Imports & `sys.argv`

### 3.1 Runnable Targets
Both runners accept portable execution targets (1–4), while desktop `revit-rpc` additionally provides `-m <module_name>` (5):
1. **Single `.py` script:** `path/to/script.py`
2. **Python package / project directory:** `path/to/project` containing either:
   * `__main__.py` at the target directory root
   * `<pkg>/__main__.py` or `src/<pkg>/__main__.py` (matching `[project].name` in `pyproject.toml` when multiple packages exist)
   * `main.py` fallback at the target directory root
3. **GitHub or Forgejo/Gitea repository URL:**
   * `https://github.com/<owner>/<repo>` (plus `/tree/<ref>[/<subpath>]` and `/blob/<ref>/<script.py>`)
   * `https://<forgejo-host>/<owner>/<repo>` (plus `/src/branch/<ref>[/<subpath>]`, `/src/tag/<ref>[/<subpath>]`, `/src/commit/<sha>[/<subpath>]`, and `/raw/...`, resolved via Forgejo/Gitea API v1 and cached by commit SHA)
4. **Inline code (`revit-rpc -c "<code>"` or `revit-da-runner -s "<code>"`):** Evaluated as a Python expression when possible (returning the expression value in `result`); otherwise executed as statements (returning the `result` variable if assigned).
5. **Desktop CLI module (`revit-rpc -m <module_name>`):** On the desktop CLI, `-m` selects an importable Python module executed via `runpy.run_module(..., run_name="__main__")` (e.g., `revit-rpc -m pytest tests/`). *(Note: on the `revit-da-runner` CLI, `-m` / `--model` selects the target Revit `.rvt` or ACC Cloud Model.)*

### 3.2 `sys.path` & Package Context
When running a package or project directory:
* Both the project root and `src/` (if present) are prepended to `sys.path`.
* Relative imports (`from . import helpers`) and top-level package imports (`from my_pkg import helpers`) work identically on both `revit-rpc` and `revit-da-runner`.

### 3.3 Command-Line Arguments (`sys.argv`) & Exit Handling
* All trailing CLI arguments passed after the target are forwarded verbatim into `sys.argv`:
  ```python
  sys.argv == [entry_file_path, *cli_args]
  ```
* Standard library `argparse.ArgumentParser()` works out of the box in `__main__.py` or any `.py` script on both runners.
* Calling `sys.exit(0)` or `sys.exit(None)` (including `argparse` `--help`) completes cleanly with `status == "success"`. Calling `sys.exit(code)` with a non-zero integer or message produces `status == "error"` with `error_type == "SystemExit"`.

---

## 4. Third-Party Dependencies & Hash-Locked Wheelhouses

Projects may declare third-party Python dependencies in:
* `pyproject.toml` (`[project].dependencies`)
* `requirements.txt`
* `requirements.lock` (optional hash-pinned lockfile installed strictly with `--require-hashes` and included in `dep_hash`)

`revit-wire` resolves the target Revit runtime's Python minor version and platform ABI—dynamically discovered via `GET /info` or `session_state` on desktop `revit-rpc` (e.g., `3.10`–`3.13` / `win_amd64`), and CPython `3.12` / `win_amd64` in `revit-da-runner`'s bundled `OmniScript` engine—and stages binary wheels (`--only-binary=:all:`) into an isolated wheelhouse cached by a deterministic SHA-256 `dep_hash` (with archive-level `deps_zip_sha256` integrity verification and optional `ES256` cryptographic bundle signing via `.revit-rpc.sig`).

---

## 5. Transactions, Per-Call Modes & Atomicity

* **Portable Transaction Rule:** Scripts that modify `doc` must explicitly open and finish (`Commit()` or `RollBack()`) every `Autodesk.Revit.DB.Transaction(doc, "...")`.
* **Outer `TransactionGroup` & Per-Call `mode` (`"read"` | `"write"` | `"dry_run"`):** Both runners wrap execution in an outer `TransactionGroup` and verify every Revit `TransactionStatus`:
  * **Stateless `read` / `dry_run` modes (`revit-rpc`):** When `mode` is `"read"` or `"dry_run"`, the outer `TransactionGroup` is **always** rolled back (`committed: false`), guaranteeing zero model mutations and zero worksharing element borrowing even if a script opened a temporary transaction to regenerate geometry.
  * **Clean `write` / default commit:** The outer `TransactionGroup` is assimilated (`TransactionStatus.Committed`, single Revit Undo entry `"revit-rpc: <label>"`) only when user code completes without raising an unhandled exception, `result` passes JSON-serialisability validation, no inner `Transaction` was left open (`doc.IsModifiable == False`), `mode` is not `"read"` / `"dry_run"`, and—on desktop `revit-rpc`—the Transaction Safeguard is disarmed and workstation `write_policy` permits writes. In `revit-da-runner`, assimilated changes are saved to `result.rvt` and/or synced to ACC Central (`--sync`).
  * **Desktop Safeguard armed (`revit-rpc`):** When the desktop Transaction Safeguard is enabled, `revit-rpc` rolls back the outer `TransactionGroup` (`TransactionStatus.RolledBack`, `rolled_back_by_safeguard: true` on `"write"` calls) before returning `result`.
  * **Script or validation failure:** If user code raises an unhandled exception or assigns a non-JSON-serialisable `result`, both runners roll back the outer `TransactionGroup` so partial edits never persist, and `revit-da-runner` skips saving/syncing the model.
  * **Unclosed inner `Transaction` (`doc.IsModifiable == True`):** Leaving a script-owned `Transaction` open is treated as a script error (`status == "error"`). Because Revit requires inner transactions to finish before an outer `TransactionGroup` can roll back, both runners attempt `RollBack()`, explicitly report whether rollback was confirmed, and suppress any Design Automation model save or sync.

---

## 6. Returning Data & Result Envelope

### 6.1 Returning a Value (`result`)
To return structured data to the caller, assign a **JSON-serialisable** value (`dict`, `list`, `str`, `int`, `float`, `bool`, or `None`) to the module-level variable `result`:

```python
import Autodesk.Revit.DB as DB

walls = list(DB.FilteredElementCollector(doc).OfClass(DB.Wall).WhereElementIsNotElementType())
result = {"wall_count": len(walls), "title": doc.Title}
```

If `result` is assigned a non-JSON-serialisable object (such as a raw `Autodesk.Revit.DB.Element` or `ElementId`), both runners roll back the outer `TransactionGroup` and fail the execution with a `TypeError` instructing the author to return plain data instead.

### 6.2 Canonical Response Envelope
Both runners normalize execution outcomes into the canonical `revit-wire` dictionary envelope (with optional transaction metadata fields populated on mode-aware / `RevitPythonServer` calls):

```json
{
  "status": "success | error",
  "result": null,
  "stdout": "...",
  "stderr": "...",
  "warning": "...",
  "committed": true,
  "rolled_back_by_safeguard": false,
  "changes": { "added": 0, "modified": 0, "deleted": 0 },
  "warnings": [{ "description": "...", "element_ids": [123456] }],
  "error": "...",
  "error_type": "...",
  "traceback": "..."
}
```

When `status == "error"`, clients raise `revit_wire.RemoteRevitError`—or a typed subclass (`RevitUIBusyError`, `PolicyViolationError`, `SignatureVerificationError`, `SessionNotFoundError`, `AmbiguousSessionError`)—re-exported by both `revit_rpc` and `revit_da_runner`.
