# `revire` — Python Runtime & Runners for Autodesk Revit (`revit-rpc`, `revit-da-runner`, `revit-wire`)

> **Write Python once. Run it live in desktop Autodesk Revit (`revit-rpc`) or headless in the cloud on APS Design Automation (`revit-da-runner`).**

---

## Why `revire`?

Just as **Revit** is a portmanteau of *Revise-Instantly* (*Revise* + *Edit*), **`revire`** combines **Revit** (*Revise*) + **Wire** — wiring plain Python scripts, multi-file packages, GitHub repositories, and AI coding agents directly into Revit over a shared runtime contract.

Whether you are iterating live against an open Revit session on your desktop (or over an SSH tunnel) with **`revit-rpc`**, or running batch cloud jobs against ACC / BIM 360 / local `.rvt` models on Autodesk Platform Services (APS) Design Automation with **`revit-da-runner`**, your Python code is **100% identical** and requires **zero runner-specific imports**.

---

## Packages in This Monorepo

| PyPI Package | Import Name | Purpose |
| :--- | :--- | :--- |
| **[`revit-wire`](packages/revit-wire)** | `revit_wire` | Pure-stdlib runtime contract ([`SPEC.md`](SPEC.md)), `RemoteRevitError`, result envelope validation, GitHub/package target resolution, per-file SHA-256 manifest hashing, and ABI-targeted dependency wheelhouse builder. |
| **[`revit-rpc`](packages/revit-rpc)** | `revit_rpc` | Live Revit HTTP RPC client, server, and CLI. Features real-time `stdout`/`stderr` console streaming, unbounded batch execution, GitHub URL execution, and incremental content-addressed remote file/dependency staging over SSH/HTTP tunnels. |
| **[`revit-da-runner`](packages/revit-da-runner)** | `revit_da_runner` | Stateless APS Design Automation for Revit runner + bundled `OmniScript` C# AppBundle. Supports ACC Cloud Models & local `.rvt` files, content-addressed OSS caching, and OS keychain (`keyring`) + `os.environ` authentication. |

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

#### Start the Server Inside Revit (One-Time Setup)
Choose either setup option inside Autodesk Revit:

* **Option A — Via [pyRevit](https://github.com/pyrevitlabs/pyRevit) (`startup.py`):**
  Install `revit-rpc` into your pyRevit CPython environment (or add its path to `sys.path`) and add a `startup.py` file at the root of your `.extension` folder:
  ```python
  # MyTools.extension/startup.py
  from revit_rpc import start_background_server

  # safeguard_checker=False allows committed Transactions to persist in the model.
  # Pass True (the default) or a ribbon-button callback for read-only rollback mode.
  start_background_server(__revit__, safeguard_checker=False)
  ```
* **Option B — Via [RevitPythonServer](https://github.com/fireschnupfen/RevitPythonServer):**
  Install the standalone native **[RevitPythonServer](https://github.com/fireschnupfen/RevitPythonServer)** Revit add-in, which embeds CPython + `revit-rpc` out of the box with a Revit ribbon UI and an interactive Transaction Safeguard toggle (no pyRevit required).

#### Execute Scripts, Packages, GitHub Repos, or `pytest` from Any Terminal
```bash
pip install revit-rpc

# Check active Revit RPC instances (port, Revit version, open document)
python -m revit_rpc status

# Run a local script or package directory with CLI arguments
python -m revit_rpc count_walls.py --category OST_Doors

# Run a GitHub repository directly in live Revit
python -m revit_rpc "https://github.com/owner/repo" --category OST_Walls

# Run inline Python code or pytest inside Revit
python -m revit_rpc -c "result = doc.Title"
python -m revit_rpc -m pytest tests/
```

### 3. Run Headless in the Cloud on APS Design Automation (`revit-da-runner`)
```bash
pip install revit-da-runner

# Store APS_CLIENT_ID and APS_CLIENT_SECRET once in your OS keychain
python -m revit_da_runner --configure

# Run the exact same script or GitHub repo against an ACC Cloud Model or local .rvt file
python -m revit_da_runner -m "https://acc.autodesk.eu/docs/files/projects/..." -s count_walls.py -- --category OST_Doors
python -m revit_da_runner -m sample.rvt -s "https://github.com/owner/repo" --download -o result.rvt
```

---

## AI Coding Agent Skills (`skills/`)

This repository includes ready-to-use, agent-agnostic `SKILL.md` definitions under [`skills/`](skills/) that you can drop into Claude Code, Cursor, Codex, or Antigravity:

* **[`skills/revit-rpc`](skills/revit-rpc/SKILL.md):** Teaches agents the `SPEC.md` builtins, live multi-instance Revit targeting, `pytest` execution inside Revit, and automatic cross-version dependency staging.
* **[`skills/revit-da-runner`](skills/revit-da-runner/SKILL.md):** Teaches agents headless cloud execution on APS Design Automation against ACC Cloud Models and local `.rvt` files.
* **[`skills/revit-project-customizer`](skills/revit-project-customizer/SKILL.md):** End-to-end workflow for tailoring a base Revit Python GitHub repo on isolated project branches, testing live via `revit-rpc`, and handing off pinned URLs to `revit-da-runner` or webhooks.

---

## Repository Structure

```text
revire/
├── LICENSE                        # MIT License
├── SPEC.md                        # Canonical Revit Script Runtime Contract (v1)
├── packages/
│   ├── revit-wire/                # Shared pure-stdlib protocol & packaging core
│   ├── revit-rpc/                 # Live Revit HTTP RPC client, server & CLI
│   └── revit-da-runner/           # APS Design Automation runner + OmniScript C# AppBundle
├── conformance/                   # Shared fixture scripts & dual-runner parity tests
├── docs/                          # Architecture notes & design proposals
└── skills/                        # Agent-agnostic SKILL.md files for AI coding assistants
```

### Recommended GitHub Repository Metadata
* **Description:** `Write Python once, run in live Autodesk Revit (revit-rpc) or APS Design Automation (revit-da-runner) over a shared runtime wire (revit-wire).`
* **Topics:** `revit`, `revit-api`, `aps`, `design-automation`, `bim`, `autodesk-platform-services`, `python`, `mcp`
