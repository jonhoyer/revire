# Changelog

All notable changes to the `revire` monorepo (`aps-wire`, `revit-wire`, `revit-rpc`, and `revit-da-runner`) are documented in this file.

## [1.1.0] - 2026-12-18

Extracted the standalone **`aps-wire`** package for lightweight Autodesk Platform Services (APS) / ACC / Forma scripting without bundling the 12 MB Revit AppBundle, and shipped Design Automation error-handling and transaction-cleanup fixes in **`revit-da-runner`**.

### Added
* **`aps-wire` (`1.1.0`):**
  * Standalone, zero-bundle APS transport and OAuth package (`Python >= 3.10`, single runtime dependency: `keyring`) with CLI `aps-wire` (`--configure`, `--login`, `--sync-token`, `--version`).
  * One-call `aps_request(...)` and `get_aps_headers(...)` supporting relative APS endpoint paths (`/construction/...`), query `params={...}`, `return_headers=True`, `auth="3lo"` (default) or `auth="2lo"`, automatic one-time token refresh on `401 Unauthorized`, and idempotency-aware `429`/`5xx` retry backoff.
  * Quiet library execution with thread-safe in-memory 2-legged token caching per `(client_id, scopes)` and ACC/Forma-safe default scopes (`"data:read data:write"` for 3LO; `"data:read data:write bucket:create bucket:read"` for 2LO, omitting `code:all`).
  * Zero-friction keychain migration: reads primary `keyring` service `"aps-wire"` with transparent fallback to `"revit-da-runner"`, preserving wider scope grants across single-use 3-legged refresh rotations.
  * Pure-stdlib SHA-256 OSS helpers (`aps_wire.oss`), Model Derivative v2 wire primitives (`encode_derivative_urn`, `decode_derivative_urn`, `get_derivative_base_path`, `get_signed_derivative_download`, `download_derivative_bytes`, `download_derivative` via CloudFront `signedcookies`), and ACC / BIM 360 / Forma helpers (`parse_acc_url`, `fetch_dm_version_data`, `resolve_acc_download_url`).
* **`revit-wire` (`1.1.0`):**
  * Pure-stdlib NIST P-256 (`ES256` / RFC 6979) cryptographic bundle key generation, canonical manifest + wheelhouse signing, and verification (`revit_wire.signing`), directly interoperable with `.NET` `ECDsa` (`nistP256` IEEE P1363) without external crypto packages.
  * Self-hosted **Forgejo / Gitea** repository URL resolution (`REVIT_WIRE_FORGEJO_HOSTS`, `FORGEJO_TOKEN`, `/src/branch/`, `/src/tag/`, `/src/commit/`, `/raw/`) cached by commit SHA alongside GitHub URLs.
  * Deterministic hash-locked wheelhouse building via `requirements.lock` (`--require-hashes`), private index / offline wheelhouse mirror flags (`REVIT_WIRE_INDEX_URL`, `REVIT_WIRE_FIND_LINKS`, `REVIT_WIRE_NO_INDEX`), and archive-level `deps_zip_sha256` digests (`ensure_cached_wheelhouse_bundle`).
  * Typed `RemoteRevitError` subclasses (`RevitUIBusyError`, `PolicyViolationError`, `SignatureVerificationError`, `SessionNotFoundError`, `AmbiguousSessionError`) and extended transaction metadata fields (`committed`, `rolled_back_by_safeguard`, `changes`, `warnings`).
* **`revit-rpc` (`1.1.0`):**
  * **Outbound WebSocket Hub (`revit_rpc.hub.RevitHub` & `ConnectedRevitSession`):** Zero-inbound-port multi-user workstation routing with Bearer token / custom JWT handshake authentication, automatic `256 KiB` frame chunking, live `session_state` tracking, `(machine_id, client_ip)` multi-machine disambiguation (`AmbiguousSessionError`), timeout `cancel` propagation, and lazy FastAPI `hub.router` integration.
  * **Stateless Per-Call Execution Modes & Two-Phase Timeouts:** Added `--mode <read|write|dry-run>`, `--label <text>`, and `--start-timeout <sec>` (`RevitUIBusyError` when Revit's UI thread is blocked by an open modal dialog), plus Revit warning capture and C# `execution_guard` delegation.
  * **Enterprise Workstation Security Policies & Signing CLI:** Added `revit-rpc keygen` and `revit-rpc sign`, `deps_zip_sha256` + `ES256` signature verification prior to disk extraction, `allow_adhoc_exec` / `write_policy` / `package_policy` enforcement, `server.enabled: false` outbound-only mode, nested `hub.*` / `server.*` / `security.*` configuration keys, and automatic `sys.path` pruning of stale cached wheelhouses.

### Changed & Fixed
* **`revit-da-runner` (`1.1.0`):**
  * Refactored `revit_da_runner.auth`, `oss`, and `acc` to consume `aps-wire>=1.1.0,<2.0.0` while passing explicit Design Automation OAuth scopes (`code:all ...`) and re-exporting `aps_request`, `get_aps_headers`, `parse_acc_url`, and `parse_oss_urn`.
  * Marked the WorkItem `result` output argument as `optional: True` so APS still uploads structured `results.json` instead of failing with `FailedMissingOutput` when `OmniScript` suppresses saving `result.rvt` after a script error.
  * Fixed `OmniScript` (`Python.cs`, `ExternalApplication.cs`) to unwind and dispose leaked inner `SubTransaction` / `Transaction` objects on the Revit main thread, guard inactive `FailuresAccessor` callbacks, and cleanly close locally opened documents.
  * Stripped trailing APS `Job Status:` JSON blocks and S3 STS query tokens from failure report tails, and parallelized `live_da_test.py` WorkItem queue execution.
* **`revit-rpc` (`1.1.0`):**
  * Avoided blocking `socket.getfqdn` reverse-DNS lookups during `revit-rpc` server socket binding on Windows.

## [1.0.0] - 2026-11-23

Initial stable `1.0.0` public release of **`revit-wire`**, **`revit-rpc`**, and **`revit-da-runner`** (paired with the native **[RevitPythonServer](https://github.com/jonhoyer/RevitPythonServer)** desktop MSI).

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
