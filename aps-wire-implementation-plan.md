# Extract `aps-wire` Package & Publish `v1.1.0` Monorepo Release

Extract the general-purpose Autodesk Platform Services (APS) authentication, HTTP retry transport, Object Storage Service (OSS), and ACC/Forma URL helpers out of `revit-da-runner` into a dedicated, zero-bundle Python package (**`aps-wire`**) inside the `revire` monorepo, and publish **`v1.1.0`** of all four packages to PyPI.

> [!IMPORTANT]
> **Why `v1.1.0`?** Version `1.0.0` of `revit-wire`, `revit-rpc`, and `revit-da-runner` is already live on PyPI (and PyPI versions are immutable). Bumping the monorepo to **`1.1.0`** cleanly ships the new `aps-wire` package alongside the `revit-da-runner` fixes (`optional: True` output handling, main-thread leaked-transaction unwind in `OmniScript`, clean report tails) under one consistent release tag (`v1.1.0`).

---

## Target Monorepo Architecture

```mermaid
flowchart TD
    subgraph Monorepo["jonhoyer/revire (v1.1.0)"]
        RW["revit-wire (~21 KB)<br/>SPEC.md runtime contract & packaging<br/>deps: none"]
        AW["aps-wire (~20 KB)<br/>APS OAuth (2LO/3LO keyring), aps_request, OSS, ACC URLs<br/>deps: keyring"]
        RR["revit-rpc (~38 KB)<br/>Live Desktop Revit RPC client/server<br/>deps: revit-wire"]
        DA["revit-da-runner (~12.2 MB)<br/>Revit Design Automation + OmniScript.bundle.zip<br/>deps: revit-wire, aps-wire"]
    end

    FA["Standalone ACC / Forma Scripts<br/>(Issues, Correspondences, RFIs, Model Derivative)"]

    RW --> RR
    RW --> DA
    AW --> DA
    AW --> FA
```

---

## User Review Required

1. **Package Name Confirmation:** This plan uses **`aps-wire`** (`import aps_wire`, verified **available** on PyPI) to match `revit-wire` and reflect that APS powers ACC, Forma, Docs, OSS, and Model Derivative. Let me know if you prefer `forma-wire` or `aps-client` instead.
2. **Default OAuth Scopes in `aps-wire`:**
   - **`aps-wire` defaults (ACC / Forma safe — no `code:all`):**
     - 3-legged (`auth="3lo"`): `"data:read data:write"` (configurable via `scopes=...`)
     - 2-legged (`auth="2lo"`): `"data:read data:write bucket:create bucket:read"`
   - **`revit-da-runner` overrides:** Explicitly passes `"code:all ..."` when calling `aps_wire` for Design Automation so pure ACC/Forma apps without Design Automation enabled never hit `invalid_scope`.
   - *Note:* If a cached 3LO refresh token was minted with different scopes, `aps-wire` only prompts a one-time browser re-login when wider scopes not already granted are requested.

---

## Proposed Code Changes

### 1. New Package: `packages/aps-wire`

Create a standalone, pure-Python package (`requires-python = ">=3.10"`, `dependencies = ["keyring>=24.0.0"]`):

- **`packages/aps-wire/pyproject.toml`, `README.md`, `LICENSE`**
  - Entry point CLI: `aps-wire = "aps_wire.cli:cli_main"` (`aps-wire --configure`, `aps-wire --login`, `aps-wire --sync-token`, `aps-wire --version`).
- **`packages/aps-wire/aps_wire/auth.py`** *(extracted & cleaned up from `revit_da_runner/auth.py`)*
  - **Keychain migration without friction:** Primary `KEYRING_SERVICE = "aps-wire"`, with transparent fallback read from `"revit-da-runner"` so existing local credentials and refresh tokens continue working without re-running `--configure`.
  - **Quiet library calls + 2LO in-memory caching:** Removes numbered CLI `print("1. Authenticating...")` noise from library functions and caches 2-legged access tokens in memory per `(client_id, scopes)` until 60s before `expires_in`.
  - **Configurable `scopes`:** Adds `scopes` parameter to `get_access_token(...)` and `get_3legged_token(...)` (defaulting to ACC/Forma-safe scopes without `code:all`).
  - **One-call `aps_request(...)` & `get_aps_headers(...)`:**
    ```python
    from aps_wire import aps_request, parse_acc_url

    proj = parse_acc_url("https://acc.autodesk.eu/docs/files/projects/...")
    status, issue = aps_request(
        "POST",
        f"/construction/issues/v1/projects/{proj['project_id']}/issues",
        json_body={
            "title": "Duct clearance clash on Level 2",
            "issueSubtypeId": subtype_id,
            "status": "open",
            "published": True,
        },
    )
    ```
    - Accepts full URLs or relative APS paths (`/construction/...` → prepends `https://developer.api.autodesk.com`), optional `params={...}` query dict, `json_body={...}`, `headers={...}`, and `auth="3lo"` (default) or `"2lo"`.
    - Automatically refreshes and retries once if a cached token returns `401 Unauthorized`.
