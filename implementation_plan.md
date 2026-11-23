# `revire` v1.0.0 Final Pre-Release Implementation Plan

The 1.0 release pairs the three Python packages with the RevitPythonServer MSI. The native add-in is the primary desktop quick start. This plan incorporates the three audits and the [release review](RELEASE_1.0_ISSUES.md). The checks under [Release sign-off](#release-sign-off) apply to the release candidate.

> [!NOTE]
> **Baseline Already in Working Tree (Verified: 55/55 `pytest` passed, `twine check --strict` passed on all 6 dists):**
> * MIT `LICENSE` files at repo root and in all 3 subpackages (`Jonas Hoyer`), versions bumped to `1.0.0`, internal pins set to `>=1.0.0,<2.0.0`, `[project.urls]` / `keywords` / `classifiers` added, `revit-da-runner` set to `requires-python = ">=3.9"`, `__version__` & `--version` added.
> * Loopback browser CSRF / DNS-rebinding guards (`Origin`, `Sec-Fetch-Site`, `Content-Type: application/json`, loopback `Host` check) in [server.py](packages/revit-rpc/revit_rpc/server.py).
> * Zip-Slip path containment (`safe_extract_zip` / `_is_safe_subpath`) in [packaging.py](packages/revit-wire/revit_wire/packaging.py), [server.py](packages/revit-rpc/revit_rpc/server.py), and [Python.cs](packages/revit-da-runner/dotnet/OmniScript/Python.cs).
> * Live Revit document metadata (`ViewActivated`, `DocumentOpened`, `DocumentClosed`) & `FailuresProcessing` registration in [server.py](packages/revit-rpc/revit_rpc/server.py); `.pdb` stripping in `OmniScript` `Release` builds; `from __future__` + sibling `.py` + `sys.argv` line-number parity in [packaging.py](packages/revit-wire/revit_wire/packaging.py); OIDC Trusted Publishing in [publish.yml](.github/workflows/publish.yml).

---

## Issue 1 — Transaction atomicity and cleanup on desktop and DA

* **Sources:** Codex Blocker #2; Claude 1.4, 2.14, 2.35
* **Affected Files:**
  * [safeguard.py](packages/revit-rpc/revit_rpc/safeguard.py#L44-L73) (`run_guarded`)
  * [server.py](packages/revit-rpc/revit_rpc/server.py#L345-L389) (`_execute_job`)
  * [Python.cs](packages/revit-da-runner/dotnet/OmniScript/Python.cs) and [ExternalApplication.cs](packages/revit-da-runner/dotnet/OmniScript/ExternalApplication.cs) handle the DA transaction group and decide whether to save or sync.
* **Problem:**
  1. When the safeguard is disarmed (`armed == False`), `run_guarded`'s `finally:` block calls `tg.Assimilate()` unconditionally—even when `fn()` raised an exception or left an open `Transaction` (`doc.IsModifiable == True`), or when `json.dumps(result, default=_reject_non_json)` subsequently raises `TypeError` outside `run_guarded`. Partial model mutations from a failed script are persisted instead of rolled back.
  2. Exceptions thrown by `tg.Assimilate()` or `tg.RollBack()` are silently swallowed by `except Exception: pass`.
* **Exact Fix:**
  1. In `_execute_job` ([server.py](packages/revit-rpc/revit_rpc/server.py#L356-L370)), move `json.dumps(result, default=_reject_non_json)` **inside** `call()` so non-JSON `result` validation runs inside `run_guarded` and triggers rollback on `TypeError` (matching `OmniScript` [Python.cs](packages/revit-da-runner/dotnet/OmniScript/Python.cs#L131)).
  2. On both runners, check that the outer group starts successfully. Assimilate only after a clean script return, validated result, and closed inner transactions, with the desktop safeguard off. A successful call with the safeguard on should return its result after verified rollback. Check the transaction status returned by each Revit operation.
  3. Treat an unclosed transaction as a script error. Revit requires all inner transactions to finish before the group can roll back. A runner cannot close a script-owned transaction through the outer group. Report whether rollback was confirmed and suppress DA model save and sync on any execution or cleanup error. [Autodesk transaction-group rollback](https://help.autodesk.com/cloudhelp/2026/ENU/Revit-API-MainReference/files/html/2efcf628-bb40-bf36-a2e4-eaeca4cca461.htm)
  4. Dispose the group on every path. Preserve the original exception and traceback, record any cleanup failure alongside it, and surface a cleanup error when it is the only failure. Apply this to the C# exception path as well, where a second rollback attempt can mask the original error.

**Acceptance.** Exercise clean commits with the safeguard on and off, a committed edit followed by an exception, an invalid result after a commit, and a script that leaves a transaction open. Test unexpected return statuses and exceptions during assimilation, rollback and disposal. Verify error envelopes and the DA save/sync decision. Confirm actual model state in the live checks below.

---

## Issue 2 — Prevent Replay Across Instances, Timed-Out Queue Execution, & Duplicate WorkItems
* **Sources:** Codex Blocker #3; Claude 2.11, 2.19, 2.24
* **Affected Files:**
  * [client.py](packages/revit-rpc/revit_rpc/client.py#L410-L435) (`_post`)
  * [server.py](packages/revit-rpc/revit_rpc/server.py#L298-L320) (`_Job`, `_run_job`, `_dispatch`, `_stream_job`)
  * [auth.py](packages/revit-da-runner/revit_da_runner/auth.py#L158-L193) (`api_request`)
  * [da.py](packages/revit-da-runner/revit_da_runner/da.py#L366-L372) (`run_workitem`), [oss.py](packages/revit-da-runner/revit_da_runner/oss.py#L95-L98) (`upload_bytes_to_oss`, `download_bytes_from_oss`)
* **Problem:**
  1. **RPC cross-instance replay:** `TimeoutError` subclasses `OSError` on Python 3.10+. In `client._post`, `except (URLError, OSError)` catches mid-execution timeouts or connection resets *after* instance #1 accepted the job, discovers instance #2 on the next port, and replays `/call` or `/exec` onto a different Revit model.
  2. **Queued execution after timeout:** In `_dispatch` / `_stream_job`, a job that times out while waiting in `_queue` still executes later when Revit's main thread drains `_queue`.
  3. **APS WorkItem duplicate submission & HTTP 429/5xx polling drops:** `api_request` retries `POST /workitems` on client socket timeouts (risking duplicate WorkItems if APS accepted the first `POST`), yet does **not** retry HTTP `429` / `502` / `503` / `504` responses during WorkItem polling (`GET /workitems/{id}`). Also, S3 `PUT`/`GET` uses a hard 60s timeout that is tight for large `.rvt` models.
* **Exact Fix:**
  1. **Connect-refused-only fallback ([client.py](packages/revit-rpc/revit_rpc/client.py#L412)):** Add `_is_connect_refused(exc)` checking strictly for `ConnectionRefusedError` (or `URLError` whose `.reason` is `ConnectionRefusedError` / `errno.ECONNREFUSED` / WinError `10061`). Re-raise immediately on any other error (`TimeoutError`, `RemoteDisconnected`, `ConnectionResetError`, `HTTPError`) so accepted requests are never replayed.
  2. Give each queued job an atomic start-or-cancel transition. A deadline that expires before execution, or a streaming disconnect detected before execution, cancels the queued job. If execution has started, report that its outcome is unknown to the caller. Finish any waiting response and avoid resubmitting the job.
  3. **Idempotency-aware retries + HTTP 429/5xx backoff ([auth.py](packages/revit-da-runner/revit_da_runner/auth.py#L158-L193), [da.py](packages/revit-da-runner/revit_da_runner/da.py#L366), [oss.py](packages/revit-da-runner/revit_da_runner/oss.py#L95)):**
     * Add a configurable request timeout and make retry policy operation-specific. Default non-idempotent submissions and single-use credential exchanges to one attempt.
     * For idempotent methods (`GET`, `HEAD`, `PUT`, `DELETE`, `OPTIONS`): retry HTTP `429`, `502`, `503`, `504` (and `500` on `GET`/`HEAD`) across attempts using the `Retry-After` header (capped at 30s) or exponential backoff (`2 ** (attempt + 1)`).
     * Send `POST /workitems` once, including on `429`, `502`, `503`, `504`, and transport errors. A future retry requires an APS-documented guarantee for that operation. A lost response can leave submission status unknown. Apply the same single-attempt rule to authorization-code redemption and rotating refresh tokens. [HTTP retry semantics](https://www.rfc-editor.org/rfc/rfc9110.html#section-9.2.2)
     * Pass `timeout=300` on S3 binary `PUT`/`GET` calls in `oss.py`.
**Acceptance.** Count outgoing requests. A definite connection refusal may trigger RPC discovery. A timeout or reset after submission must send only one execution request. Exercise a timeout on each side of the queued-to-running transition. APS polling retries transient failures with backoff. Each WorkItem creation, authorization-code exchange, and refresh-token rotation sends one POST even when the response is lost or returns a transient HTTP error.

---

## Issue 3 — Mandatory Auth on Non-Loopback Binds & `bind_host` Separation (`revit-rpc`)
* **Sources:** Codex Blocker #4; Claude 1.2 (sub-point), 2.1, 2.4, 2.5, 2.12
* **Affected Files:**
  * [server.py](packages/revit-rpc/revit_rpc/server.py#L540-L895)
  * [cli.py](packages/revit-rpc/revit_rpc/cli.py#L186-L268)
* **Problem:**
  1. `server.py` reads the same `host` key from `config.json` that clients set to reach a remote machine, and allows binding `0.0.0.0` or LAN/Tailscale IPs with no Bearer token (logging only an invisible `stderr` warning inside GUI Revit).
  2. `_serve` swallows initial bind failures silently; calling `start_background_server` twice spawns a second listener; token comparison uses `==` instead of `hmac.compare_digest`; `cli.py` echoes raw tokens to stdout on `config set token` and `--configure`.
* **Exact Fix:**
  1. **Separate `bind_host` option + mandatory token on non-loopback:**
     * Add `REVIT_RPC_BIND_HOST` env var and `bind_host` key in `config.json` (`revit-rpc config set bind_host <ip>`). `_resolve_server_bind_config` resolves the bind address from the explicit `host=` argument, then `REVIT_RPC_BIND_HOST`, then `cfg["bind_host"]`, then `127.0.0.1`. The server **no longer reads** `REVIT_RPC_HOST` / `cfg["host"]` at all; those become client-only ("where to connect"). Keeping them as a fallback would preserve the original fault: a user who sets `host` to reach a remote machine would still make their local Revit try to bind to that address. This is a breaking change for anyone who used `host` to expose the server; note it in `CHANGELOG.md` and the README. (`port` stays shared, since client and server must agree on it.)
     * Require a bearer token for every non-loopback listener. Apply the policy on startup and every config reload, including a token-only edit. If the effective token disappears, reject requests on the existing non-loopback socket immediately and fall back to loopback. A rebind or fallback failure must keep the authentication requirement in force.
  2. **Server lifecycle & token hygiene:**
     * Log bind errors in `_serve` to `sys.stderr` instead of silent `return`.
     * Guard the starting and listening states together. Concurrent startup calls must share one listener and one set of Revit event registrations, including before the background thread publishes `_httpd`. Expose bind failures to the caller and permit a subsequent startup attempt.
     * Use `hmac.compare_digest(auth_header.encode("utf-8"), f"Bearer {expected}".encode("utf-8"))` in `_check_auth_status`.
     * Redact tokens in `config set token`, `--configure`, and `config show`, including the nested saved configuration. Report whether a token is set.

**Acceptance.** Cover a client-only `host` change, an explicit authenticated LAN bind, token removal and rotation on that live listener, and unauthenticated requests while it falls back to loopback. Start twice concurrently before the first bind completes. Assert one listener and check configuration summaries for the dummy token.

---

## Issue 4 — Prevent Secret File Disclosure in Packaging & `/stage` Retry Reads
* **Sources:** Codex Blocker #5
* **Affected Files:**
  * [packaging.py](packages/revit-wire/revit_wire/packaging.py#L34-L55) & [packaging.py](packages/revit-wire/revit_wire/packaging.py#L723-L736) (`iter_project_files`)
  * [client.py](packages/revit-rpc/revit_rpc/client.py#L640-L674) (`stage_remote_target`)
* **Problem:**
  1. `iter_project_files` packages `.env`, `.env.*`, `credentials.json`, `local.settings.json`, `*.local.json`, `.token_cache.json`, `.entra_token_cache.json`, and private key files (`*.pem`, `*.key`, `*.pfx`, `*.p12`) when archiving a project directory for APS OSS or `--remote` RPC staging.
  2. In `stage_remote_target`, when a remote server returns `{"status": "cache_miss", "missing_files": [...]}`, the client reads and base64-uploads every requested `rel_path` without verifying `rel_path in manifest`, allowing a malicious/compromised remote server to read arbitrary files off the client filesystem (e.g., `../../.ssh/id_rsa` or `.env`).
* **Exact Fix:**
  1. Add `_is_skipped_project_file(fname)` in `packaging.py` and call it in `iter_project_files`, excluding:
     * Exact names (case-insensitive): `.revire_complete`, `.env`, `credentials.json`, `local.settings.json`, `.token_cache.json`, `.entra_token_cache.json`, `.pypirc`, `.npmrc`, `.netrc`, `.ds_store`, `thumbs.db`.
     * `.env.*` variants (e.g. `.env.local`, `.env.production`), **except** safe documentation templates (`.env.example`, `.env.sample`, `.env.template`).
     * Extensions (case-insensitive): `.pyc`, `.pyo`, `.pyd`, `.rvt`, `.rfa`, `.rte`, `.local.json`, `.pem`, `.key`, `.pfx`, `.p12`, `.kdbx`.
     * Report what was left out: when any file is skipped for a secret-related rule (not the routine `.pyc`/cache ones), print one line to `stderr` listing the skipped relative paths, so a script that expects its `.env` or key file on the remote side fails with an obvious cause. Document the exclusion list in the `revit-wire` README and state that it is a best-effort deny-list, not a guarantee.
     * Prune credential directories such as `.aws` and `.ssh`, and exclude app token caches such as `token_cache.json` and `token_cache_<app-hash>.json`. Use one inclusion rule for DA project archives and RPC manifests. Resolve each automatically selected file and directory against the project root, including symbolic links and Windows junctions. Recheck containment when opening files for initial upload or retry. User-selected extra files retain their explicitly supplied paths.
  2. In `stage_remote_target` ([client.py](packages/revit-rpc/revit_rpc/client.py)):
     * Validate every `rel_path` in `resp.get("missing_files") or []` against `manifest`: if `rel_path not in manifest`, raise `RuntimeError(f"Remote server requested file outside manifest: {rel_path!r}")`.
     * Validate every `logical_name` in `resp.get("missing_extra_files") or []` against `extra_payload`: if `logical_name not in extra_payload`, raise `RuntimeError(f"Remote server requested unknown extra file: {logical_name!r}")`.
**Acceptance.** Compare archive members with the RPC manifest for a project containing ordinary sources, `.env.example`, local credentials, a file symlink and a directory junction leading outside the root. Verify excluded contents are never read or uploaded. Exercise both an unknown retry path and a manifest entry whose link target changes before retry. Explicit extra files must match the original extra-file map.

---

## Issue 5 — APS Credential Isolation, Keychain-First 3LO Cache, Explicit Cloud Sync, & OAuth `state`
* **Sources:** Codex Blocker #6; Claude 1.10, 2.15, 2.16, 2.17, 2.18, 2.20, 2.21, 2.23, 2.26, 2.28
* **Affected Files:**
  * [auth.py](packages/revit-da-runner/revit_da_runner/auth.py)
  * [oss.py](packages/revit-da-runner/revit_da_runner/oss.py)
  * [da.py](packages/revit-da-runner/revit_da_runner/da.py)
  * [acc.py](packages/revit-da-runner/revit_da_runner/acc.py)
  * [pipeline.py](packages/revit-da-runner/revit_da_runner/pipeline.py)
* **Exact Fix:**
  1. **App-scoped, keychain-first local 3LO token cache ([auth.py](packages/revit-da-runner/revit_da_runner/auth.py#L36-L285)):**
     * Key all local 3LO caches by `short_hash = sha256(client_id)[:12]` so multiple APS apps never collide.
     * Store **only the refresh token** in OS `keyring` (`service="revit-da-runner"`, `username=f"APS_3LO_REFRESH_{short_hash}"`), not the whole token response. Windows Credential Manager limits the size of one entry, and a full APS response containing a JWT access token may exceed it (to be confirmed on Windows; the limit and `keyring`'s handling of it were not tested). The short-lived access token and its expiry go in `<cache_root>/token_cache_{short_hash}.json` without the refresh token.
     * Fall back to the app-scoped file only when the keyring is unavailable, with owner-only permissions where supported and a notice naming the file. An old unscoped `token_cache.json` with unknown ownership requires fresh sign-in for the selected app. Never copy that credential into the new cache or the app’s OSS bucket.
  2. **Explicit cloud OSS token sharing ([auth.py](packages/revit-da-runner/revit_da_runner/auth.py#L287-L502), [pipeline.py](packages/revit-da-runner/revit_da_runner/pipeline.py#L460)):**
     * Add `sync_to_cloud=False` parameter to `get_3legged_token` and `refresh_3legged_token`.
     * Normal desktop runs (`is_headless == False` and `sync_to_cloud == False`) read/write **only** the local app-scoped cache and never upload refresh tokens to OSS.
     * `--sync-token` explicitly publishes a usable refresh token to the existing `omniscript-state-<short_hash>/token_cache.json`. Propagate storage failures and report success only after persistence succeeds. An access-token-only `APS_THREE_LEGGED_TOKEN` can serve an ordinary run. For explicit sync, obtain a refresh-capable credential or exit with a clear error. Headless refreshes read and persist the rotated credential for the same app in that bucket.
  3. **OAuth `state` validation, HTML escaping, pre-check resilience, & least-privilege scopes ([auth.py](packages/revit-da-runner/revit_da_runner/auth.py#L204-L476)):**
     * Drop unused `bucket:delete` from 2-legged OAuth scope (`code:all data:write data:read bucket:create bucket:read`).
     * Generate `state = secrets.token_urlsafe(24)` in `get_3legged_token`, include it in `auth_params`, and reject callbacks where `qs.get("state") != [state]` with HTTP `400`.
     * Escape callback error text via `html.escape(...)` before rendering HTML.
     * Pass `timeout=10` and catch `urllib.error.URLError` as non-fatal on the `idp.auth.autodesk.com` redirect pre-check.
  4. **AppBundle and Activity deployment.** Preserve automatic provisioning on first use. Keep upgrades of an existing deployment explicit through `--update-bundle`. A client with a different local bundle must leave the active shared `prod` alias intact on an ordinary run. [DA infrastructure](packages/revit-da-runner/revit_da_runner/da.py)
     * **Detect a stale deployment without replacing it.** On every deploy (first use and `--update-bundle`), record the SHA-256 of the uploaded zip in the AppBundle version's description, e.g. `[bundle:<first 12 hex chars>]`. On an ordinary run, read the description of the version behind `prod` and compare it with the local zip. If they differ, or the deployed version has no marker, print one warning to `stderr` naming both hashes and the `--update-bundle` command, then continue with the deployed bundle. Without this, a client upgraded with `pip install -U` silently keeps running the old OmniScript, and the runner behaviour changed in Issue 7 (script exit handling, the `files` mapping, `result: null`) lives in the bundle. The marker must ship in 1.0 so that the first public deployment is identifiable by later versions. A failed description lookup is non-fatal and must not block the run.
  5. **Output files, bucket names and regions.** Preserve the CLI’s default download for a local-model run and the existing sync-mode default. Put implicitly named outputs and reports in a unique per-run directory under the existing download location and print the actual destination. Honor explicit `-o` paths and `--no-download`. Reject conflicting `-o` and `--no-download` arguments before submission. Preserve the programmatic `execute_pipeline` defaults and existing callers’ explicit paths. [Pipeline](packages/revit-da-runner/revit_da_runner/pipeline.py)
     * Retain the existing transient work bucket and persistent state bucket for 1.0. Defer additional ACC region mappings until their values and behavior are verified with the provider. Distinguish the model’s hosting region from the runner’s configured US processing endpoint in the DA README.
     * Replace private project references in public docstrings with “serverless hosts”. Document the Revit 2026 engine, model upgrades when saving older inputs, the local credential location, and explicit cloud sharing.

**Acceptance.** Test two client IDs, an unscoped legacy credential, working and unavailable keyrings, and a mismatched OAuth callback state. Test escaped callback errors. Verify ordinary desktop login stays local, failed cloud writes return an error, an access-token-only override cannot yield false sync success, and a headless run can persist and reuse a rotated credential after explicit sync. Test first deployment, ordinary runs by clients with different bundles, and an explicit upgrade. Verify that a deploy writes the bundle hash marker, that an ordinary run with a matching zip prints no warning, that a differing zip or a marker-less deployment prints the warning and leaves `prod` untouched, and that a failed description lookup does not abort the run. Run two local-model jobs with default settings and verify distinct model and report paths, plus explicit output and download suppression.

---

## Issue 6 — Third-Party Notices in `OmniScript` AppBundle & `revit-da-runner` Wheel
* **Sources:** Codex Blocker #7; Claude 1.1 (part 2); Claude 1.8 (`VendorId`)
* **Affected Files:**
  * `packages/revit-da-runner/THIRD_PARTY_NOTICES.md` *(new)*
  * [packages/revit-da-runner/pyproject.toml](packages/revit-da-runner/pyproject.toml#L12)
  * [build-bundle.ps1](packages/revit-da-runner/dotnet/OmniScript/build-bundle.ps1#L35)
  * [NuGet package used by the release](https://www.nuget.org/packages/Autodesk.Forge.DesignAutomation.Revit/2026.0.0)
* **Exact Fix:**
  1. Add `packages/revit-da-runner/THIRD_PARTY_NOTICES.md` containing copyright and full license notices for all redistributed components inside `OmniScript.bundle.zip`:
     * CPython 3.12.9 embeddable runtime (Python Software Foundation License v2; also at `Contents/python/LICENSE.txt`)
     * Python.NET (`Python.Runtime.dll` 3.1.0 — MIT License)
     * Json.NET (`Newtonsoft.Json.dll` 13.0.3 — MIT License)
     * .NET Runtime Libraries (`System.Reflection.Metadata.dll`, `System.Collections.Immutable.dll` — MIT License)
     * Autodesk Design Automation Bridge (`Autodesk.Forge.DesignAutomation.Revit` 2026.0.0). Its packaged `LICENSE.txt` contains Autodesk’s “AMENDMENT TO TERMS OF SERVICE” and “ABOUT BOX” text. Review those terms for redistribution in the wheel, document the basis for distribution and carry the applicable notices from that package into the release.
     * Inventory the binaries in the final ZIP and match each version with the license and attribution shipped in its source package. Preserve the embedded CPython `Contents/python/LICENSE.txt`.
  2. Update `packages/revit-da-runner/pyproject.toml` to `license-files = ["LICENSE", "THIRD_PARTY_NOTICES.md"]`.
  3. Update `build-bundle.ps1` to copy `THIRD_PARTY_NOTICES.md` into `OmniScript.bundle/THIRD_PARTY_NOTICES.md` (and verify the CPython zip download SHA-256 checksum).
  4. Defer the unrelated add-in vendor ID change.

**Acceptance.** Inspect the DA source distribution, the wheel’s `.dist-info/licenses/` directory, and `OmniScript.bundle/THIRD_PARTY_NOTICES.md` inside the installed wheel. Verify the files contain the notices for the actual shipped versions, including the Autodesk bridge, and confirm the embedded CPython license is present.

---

## Issue 7 — Public Interfaces, `SPEC.md` Parity, & Runner Edge Cases
* **Sources:** Codex Public Interfaces #1 & #2; Claude 1.9, 2.2, 2.6, 2.7, 2.8, 2.9, 2.10, 2.30–2.34, Severity 3
* **Affected Files:**
  * [packaging.py](packages/revit-wire/revit_wire/packaging.py#L219-L244) & [packaging.py](packages/revit-wire/revit_wire/packaging.py#L415-L423) & [packaging.py](packages/revit-wire/revit_wire/packaging.py#L1022-L1030)
  * [ExternalApplication.cs](packages/revit-da-runner/dotnet/OmniScript/ExternalApplication.cs#L244) & [Python.cs](packages/revit-da-runner/dotnet/OmniScript/Python.cs#L16-L148)
  * [server.py](packages/revit-rpc/revit_rpc/server.py#L204-L216), [client.py](packages/revit-rpc/revit_rpc/client.py), [cli.py](packages/revit-rpc/revit_rpc/cli.py), [revit_rpc/__init__.py](packages/revit-rpc/revit_rpc/__init__.py)
  * [SPEC.md](SPEC.md)
* **Exact Fix:**
  1. Parse comma shorthand at the CLI boundary for a value consisting entirely of bare package names, such as `--deps openpyxl,pillow`. Accept repeated flags for full requirement specs. Preserve each dependency string from project metadata, requirements files, and list-valued API input as a single requirement, including extras, version ranges, quoted markers, and direct URLs containing commas. Preserve existing bare-name shorthand for string-valued API inputs that already accept it.
  2. Make `run_module("pytest")` run the named module. Keep the tested legacy behavior for explicit package paths such as `run_module("./my_pkg")` and absolute directory paths. Treat bare dotted names as modules, independent of the current directory. Document `run(path)` as the preferred entry point for new path-based calls. [Existing package-directory regression](packages/revit-rpc/tests/rpc_module_exec_test.py)
  3. **Fix `/exec` stale `result` ([server.py](packages/revit-rpc/revit_rpc/server.py#L215)):** Call `_interactive_namespace.pop("result", None)` immediately before `exec(compiled, _interactive_namespace)` in `_run_code`.
  4. **Fix `dependencies.zip` leaking into `files` ([ExternalApplication.cs](packages/revit-da-runner/dotnet/OmniScript/ExternalApplication.cs#L244)):** Still download `dependencies.zip` to `workingDir`, but do not insert `"dependencies.zip"` into the `result` dictionary passed to `Python.ExecuteScript` (`builtins.files`).
  5. **Fix `SystemExit(0)`, inline expressions, and `"result": null` in `OmniScript` ([Python.cs](packages/revit-da-runner/dotnet/OmniScript/Python.cs#L16-L148), [packaging.py](packages/revit-wire/revit_wire/packaging.py#L1022-L1030)):**
     * Remove `NullValueHandling = NullValueHandling.Ignore` from `ScriptExecutionResult.Result` so `"result": null` is always serialized on success (`SPEC.md` §6.2).
     * Add `except SystemExit as exc:` ahead of `except BaseException as exc:` in `RunnerBootstrapCode`: treat `exc.code in (None, 0)` as clean `status: "success"` (so `sys.exit(0)` and `argparse --help` succeed identically to `revit-rpc`), and format non-zero `SystemExit` as `status: "error"`.
     * Resolve existing paths and GitHub targets first. A single-line input ending in `.py` that does not exist is always a missing-file error and is never tried as inline code: `missing.py` and `scripts/count_walls.py` are both valid Python expressions, so a mistyped path would otherwise be uploaded and fail inside a paid WorkItem with a `NameError`. Keep the existing `.py` check in `resolve_da_script` ahead of any inline parsing. Only the "contains a slash" rule is relaxed: for inputs without a `.py` suffix, recognize valid inline Python such as `21 / 2` before using a slash as evidence of a missing path, and keep the file error for inputs that do not parse as Python, such as `./missing_dir`. Evaluate inline expressions and return their values, with statement inputs retaining their existing behavior.
  6. **Client & host polish (`revit-rpc` & `revit-wire`):**
     * Align `DEFAULT_DISCOVERY_COUNT = 10` in `client.py` and `cli.py` `status` (matching the server's 10-port auto-increment range).
     * Add `remote=None` parameter to `exec_code` and pass `remote=opts["remote"]` from `cli.py` so `-c` over SSH with `--remote` does not send client `site-packages` paths.
     * Keep `HOST` and `PORT` importable as defaults and remove them from `__all__` and the documented configuration API. Document configuration through `configure()`, environment variables and `config.json`. Install the exception hook from the CLI entry point so importing the library preserves the host application's `sys.excepthook`. Remove the unused `purge_user_modules` import and check the existing keyring services in the proposed order (`revire`, `revit-rpc`, `revit-da-runner`) for `GITHUB_TOKEN`.
  7. Update the [runtime contract](SPEC.md). Desktop `-m` selects a module and DA `-m` selects the model. Record the DA CPython 3.12 runtime, desktop host runtime discovery, transaction-group cleanup outcomes from Issue 1, and successful exit handling for scripts.

**Acceptance.** Exercise named modules and explicit directory paths through the exported API. Through the public CLI target parsers and execution paths, verify `21 / 2` returns `10.5`, missing script paths still fail clearly before anything is uploaded (including `missing.py` and `scripts/count_walls.py`, which parse as Python, and `./missing_dir`, which does not), and the agreed success/error envelopes for script exits, `argparse --help`, and `result = None`. Test bare comma shorthand plus full requirements with extras, ranges, quoted markers and direct URLs. Cover stale RPC results, internal dependency files, and preservation of an existing exception hook on library import.

---

## Issue 8 — CI/Publish Hardening, Documentation Accuracy, & Test Hermeticity
* **Sources:** Codex Blocker #1 & Publishing #3; Claude 1.3, 1.4, 1.6, 1.11, 2.37, 2.38, Severity 3
* **Affected Files:**
  * [publish.yml](.github/workflows/publish.yml) & [ci.yml](.github/workflows/ci.yml)
  * [README.md](README.md), [packages/revit-rpc/README.md](packages/revit-rpc/README.md), [skills/revit-rpc/SKILL.md](skills/revit-rpc/SKILL.md), [docs/github-get-execution.md](docs/github-get-execution.md), `CHANGELOG.md` *(new)*
  * [rpc_module_exec_test.py](packages/revit-rpc/tests/rpc_module_exec_test.py), [test_revit_wire.py](packages/revit-wire/tests/test_revit_wire.py)
* **Exact Fix:**
  1. **Gate PyPI upload on release tag ([publish.yml](.github/workflows/publish.yml#L72)):** Add `if: github.event_name == 'release'` to the `publish-pypi` job so manual `workflow_dispatch` runs execute `build-and-test` (`build-bundle.ps1` + `pytest` + `python -m build` + `twine check --strict`) as a safe dry-run without uploading untagged commits to PyPI.
  2. Apply the repository plan’s Python 3.10 minimum consistently to the root and all three package manifests, classifiers, and README support claims. Document the change from the current 3.8/3.9 floors. Test Windows and Linux at Python 3.10 and 3.12, including clean installation of the built wheels on the declared minimum. Assert the DA notices in the distribution checks.
  2a. **Trusted Publishing prerequisite (manual, on pypi.org):** before the first release, register a pending trusted publisher for each of `revit-wire`, `revit-rpc` and `revit-da-runner` (owner `fireschnupfen`, repo `revire`, workflow `publish.yml`). Without this the `publish-pypi` job fails at upload. Do a `workflow_dispatch` dry run (item 1) first.
  3. **Accurate `RevitPythonServer` & `revit-rpc` docs:**
     * Make the versioned native MSI the primary setup in the root and RPC READMEs. Document installation of `revit-rpc` into the base x64 Python resolved on Revit’s PATH. Include a `status` check, reading the document title, and the default rollback safeguard. Retain pyRevit as an alternative with a CPython startup script. Document the RPC environment, API and safeguard in the skill as applicable, add the bash SSH-tunnel example, and remove the GitHub metadata note-to-self.
     * Add a `> [!NOTE] Design Proposal / RFC (Not implemented in v1.0)` banner at the top of [docs/github-get-execution.md](docs/github-get-execution.md).
     * Add `CHANGELOG.md` summarizing the `1.0.0` initial public release.
  4. **Hermetic tests:**
     * Isolate `REVIT_RPC_CONFIG_PATH` to a temp path and bind a dynamically probed free port in [rpc_module_exec_test.py](packages/revit-rpc/tests/rpc_module_exec_test.py#L16-L33) so developer-machine `config.json` files or occupied port `9198` never affect tests.
     * Mock `keyring` in `test_github_token_fallback_to_gh_cli` ([test_revit_wire.py](packages/revit-wire/tests/test_revit_wire.py#L180-L195)), and remove dead/unused lines in test files.
* **Verification Condition:** Full offline test suite passes with a pre-populated dummy user `config.json` and mocked keychain; `OmniScript.bundle.zip` rebuilds cleanly; all 6 sdist/wheel artifacts pass `twine check --strict`.

---

## Native MSI for the paired release

The native add-in ships from `fireschnupfen/RevitPythonServer` as the primary desktop installation. The current WiX fragment contains five components for the removed `pythonserver.json`. Remove those components and their feature references. Update the add-in README to match the resolver’s use of `python` on the Revit process’s PATH and its base installation’s site-packages. Replace legacy decorator examples with the 1.0 RPC API and link to revire. [Installer manifest](https://github.com/fireschnupfen/RevitPythonServer/blob/master/installer/RevitVersionFragment.wxi) · [Python resolver](https://github.com/fireschnupfen/RevitPythonServer/blob/master/PythonPathResolver.cs)

## Release sign-off

The earlier 55 passing tests and six successful distribution checks are the audit baseline. Record the candidate commit for each repository, the artifacts tested and the result of each check before tagging. The Python conformance harness exercises extracted bootstrap code with a mock document. Real transaction and persistence behavior requires a desktop and an APS run. [Conformance harness](conformance/test_conformance.py)

1. **Build and install the candidates.** Include the four project license files in the revire release commit. From clean checkouts, build the native MSI, rebuild OmniScript with PowerShell 7, and build all three sdists and wheels. Run the offline suite and `twine check --strict`, install the three wheels in a fresh Python 3.10 environment, run `pip check` and both CLI version commands, and inspect the nested bundle and notices. Confirm the manual workflow stops after building, and verify all three PyPI Trusted Publisher registrations against the exact release workflow.
2. **Follow the desktop quick start on a clean Revit workstation.** Install the candidate RPC wheel into the base x64 Python that Revit resolves, install the candidate MSI, and open a disposable model. `revit-rpc status` must find the instance and `revit-rpc -c "doc.Title"` must return that model’s title. Confirm a successful edit persists with the safeguard off and rolls back with it on. For both settings, verify the actual model after a committed edit followed by an exception and after an invalid result. An open transaction must produce an error recording whether rollback was confirmed.
3. **Exercise the DA candidate.** Explicitly deploy the matching bundle with `--update-bundle` to the test APS app. An ordinary run from a client with a different ZIP must preserve that deployment and print the stale-bundle warning. Run a successful edit against a disposable local Revit 2026 model and reopen the default downloaded output to verify the change. Exercise `-s "doc.Title"`, clean script exit and the user-visible `files` mapping. On a disposable ACC model, verify the failing-script, invalid-result and open-transaction cases skip model save and sync and report the actual cleanup outcome. Confirm desktop sign-in uses the Windows keyring and explicit token sharing supports a subsequent headless run.
4. **Publish from the verified commits.** Coordinate the two versioned GitHub releases and make the MSI available from the native quick start. Use the version-checked release workflow to publish the three Python packages. Verify the public installer link and the three PyPI versions after publication.

## Sequencing

Land the runner fixes and the native installer fix in reviewable commits. Complete the credential, transaction, staging and replay tests before the live checks. Finish the release documentation, notices and CI against the candidate commits. Bucket renaming, additional ACC regions, automatic AppBundle replacement (the stale-bundle warning in Issue 5.4 is in scope; replacing the deployment automatically is not) and vendor-ID changes are follow-up work. An outstanding live check or unresolved credential or model-integrity issue keeps the release open.
