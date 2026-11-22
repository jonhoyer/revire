# `revit-rpc`

Live HTTP RPC client, server, and CLI for executing plain Python scripts, multi-file packages (`__main__.py`), GitHub repositories, and `pytest` suites directly inside a running Autodesk Revit session (locally, over LAN/VPN/Tailscale, or via SSH port forwarding).

Part of the **[`revire`](https://github.com/fireschnupfen/revire)** monorepo and compliant with the shared **[`SPEC.md`](https://github.com/fireschnupfen/revire/blob/HEAD/SPEC.md)** runtime contract.

## Installation & Starting the Server Inside Revit

Install the client/CLI in your Python environment:

```bash
pip install revit-rpc
```

To start the background RPC listener (`127.0.0.1:9001`) inside Autodesk Revit, choose either option:

1. **Option 1 — Via [pyRevit](https://github.com/pyrevitlabs/pyRevit) (`startup.py`):**
   Install `revit-rpc` into pyRevit's CPython environment (or append its location to `sys.path`) and add a `startup.py` script at the root of your pyRevit `.extension` folder:
   ```python
   # MyTools.extension/startup.py
   from revit_rpc import start_background_server

   # safeguard_checker=False assimilates committed Transactions into one Undo step.
   # Pass True (the default) or a zero-arg callable for read-only rollback mode.
   start_background_server(__revit__, safeguard_checker=False)
   ```

2. **Option 2 — Via [RevitPythonServer](https://github.com/fireschnupfen/RevitPythonServer):**
   Install the standalone native **[RevitPythonServer](https://github.com/fireschnupfen/RevitPythonServer)** Revit add-in, which bundles an embedded CPython runtime + `revit-rpc` with a Revit ribbon UI and an interactive Transaction Safeguard toggle (no pyRevit required).

## CLI Usage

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

## Remote Access via SSH Tunnel

To run `revit-rpc` against a remote Windows Revit machine (over a LAN or VPN) without exposing port `9001` on the network, keep the server bound to `127.0.0.1` and tunnel over SSH:

1. **One-time setup on the Revit machine** (PowerShell as Administrator):
   ```powershell
   Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
   Start-Service sshd
   Set-Service -Name sshd -StartupType Automatic
   ```
   *(Note for Active Directory domain-joined machines when offline from the domain controller: if `ssh` resets immediately with `Connection reset ... port 22`, comment out the two `Match Group administrators` / `AuthorizedKeysFile __PROGRAMDATA__/...` lines at the bottom of `C:\ProgramData\ssh\sshd_config` and run `Restart-Service sshd`.)*

2. **Open the tunnel from your client laptop** (leave this terminal open; add extra `-L` flags for additional Revit sessions):
   ```bash
   ssh -N -L 9001:127.0.0.1:9001 user@<revit-machine-ip>
   ```

3. **Run `revit-rpc` from another terminal on your laptop** with remote staging enabled (so local scripts, `--file` inputs, and dependencies are uploaded over HTTP instead of resolved as local paths):
   ```powershell
   $env:REVIT_RPC_REMOTE = "1"
   python -m revit_rpc status
   python -m revit_rpc "https://github.com/owner/repo"
   ```
   *(Or pass `--remote` on individual commands.)*

### Shutting Down / Removing SSH on the Revit Machine

To turn off the SSH server on the Revit machine (PowerShell as Administrator):

```powershell
# Stop sshd and prevent it from starting on reboot (keeps OpenSSH installed)
Stop-Service sshd
Set-Service -Name sshd -StartupType Disabled

# Optional: completely uninstall OpenSSH Server (and its firewall rule)
Remove-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
```