- **`packages/aps-wire/aps_wire/oss.py`** *(extracted from `revit_da_runner/oss.py`)*
  - Pure-stdlib SHA-256 + OSS bucket/object helpers (`ensure_bucket`, `ensure_state_bucket`, `get_signed_s3_download_url`, `upload_bytes_to_oss`, `upload_to_oss`, `download_bytes_from_oss`, `download_from_oss`, `ensure_oss_file_cached`, `ensure_oss_script_cached`, `parse_oss_urn`) with **no** `revit-wire` dependency.
- **`packages/aps-wire/aps_wire/acc.py`**
  - `parse_acc_url(url_or_id)` → returns `{"project_id": "<bare-uuid>", "b_project_id": "b.<uuid>", "region": "US" | "EMEA", "entity_urn": str | None}`.
  - `fetch_dm_version_data(...)` and `resolve_acc_download_url(...)` for resolving Autodesk Docs / Forma files to signed download URLs.
- **`packages/aps-wire/tests/test_aps_wire.py`**
  - Offline unit tests covering credential resolution + `"revit-da-runner"` keyring fallback, 2LO token caching, 3LO app-scoped keyring isolation & OAuth state validation, `aps_request` relative URL / `params` / `401` auto-refresh / `429` retry backoff, `parse_acc_url` (`b.` stripping + EU/US detection), and OSS content-addressed caching.

---

### 2. Refactor `packages/revit-da-runner` to Consume `aps-wire`

