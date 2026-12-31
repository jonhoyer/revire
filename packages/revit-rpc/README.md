# `revit-rpc`

Live HTTP RPC client, server, and CLI for executing plain Python scripts, multi-file packages (`__main__.py`), GitHub repositories, and `pytest` suites directly inside a running Autodesk Revit session (locally, over LAN/VPN/Tailscale, or via SSH port forwarding).

Part of the **[`revire`](https://github.com/jonhoyer/revire)** monorepo and compliant with the shared **[`SPEC.md`](https://github.com/jonhoyer/revire/blob/HEAD/SPEC.md)** runtime contract (`Python >= 3.10`).

## Desktop Setup (Starting the Server Inside Revit)

### Primary Setup — Native `RevitPythonServer` MSI Installer
1. Download and install the versioned **`RevitPythonServer.msi`** from **[RevitPythonServer Releases](https://github.com/jonhoyer/RevitPythonServer/releases)** (bundles an isolated embedded CPython 3.13 runtime + `revit-rpc` for Revit 2022–2026; no host Python setup required inside Revit), then launch Autodesk Revit and open a model.
2. Install `revit-rpc` in your client environment (`Python >= 3.10`, `.venv`, or `uv`):
   ```powershell
   pip install revit-rpc
   ```
3. Verify discovery and read the open document's title:
   ```bash
   python -m revit_rpc status
   python -m revit_rpc -c "doc.Title"
   ```

### Alternative Setup — [pyRevit 5](https://github.com/pyrevitlabs/pyRevit) (`startup.py`)
With a pyRevit CPython `>= 3.10` engine (such as pyRevit 5's CPython 3.12), install `revit-rpc` into that Python environment and add `startup.py` at the root of your `.extension` folder:
```python
# MyTools.extension/startup.py
from revit_rpc import start_background_server

# Defaults to safeguard_checker=True (read-only rollback mode).
# Pass safeguard_checker=False (or a zero-arg callable) to persist committed Transactions.
start_background_server(__revit__, safeguard_checker=True)
```

### Transaction Safeguard & Atomicity
* **Default Rollback Safeguard:** When `safeguard_checker` is `True` (the default, or when the ribbon Safeguard toggle is **ON** in `RevitPythonServer`), every call runs inside an outer `TransactionGroup` that is rolled back before returning `result`—protecting live models during exploration.
* **Persisting Changes:** Disarm the Safeguard in the Revit ribbon (or pass `safeguard_checker=False`) so committed `Transaction`s assimilate into a single Revit Undo step.
* **Atomic Failure Rollback:** Even with the Safeguard off, if a script raises an unhandled exception, returns a non-JSON-serialisable `result`, or leaves a `Transaction` open (`doc.IsModifiable`), the call fails with `RemoteRevitError` and rolls back its `TransactionGroup`.

## CLI Usage

```bash
# Run a local script or package directory with CLI arguments (forwarded to sys.argv)
python -m revit_rpc my_script.py --level "Level 1"
python -m revit_rpc ./my_package --count 5

# Run a GitHub repository directly inside live Revit
python -m revit_rpc "https://github.com/owner/repo" --count 5

# Run an installed CLI module (such as pytest) inside Revit
python -m revit_rpc -m pytest tests/

# Run inline Python code (evaluated as an expression when possible, else statements)
python -m revit_rpc -c "doc.Title"

# Stage extra pip packages (bare comma shorthand or repeated -d flags for full PEP 508 specs)
python -m revit_rpc -d openpyxl,pillow my_script.py
python -m revit_rpc -d "numpy>=1.24,<2.0" -d "pydantic[email]>=2.0" my_script.py
```

## Persistent Configuration, `bind_host` vs `host`, & Multi-Revit Discovery

Configuration is stored in `%LOCALAPPDATA%\revit-rpc\config.json` on Windows or `~/.config/revit-rpc/config.json` on macOS/Linux (or project-local `.revit-rpc/config.json` with `--local`):

* **`host` (client-only):** Target hostname/IP where `revit-rpc` client commands connect (`REVIT_RPC_HOST`). Changing `host` never changes where a local Revit server listens.
* **`bind_host` (server-only):** Interface address where the local Revit RPC server binds (`REVIT_RPC_BIND_HOST`, default `127.0.0.1`). **Non-loopback listeners (`0.0.0.0` or LAN/Tailscale IPs) strictly require a configured Bearer `token`** (`REVIT_RPC_TOKEN` or `config set token <secret>`); without a token, the server refuses non-loopback binds and stays on `127.0.0.1`.
* **`port` & `token` (shared):** Base port (`9001`, auto-incrementing across `9001..9010` when multiple Revit sessions run) and Bearer token. Running Revit sessions detect `config.json` updates within ~1s and hot-reload live.

```bash
# Interactive setup prompt
python -m revit_rpc --configure

# Client connection target vs server bind address (tokens are redacted in CLI output)
python -m revit_rpc config set host 100.64.1.25
python -m revit_rpc config set token "<strong-secret>"
python -m revit_rpc config set bind_host 100.64.1.25
python -m revit_rpc config show
python -m revit_rpc config reset

# List active Revit instances across ports 9001..9010 and target by port, version, or document title
python -m revit_rpc status
python -m revit_rpc --target 2026 my_script.py
python -m revit_rpc --target Hospital my_script.py
```

### Environment Variables
| Variable | Purpose |
| :--- | :--- |
| `REVIT_RPC_HOST` | Client target hostname/IP (default `127.0.0.1`) |
| `REVIT_RPC_BIND_HOST` | Server bind interface on the Revit machine (default `127.0.0.1`; requires `REVIT_RPC_TOKEN` if non-loopback) |
| `REVIT_RPC_PORT` | Base TCP port (default `9001`) |
| `REVIT_RPC_URL` | Full client endpoint URL override (e.g. `http://127.0.0.1:9001`) |
| `REVIT_RPC_TOKEN` | Bearer token for authentication |
| `REVIT_RPC_REMOTE` | Set to `1` to force remote file/dependency upload (`POST /stage`) over SSH tunnels |
| `REVIT_RPC_CONFIG_PATH` | Override path to `config.json` |
| `REVIT_RPC_CACHE_DIR` | Override server staging cache directory |
| `GITHUB_TOKEN` / `GH_TOKEN` | Token for fetching private GitHub repositories |

### Python API & Outbound WebSocket Hub (`RevitHub`)
```python
from revit_rpc import RevitHub, configure, discover_instances, exec_code, run, run_module

# Preferred entry point for .py scripts, package directories, and GitHub / Forgejo URLs
data = run(
    "count_walls.py",
    cli_args=["--category", "OST_Walls"],
    mode="read",          # "read" | "write" | "dry_run"
    start_timeout=8.0,    # Fail fast with RevitUIBusyError if a modal dialog blocks Revit
)

# Inline expressions or statements
title = exec_code("doc.Title")

# Run an installed Python module inside Revit (e.g. pytest)
exit_code = run_module("pytest", cli_args=["tests/"])

# Configure persistent settings or discover running Revit instances
instances = discover_instances()
configure(host="127.0.0.1", port=9001)
```

#### Multi-User Outbound WebSocket Hub (`FastAPI` / Zero Inbound Workstation Ports)
For multi-user office or cloud deployments where workstations initiate outbound `wss://` connections (`RevitPythonServer` `hub.url` + `hub.token`), mount `RevitHub` inside any FastAPI service:
```python
from fastapi import FastAPI
from revit_rpc import AmbiguousSessionError, RevitHub

app = FastAPI()
hub = RevitHub(token="<256-bit-shared-secret>")  # or custom verify_token=async_jwt_verifier
app.include_router(hub.router)                   # Exposes /ws for outbound workstation connections

@app.post("/tools/tag-doors")
async def tag_doors(user_email: str, machine_id: str | None = None):
    session = hub.get_session(user_email, machine_id=machine_id)
    return await session.run(
        "./approved_tools/door_tagger",
        mode="write",
        label="Tag Doors",
        start_timeout=8.0,
        timeout=30.0,
        raw_response=True,
    )
```

#### Cryptographic Bundle Signing (`ES256` / NIST P-256)
```bash
# Generate an ES256 signing keypair (embed public_key in workstation policy.json trusted_public_keys)
python -m revit_rpc keygen --out-private signing.pem --out-public signing.pub

# Sign a project directory + hash-locked wheelhouse (writes .revit-rpc.sig)
python -m revit_rpc sign ./approved_tools/door_tagger --key signing.pem
```

## Remote Access via SSH Tunnel

To run `revit-rpc` against a remote Windows Revit machine (from macOS, Linux, or Windows) without exposing port `9001` on the network, keep the server bound to `127.0.0.1` and tunnel over SSH:

1. **One-time setup on the Windows Revit machine** (PowerShell as Administrator):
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

3. **Run `revit-rpc` from another terminal on your client machine** with remote staging enabled:
   * **macOS / Linux (`bash` / `zsh`):**
     ```bash
     export REVIT_RPC_REMOTE=1
     python -m revit_rpc status
     python -m revit_rpc "https://github.com/owner/repo"
     ```
   * **Windows (`PowerShell`):**
     ```powershell
     $env:REVIT_RPC_REMOTE = "1"
     python -m revit_rpc status
     python -m revit_rpc "https://github.com/owner/repo"
     ```
   *(Or pass `--remote` on individual commands.)*

### Shutting Down / Removing SSH on the Revit Machine

```powershell
Stop-Service sshd
Set-Service -Name sshd -StartupType Disabled

# Optional: completely uninstall OpenSSH Server (and its firewall rule)
Remove-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
```
