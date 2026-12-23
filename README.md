# `revire` — Python Runtime & Runners for Autodesk Revit & APS (`revit-rpc`, `revit-da-runner`, `revit-wire`, `aps-wire`)

> **Write Python once. Run it live in desktop Autodesk Revit (`revit-rpc`) or headless in the cloud on APS Design Automation (`revit-da-runner`).**

---

## Why `revire`?

Just as **Revit** is a portmanteau of *Revise-Instantly* (*Revise* + *Edit*), **`revire`** combines **Revit** (*Revise*) + **Wire** — wiring plain Python scripts, multi-file packages, GitHub repositories, and AI coding agents directly into Revit over a shared runtime contract.

Whether you are iterating live against an open Revit session on your desktop (or over an SSH tunnel) with **`revit-rpc`**, or running batch cloud jobs against ACC / BIM 360 / local `.rvt` models on Autodesk Platform Services (APS) Design Automation with **`revit-da-runner`**, your Python code is **100% identical** and requires **zero runner-specific imports** (`Python >= 3.10`).

---

## Packages in This Monorepo

| PyPI Package | Import Name | Purpose |
| :--- | :--- | :--- |
| **[`revit-wire`](packages/revit-wire)** | `revit_wire` | Pure-stdlib runtime contract ([`SPEC.md`](SPEC.md)), `RemoteRevitError`, result envelope validation, GitHub/package target resolution, per-file SHA-256 manifest hashing, and ABI-targeted dependency wheelhouse builder (`Python >= 3.10`). |
| **[`aps-wire`](packages/aps-wire)** | `aps_wire` | Lightweight, zero-bundle APS OAuth (2LO in-memory cache + app-scoped 3LO OS keychain), `aps_request` HTTP retry/auto-refresh transport, content-addressed OSS helpers, and ACC / Docs / Forma URL & Data Management helpers (`Python >= 3.10`). |
| **[`revit-rpc`](packages/revit-rpc)** | `revit_rpc` | Live Revit HTTP RPC client, server, and CLI. Features real-time `stdout`/`stderr` console streaming, unbounded batch execution, GitHub URL execution, and incremental content-addressed remote file/dependency staging over SSH/HTTP tunnels (`Python >= 3.10`). |
| **[`revit-da-runner`](packages/revit-da-runner)** | `revit_da_runner` | Stateless APS Design Automation for Revit 2026 runner + bundled `OmniScript` C# AppBundle (CPython 3.12). Built on `revit-wire` and `aps-wire` to run against ACC Cloud Models & local `.rvt` files (`Python >= 3.10`). |

---

## Quick Start

### 1. Write a Portable Revit Script (or Package)
No special decorators or imports required — `doc`, `app`, and `files` are injected automatically, standard `sys.argv` / `argparse` works out of the box, and assigning `result = ...` returns JSON data to the caller:

```python
# count_walls.py
import argparse
import Autodesk.Revit.DB as DB

parser = argparse.ArgumentParser()
parser.add_argument("--category", default="OST_Walls")
args = parser.parse_args()

bic = getattr(DB.BuiltInCategory, args.category)
elements = (
    DB.FilteredElementCollector(doc)
    .OfCategory(bic)
    .WhereElementIsNotElementType()
    .ToElements()
)

print(f"Found {len(elements)} elements in {doc.Title}")
result = {"title": doc.Title, "count": len(elements)}
```

### 2. Run Live in Desktop Revit (`revit-rpc`)