- **[packages/revit-da-runner/pyproject.toml](file:///c:/Users/hoyer/source/revire/packages/revit-da-runner/pyproject.toml)**
  - Bump `version = "1.1.0"`.
  - Update `dependencies` to `["revit-wire>=1.1.0,<2.0.0", "aps-wire>=1.1.0,<2.0.0"]`.
- **`revit_da_runner/auth.py` & `revit_da_runner/oss.py`**
  - Replace duplicated auth/OSS internals with thin wrappers/re-exports around `aps_wire`, passing DA-specific scopes (`code:all ...`) for Design Automation calls and keeping DA-only wheelhouse staging (`ensure_dependencies_layer`, which targets CPython 3.12 `win_amd64` via `revit_wire`) in `revit_da_runner/oss.py`.
- **[packages/revit-da-runner/revit_da_runner/__init__.py](file:///c:/Users/hoyer/source/revire/packages/revit-da-runner/revit_da_runner/__init__.py)**
  - Bump `__version__ = "1.1.0"` and re-export `aps_request` / `get_aps_headers` alongside existing symbols so backward compatibility is preserved.

---

### 3. Monorepo Workspace, Version Bumps & CI/CD Workflows

- **Root [pyproject.toml](file:///c:/Users/hoyer/source/revire/pyproject.toml)**
  - Bump `version = "1.1.0"`.
  - Register `"packages/aps-wire"` in `[tool.uv.workspace].members`, `[tool.uv.sources]`, and `"packages/aps-wire/tests"` in `[tool.pytest.ini_options].testpaths`.
- **`packages/revit-wire` & `packages/revit-rpc`**
  - Bump `version` / `__version__` to `"1.1.0"` (and `revit-rpc` dependency floor to `"revit-wire>=1.1.0,<2.0.0"`).
- **[CHANGELOG.md](file:///c:/Users/hoyer/source/revire/CHANGELOG.md) & [README.md](file:///c:/Users/hoyer/source/revire/README.md)**
  - Document the `1.1.0` release: new `aps-wire` package (`aps_request`, ACC/Forma helpers) + `revit-da-runner` fixes (`optional: True` output handling, main-thread leaked-transaction rollback, clean report tails).
- **[.github/workflows/ci.yml](file:///c:/Users/hoyer/source/revire/.github/workflows/ci.yml)**
  - Add `-e packages/aps-wire` to `test-python`.
  - Build & `twine check --strict` `packages/aps-wire` in `build-and-verify-packages`.
  - Replace hardcoded `==1.0.0` pins on lines 101–102 with installing the built `dist/*/*.whl` files directly so future version bumps never require editing `ci.yml`.
- **[.github/workflows/publish.yml](file:///c:/Users/hoyer/source/revire/.github/workflows/publish.yml)**
  - Include `'aps-wire'` in the release-tag version assertion, editable test install, `python -m build`, and `twine check --strict`.
  - Add **`publish-aps-wire`** job (`environment: pypi-aps-wire`, `needs: build-and-test`), and make `publish-revit-da-runner` depend on `needs: [publish-revit-rpc, publish-aps-wire]` so both `revit-wire` and `aps-wire` are live on PyPI before `revit-da-runner` is published.

---

## Step-by-Step PyPI & GitHub Release Plan (`v1.1.0`)

### Phase A — Local Build & Verification
1. Rebuild `OmniScript.bundle.zip`:
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File .\packages\revit-da-runner\dotnet\OmniScript\build-bundle.ps1
   ```
2. Build all 4 packages (`aps-wire`, `revit-wire`, `revit-rpc`, `revit-da-runner`) and validate metadata:
   ```powershell
   Remove-Item -Recurse -Force .\dist -ErrorAction SilentlyContinue
   python -m build packages/aps-wire --outdir dist/aps-wire
   python -m build packages/revit-wire --outdir dist/revit-wire
   python -m build packages/revit-rpc --outdir dist/revit-rpc
   python -m build packages/revit-da-runner --outdir dist/revit-da-runner
   python -m twine check --strict dist/aps-wire/* dist/revit-wire/* dist/revit-rpc/* dist/revit-da-runner/*
   ```
3. Install all 4 local wheels and run offline + live test suites:
   ```powershell
   python -m pip install --force-reinstall (Get-ChildItem .\dist\*\*.whl | Select-Object -ExpandProperty FullName)
   python -m pip check
   python -m pytest -v
   ```

### Phase B — Register 1 New Pending Trusted Publisher on PyPI (`aps-wire`)
> [!NOTE]
> `revit-wire`, `revit-rpc`, and `revit-da-runner` **already** have active Trusted Publishers on PyPI from your `v1.0.0` release—you do **not** need to re-add those three! You only need to register the new 4th package (**`aps-wire`**).

1. Go to `https://pypi.org/manage/account/publishing/` → **Add a new pending publisher**:

   | Field | Value |
   | :--- | :--- |
   | **PyPI Project Name** | `aps-wire` |
   | **Publisher** | GitHub |
   | **Owner** | `jonhoyer` |
   | **Repository name** | `revire` |
   | **Workflow name** | `publish.yml` |
   | **Environment name** | `pypi-aps-wire` |

### Phase C — Push, Dry-Run, and Publish `v1.1.0`
1. Commit and push to `master` on `jonhoyer/revire`, and wait for the **CI** workflow (`ci.yml`) to turn green.
2. *(Optional dry-run)* Run **Actions → Publish Packages to PyPI → Run workflow** (`workflow_dispatch`) to verify `build-and-test` builds all 8 artifacts (4 wheels + 4 sdists) cleanly while skipping all `publish-*` jobs.
3. Go to `https://github.com/jonhoyer/revire/releases/new`:
   - **Tag:** `v1.1.0` (targeting `master`)
   - **Title:** `v1.1.0`
   - **Notes:** Paste the `## [1.1.0]` section from `CHANGELOG.md`
   - Click **Publish release**.
4. Watch **Publish Packages to PyPI** publish all 4 packages via OIDC:
   - `aps-wire` (`1.1.0` — new PyPI project created!)
   - `revit-wire` (`1.1.0` — updated!)
   - `revit-rpc` (`1.1.0` — updated!)
   - `revit-da-runner` (`1.1.0` — updated!)
5. *(Optional)* Smoke-test public installation in a temporary venv (`pip install aps-wire==1.1.0 revit-rpc==1.1.0 revit-da-runner==1.1.0`).
6. *(Optional)* Only rebuild/release `RevitPythonServer.msi` (`v1.1.0`) if you want the desktop MSI to bundle `revit-rpc==1.1.0` (no functional changes in `revit-rpc` itself are required for `aps-wire`).
