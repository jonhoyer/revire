---
name: revit-rpc
description: Execute plain Python scripts, multi-file packages (__main__.py), GitHub repositories, inline snippets, and pytest suites directly inside a live running Autodesk Revit session via revit-rpc.
---

# `revit-rpc` — Live Autodesk Revit Python Runner

Use `revit-rpc` whenever you need to inspect or modify an open Autodesk Revit model, run a Python script/package/GitHub repo inside live Revit, or execute `pytest` tests against Revit.

> **Prerequisite:** Autodesk Revit must be running with the `revit-rpc` listener active—installed either via the native **[RevitPythonServer](https://github.com/fireschnupfen/RevitPythonServer)** MSI (which bundles an embedded CPython 3.13 runtime + `revit-rpc` inside Revit) or via a pyRevit CPython >= 3.10 `startup.py` calling `start_background_server(__revit__)`.

---

## 1. Runtime Contract (`SPEC.md`) & Transaction Safeguard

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
  * Assign any JSON-serialisable value (`dict`, `list`, `str`, `int`, `float`, `bool`, `None`) to `result = ...` (or pass a single expression via `-c "doc.Title"`).
  * Never assign raw Revit API objects (`Element`, `ElementId`, `XYZ`) to `result`; extract plain values (e.g., `element.Id.Value`).
* **Transactions & Safeguard:**
  * Always wrap model modifications in a finished `Autodesk.Revit.DB.Transaction(doc, "...")` (`t.Start()` / `t.Commit()`). Leaving a transaction open fails the call (`status: "error"`).
  * **Important:** By default, the desktop **Transaction Safeguard** is **ON** (rolling back the outer `TransactionGroup` after each call). If a modifying script succeeds (`status: "success"`) without persisting changes in the model, ask the user to toggle the Safeguard **OFF** in the Revit ribbon (or pass `safeguard_checker=False` in `start_background_server`).
  * Unhandled exceptions or invalid non-JSON `result` values always roll back the `TransactionGroup`, even when the Safeguard is off.
* **Command-Line Arguments (`sys.argv`) & Exit Codes:**
  * Trailing CLI arguments are forwarded into `sys.argv`; `sys.exit(0)` / `argparse --help` completes cleanly with `status: "success"`.

---

## 2. CLI Commands & Python API

```bash
# Discover active Revit instances across ports 9001..9010 (port, Revit version, open document)
python -m revit_rpc status

# Run inline Python expression or statements
python -m revit_rpc -c "doc.Title"

# Run a local .py script, package directory (__main__.py), or GitHub repo with CLI arguments
python -m revit_rpc path/to/script.py --level "Level 1"
python -m revit_rpc path/to/package_dir --count 10
python -m revit_rpc "https://github.com/owner/repo" --count 10

# Run pytest inside Revit
python -m revit_rpc -m pytest tests/

# Target a specific Revit instance when multiple Revit sessions are open
python -m revit_rpc --target 9002 path/to/script.py
python -m revit_rpc --target 2026 path/to/script.py
python -m revit_rpc --target Hospital path/to/script.py

# Client target host (`host`) vs local server bind interface (`bind_host`, requires `token` if non-loopback)
python -m revit_rpc --configure
python -m revit_rpc config set host 100.64.1.25
python -m revit_rpc config set port 9001
python -m revit_rpc config show
python -m revit_rpc config reset

# Stage extra files into `files["config.json"]` and third-party pip packages
python -m revit_rpc --file config.json path/to/package_dir
python -m revit_rpc --deps openpyxl,pillow path/to/script.py
python -m revit_rpc -d "numpy>=1.24,<2.0" -d "pydantic[email]>=2.0" path/to/script.py
```

Programmatic API (`from revit_rpc import run, exec_code, run_module, discover_instances, configure`): prefer `run(path, cli_args=[...])` for scripts/packages/GitHub URLs, `exec_code("...")` for inline snippets, and `run_module("pytest", cli_args=[...])` for installed modules.

---

## 3. Python Environments & Third-Party Packages

* **Never manipulate `sys.path` to point at `.venv/Lib/site-packages` inside scripts** — `revit-rpc` manages `site-packages` automatically:
  * **Matching local Python (`major.minor`):** Shares `.venv/Lib/site-packages` directly with zero staging overhead.
  * **Cross-version & `--remote` (`REVIT_RPC_REMOTE=1`):** Stages ABI-matched wheels for Revit's Python runtime from `pyproject.toml`, `requirements.txt`, `--deps`, or active `.venv` PyPI distributions.
