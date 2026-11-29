# Changelog

All notable changes to the `revire` monorepo (`revit-wire`, `revit-rpc`, and `revit-da-runner`) are documented in this file.

## [1.0.0] - 2026-11-23

Initial stable `1.0.0` public release of **`revit-wire`**, **`revit-rpc`**, and **`revit-da-runner`** (paired with the native **[RevitPythonServer](https://github.com/fireschnupfen/RevitPythonServer)** desktop MSI).

### Breaking Changes from Pre-1.0 Drafts
* **Python >= 3.10 Minimum:** Standardized `requires-python = ">=3.10"` across `revit-wire`, `revit-rpc`, and `revit-da-runner` (previously `>=3.8` / `>=3.9`).
* **Separated Server `bind_host` from Client `host` (`revit-rpc`):** The Revit server now reads its bind interface exclusively from `REVIT_RPC_BIND_HOST` or `config.json`'s `bind_host` key (defaulting to `127.0.0.1`), while `REVIT_RPC_HOST` and `host` apply strictly to client connections. Every non-loopback server listener strictly requires a configured Bearer token (`REVIT_RPC_TOKEN` or `token`).

### Added
* **`revit-wire` (`1.0.0`):**
  * Shared `SPEC.md` v1 runtime contract (`RemoteRevitError`, JSON result validation, clean traceback formatting).
  * Unified target resolution for `.py` scripts, `__main__.py` / `src/` packages, and GitHub repository URLs (cached by commit SHA with multi-service keyring + `gh auth token` discovery).
  * Content-addressed SHA-256 project manifests, Zip-Slip & symlink/junction containment checks (`safe_extract_zip`, `is_within_project_root`), best-effort secret/credential file exclusion with `stderr` reporting, and ABI-targeted wheelhouse staging via `uv` or `pip`.
* **`revit-rpc` (`1.0.0`):**
  * Live HTTP/NDJSON RPC server, client, and CLI (`revit-rpc`) with real-time `stdout`/`stderr` streaming, multi-instance port auto-increment (`9001..9010`), concurrent `/info` discovery (`revit-rpc status`, `--target`), live document metadata tracking, and incremental remote staging (`--remote` / `REVIT_RPC_REMOTE=1`).
  * Loopback browser CSRF / DNS-rebinding defenses, constant-time Bearer token verification, atomic `TransactionGroup` rollback on unhandled exceptions / invalid results / unclosed inner transactions, and queue cancellation before execution on client timeout or disconnect.
* **`revit-da-runner` (`1.0.0`):**
  * Stateless APS Design Automation for Revit 2026 runner (`revit-da-runner`) + bundled `OmniScript` C# AppBundle (`.NET 8` + embedded CPython `3.12.9`) with complete third-party software notices (`THIRD_PARTY_NOTICES.md`).
  * App-scoped 3-legged OAuth credential isolation (`APS_3LO_REFRESH_<app_hash>` in OS `keyring`, short-lived access tokens in `token_cache_<app_hash>.json`), OAuth `state` validation, and explicit `--sync-token` cloud state sharing (`omniscript-state-<app_hash>`).
  * Content-addressed OSS caching, idempotency-aware HTTP `429`/`5xx` retry backoff, stale AppBundle version detection (`[bundle:<sha12>]` marker), and unique per-run output directories under `<Downloads>/revit-da-<run_id>/`.
