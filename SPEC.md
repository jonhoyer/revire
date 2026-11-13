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
| `files` | `dict[str, str]` | Mapping of staged auxiliary input filenames (e.g. `"mapping.json"`) to their absolute local file paths on the Revit host. Empty `{}` when no extra files were staged. |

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
Both runners accept any of the following execution targets:
1. **Single `.py` script:** `path/to/script.py`
2. **Python package / project directory:** `path/to/project` containing either:
   * `__main__.py` at the target directory root
   * `<pkg>/__main__.py` or `src/<pkg>/__main__.py` (matching `[project].name` in `pyproject.toml` when multiple packages exist)
   * `main.py` fallback at the target directory root
3. **GitHub repository URL:**
   * `https://github.com/<owner>/<repo>`
   * `https://github.com/<owner>/<repo>/tree/<ref>[/<subpath>]`
   * `https://github.com/<owner>/<repo>/blob/<ref>/<path/to/script.py>`
4. **Inline code (`-c "<python_code>"`):** Evaluated as an expression when possible; otherwise executed as statements.
5. **Installed CLI module (`revit-rpc -m <module_name>`):** Executed via `runpy.run_module(..., run_name="__main__")` (e.g., `revit-rpc -m pytest tests/`).

### 3.2 `sys.path` & Package Context
When running a package or project directory:
* Both the project root and `src/` (if present) are prepended to `sys.path`.
* Relative imports (`from . import helpers`) and top-level package imports (`from my_pkg import helpers`) work identically on both `revit-rpc` and `revit-da-runner`.

### 3.3 Command-Line Arguments (`sys.argv`)
All trailing CLI arguments passed after the target are forwarded verbatim into `sys.argv`:
```python
sys.argv == [entry_file_path, *cli_args]
```
Standard library `argparse.ArgumentParser()` works out of the box in `__main__.py` or any `.py` script on both runners.

---

## 4. Third-Party Dependencies

Projects may declare third-party Python dependencies in either:
* `pyproject.toml` (`[project].dependencies`)
* `requirements.txt`

`revit-wire` resolves the target Revit runtime's Python minor version and platform ABI (e.g., `3.11` / `win_amd64` for Revit 2026) and stages binary wheels (`--only-binary=:all:`) into an isolated wheelhouse, cached by a deterministic SHA-256 `dep_hash`.

---

## 5. Transactions

* **Portable Transaction Rule:** Scripts that modify `doc` must explicitly open and commit (or roll back) their own `Autodesk.Revit.DB.Transaction(doc, "...")`.
* **Outer `TransactionGroup`:** Both runners wrap execution in a `TransactionGroup`:
  * In `revit-da-runner`, committed transactions are assimilated into the output `.rvt` or synced to ACC Central (`--sync`).
  * In `revit-rpc`, the desktop Transaction Safeguard either rolls back (`Assimilate` vs `RollBack`) or commits the outer `TransactionGroup` depending on the active safeguard toggle in Revit.

---

## 6. Returning Data & Result Envelope

### 6.1 Returning a Value (`result`)
To return structured data to the caller, assign a **JSON-serialisable** value (`dict`, `list`, `str`, `int`, `float`, `bool`, or `None`) to the module-level variable `result`:

```python
import Autodesk.Revit.DB as DB

walls = list(DB.FilteredElementCollector(doc).OfClass(DB.Wall).WhereElementIsNotElementType())
result = {"wall_count": len(walls), "title": doc.Title}
```

If `result` is assigned a non-JSON-serialisable object (such as a raw `Autodesk.Revit.DB.Element` or `ElementId`), both runners fail the execution with a `TypeError` instructing the author to return plain data instead.

### 6.2 Canonical Response Envelope
Both runners normalize execution outcomes into the canonical `revit-wire` dictionary envelope:

```json
{
  "status": "success | error",
  "result": null,
  "stdout": "...",
  "stderr": "...",
  "warning": "...",
  "error": "...",
  "error_type": "...",
  "traceback": "..."
}
```

When `status == "error"`, both clients raise `revit_wire.RemoteRevitError(error, error_type, traceback)` (re-exported by both `revit_rpc` and `revit_da_runner`).