#### Primary Setup — Native `RevitPythonServer` MSI Installer
1. Download and install the versioned **`RevitPythonServer.msi`** installer from **[RevitPythonServer Releases](https://github.com/jonhoyer/RevitPythonServer/releases)** (bundles an isolated embedded CPython 3.13 runtime + `revit-rpc` for Revit 2022–2026; no host Python setup required inside Revit), then launch Autodesk Revit and open a model.
2. Install `revit-rpc` in your local client environment (`Python >= 3.10`, `.venv`, or `uv`):
   ```powershell
   pip install revit-rpc
   ```
3. Verify connectivity and inspect the open document from any terminal:
   ```bash
   python -m revit_rpc status
   python -m revit_rpc -c "doc.Title"
   ```
   > **Transaction Safeguard (Default: ON):** By default, the Transaction Safeguard rolls back all model modifications after each call so exploratory commands can never accidentally alter your model. Toggle the Safeguard button **OFF** in the Revit ribbon when you want committed `Transaction`s to persist as an Undo step.

#### Alternative Setup — Via [pyRevit 5](https://github.com/pyrevitlabs/pyRevit) (`startup.py`)
If you use pyRevit with a CPython `>= 3.10` engine (e.g., pyRevit 5's CPython 3.12), install `revit-rpc` into that environment and add a `startup.py` script at the root of your `.extension` folder:
```python
# MyTools.extension/startup.py
from revit_rpc import start_background_server

# Pass safeguard_checker=True (default) for read-only rollback mode,
# or safeguard_checker=False (or a ribbon toggle callback) to persist committed Transactions.
start_background_server(__revit__, safeguard_checker=True)
```

#### Execute Scripts, Packages, GitHub Repos, or `pytest`
```bash
# Run a local script or package directory with CLI arguments
python -m revit_rpc count_walls.py --category OST_Doors

# Run a GitHub repository directly in live Revit
python -m revit_rpc "https://github.com/owner/repo" --category OST_Walls

# Run pytest suites inside Revit
python -m revit_rpc -m pytest tests/
```

### 3. Run Headless in the Cloud on APS Design Automation (`revit-da-runner`)
```bash
pip install revit-da-runner

# Store APS_CLIENT_ID and APS_CLIENT_SECRET once in your OS keychain
python -m revit_da_runner --configure

# Run the exact same script or GitHub repo against an ACC Cloud Model or local .rvt file
python -m revit_da_runner -m "https://acc.autodesk.eu/docs/files/projects/..." -s count_walls.py --no-download -- --category OST_Doors
python -m revit_da_runner -m sample.rvt -s "https://github.com/owner/repo" --download -o result.rvt
```

### 4. Standalone ACC / Forma / APS API Scripting (`aps-wire`)
When you only need APS OAuth, ACC Issues/RFIs/Docs, Forma, or OSS without downloading the Revit AppBundle:
```python
from aps_wire import aps_request, parse_acc_url

proj = parse_acc_url("https://acc.autodesk.eu/docs/files/projects/...")
status, issues = aps_request(
    "GET",
    f"/construction/issues/v1/projects/{proj['project_id']}/issues",
    params={"filter[status]": "open"},
)
```

---

## AI Coding Agent Skills (`skills/`)

This repository includes ready-to-use, agent-agnostic `SKILL.md` definitions under [`skills/`](skills/) that you can drop into Claude Code, Cursor, Codex, or Antigravity:

* **[`skills/revit-rpc`](skills/revit-rpc/SKILL.md):** Teaches agents the `SPEC.md` builtins, Transaction Safeguard behavior, live multi-instance Revit targeting, `pytest` execution inside Revit, and automatic cross-version dependency staging.
* **[`skills/revit-da-runner`](skills/revit-da-runner/SKILL.md):** Teaches agents headless cloud execution on APS Design Automation against ACC Cloud Models and local `.rvt` files.
* **[`skills/revit-project-customizer`](skills/revit-project-customizer/SKILL.md):** End-to-end workflow for tailoring a base Revit Python GitHub repo on isolated project branches, testing live via `revit-rpc`, and handing off pinned URLs to `revit-da-runner` or webhooks.

---

## Repository Structure

```text
revire/
├── CHANGELOG.md                   # Release history
├── LICENSE                        # MIT License
├── SPEC.md                        # Canonical Revit Script Runtime Contract (v1)
├── packages/
│   ├── aps-wire/                  # Lightweight APS OAuth, aps_request, OSS & ACC/Forma helpers
│   ├── revit-wire/                # Shared pure-stdlib protocol & packaging core
│   ├── revit-rpc/                 # Live Revit HTTP RPC client, server & CLI
│   └── revit-da-runner/           # APS Design Automation runner + OmniScript C# AppBundle
├── conformance/                   # Shared fixture scripts & dual-runner parity tests
├── docs/                          # Architecture notes & design proposals
└── skills/                        # Agent-agnostic SKILL.md files for AI coding assistants
```
