# `revit-rpc`

Live HTTP RPC client, server, and CLI for executing plain Python scripts, multi-file packages (`__main__.py`), GitHub repositories, and `pytest` suites directly inside a running Autodesk Revit session (locally, over LAN/VPN/Tailscale, or via SSH port forwarding).

Part of the **[`revire`](../../README.md)** monorepo and compliant with the shared **[`SPEC.md`](../../SPEC.md)** runtime contract.

## Usage

```bash
# Run a local script or package directory with CLI arguments (forwarded to sys.argv)
python -m revit_rpc my_script.py --level "Level 1"
python -m revit_rpc ./my_package --count 5

# Run a GitHub repository directly inside live Revit
python -m revit_rpc "https://github.com/owner/repo" --count 5

# Run an installed CLI module (such as pytest) inside Revit
python -m revit_rpc -m pytest tests/

# Run inline Python code
python -m revit_rpc -c "result = doc.Title"
```

## Persistent Configuration & Multi-Revit Discovery

* **Persistent & Live-Reloaded Host/Port/Token Configuration** (stored in `%LOCALAPPDATA%\revit-rpc\config.json` on Windows or `~/.config/revit-rpc/config.json` on macOS/Linux, or project-local `.revit-rpc/config.json` with `--local`). Running Revit sessions on the same machine automatically detect global `config.json` changes within ~1 second and hot-rebind their listening host/port/token without restarting Revit:
  ```bash
  # Interactive setup prompt
  python -m revit_rpc --configure

  # Set / inspect / reset configuration directly
  python -m revit_rpc config set host 100.64.1.25
  python -m revit_rpc config set port 9001
  python -m revit_rpc config show
  python -m revit_rpc config reset
  ```
* **Multi-Revit Port Auto-Increment & Cross-Machine Autodetect:**
  When multiple Revit sessions run simultaneously, the server automatically binds the first free port in `9001..9010`. The client probes `GET /info` across `9001..9005` over HTTP (working identically across `localhost`, LAN/Tailscale, and SSH port-forwards `ssh -L 9001:127.0.0.1:9001 -L 9002:127.0.0.1:9002 user@workstation`):
  ```bash
  # List all active Revit instances on the target host (port, version, open document, PID)
  python -m revit_rpc status

  # Target a specific open Revit instance by port, Revit version, or document name substring
  python -m revit_rpc --target 2025 my_script.py
  python -m revit_rpc --target Hospital my_script.py
  ```
