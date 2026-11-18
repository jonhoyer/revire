---
name: revit-rpc
description: Execute plain Python scripts, multi-file packages (__main__.py), GitHub repositories, inline snippets, and pytest suites directly inside a live running Autodesk Revit session via revit-rpc.
---

# `revit-rpc` — Live Autodesk Revit Python Runner

Use `revit-rpc` whenever you need to inspect or modify an open Autodesk Revit model, run a Python script/package/GitHub repo inside live Revit, or execute `pytest` tests against Revit.

---

## 1. Runtime Contract (`SPEC.md`)

Scripts and packages executed by `revit-rpc` require **zero special imports or decorators** — write standard Python and use the pre-injected builtins:

* **Portable Builtin Globals (also available in `revit-da-runner`):**
  * `doc`: Active `Autodesk.Revit.DB.Document`
  * `app`: `Autodesk.Revit.ApplicationServices.Application`
  * `files`: `dict[str, str]` mapping staged `--file` input names to their local paths on the Revit host
* **Desktop-Only Globals:**
  * `uidoc`: `Autodesk.Revit.UI.UIDocument`
  * `view`: `doc.ActiveView`
  * `selection`: `list[Autodesk.Revit.DB.Element]` currently selected in the UI
* **Returning Data (`result`):**
  * Assign any JSON-serialisable value (`dict`, `list`, `str`, `int`, `float`, `bool`, `None`) to the module-level variable `result = ...`.
  * Never assign raw Revit API objects (`Element`, `ElementId`, `XYZ`) to `result`; extract plain values (e.g., `element.Id.Value`).
* **Transactions:**
  * Always wrap model modifications in an explicit `Autodesk.Revit.DB.Transaction(doc, "...")` (`t.Start()` / `t.Commit()`).
* **Command-Line Arguments (`sys.argv`):**
  * Any arguments passed after the target on the CLI are forwarded into `sys.argv` (`argparse.ArgumentParser()` works out of the box).

---

## 2. CLI Commands

```bash
# Run a local .py script or package directory (__main__.py) with CLI arguments
python -m revit_rpc path/to/script.py --level "Level 1"
python -m revit_rpc path/to/package_dir --count 10

# Run a GitHub repository directly in live Revit (cached by commit SHA)
python -m revit_rpc "https://github.com/owner/repo" --count 10

# Run inline Python code
python -m revit_rpc -c "import Autodesk.Revit.DB as DB; result = doc.Title"

# Run pytest inside Revit
python -m revit_rpc -m pytest tests/

# Discover active Revit instances on the configured host (port, Revit version, open document)
python -m revit_rpc status

# Target a specific Revit instance when multiple Revit sessions are open
python -m revit_rpc --target 9002 path/to/script.py
python -m revit_rpc --target 2025 path/to/script.py
python -m revit_rpc --target Hospital path/to/script.py

# Persist host/port/token across terminal sessions (running local Revit sessions hot-rebind within ~1s)
python -m revit_rpc --configure
python -m revit_rpc config set host 100.64.1.25
python -m revit_rpc config set port 9001
python -m revit_rpc config show
python -m revit_rpc config reset

# Stage extra files into `files["config.json"]`
python -m revit_rpc --file config.json path/to/package_dir

# Stage explicit third-party packages for Revit's Python runtime
python -m revit_rpc --deps openpyxl,pillow path/to/script.py
```

---

## 3. Python Environments & Third-Party Packages

* **Never manipulate `sys.path` to point at `.venv/Lib/site-packages` inside scripts** — `revit-rpc` manages `site-packages` automatically:
  * **Recommended best practice:** Match your `.venv`'s `major.minor` Python version to Revit's embedded Python (`python -m revit_rpc status` prints `python: X.Y`). When versions match locally, `revit-rpc` shares `.venv/Lib/site-packages` directly with zero staging overhead and full syntax/ABI parity.
  * **Automatic cross-version & `--remote` safety net:** When your client `.venv` uses a different Python version than Revit (or when using `--remote`), `revit-rpc` stages ABI-matched wheels for Revit's Python runtime from `pyproject.toml`, `requirements.txt`, or `--deps`—and if none are declared, automatically scans the PyPI packages in your active `.venv` and caches Revit-compatible wheels once in `<venv>/.revit-rpc/<py_ver>-<platform>/site-packages`.
