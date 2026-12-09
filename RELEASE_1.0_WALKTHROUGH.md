# `revire` v1.0.0 — Live Sign-Off & PyPI Publishing Walkthrough

All code, security, packaging, licensing, and offline conformance items from the pre-release audit are implemented (`73/73` offline tests passing), and the live Revit + APS Design Automation verification checks are bundled as repeatable opt-in `pytest` suites (`pytest -m revit` and `pytest -m da`) so you can re-run them automatically before every future release.

1. [Companion `RevitPythonServer` MSI Release Prep](#1-companion-revitpythonserver-msi-release-prep)
2. [Build & Install Local Release-Candidate Wheels](#2-build--install-local-release-candidate-wheels)
3. [Run Live Desktop Revit Integration Suite (`pytest -m revit`)](#3-run-live-desktop-revit-integration-suite-pytest--m-revit)
4. [Run Live APS Design Automation Integration Suite (`pytest -m da`)](#4-run-live-aps-design-automation-integration-suite-pytest--m-da)
5. [Step-by-Step GitHub & PyPI Publishing Walkthrough (OIDC Trusted Publishing)](#5-step-by-step-github--pypi-publishing-walkthrough-oidc-trusted-publishing)

---

## 1. Companion `RevitPythonServer` MSI Release Prep

Implement [c:\Users\hoyer\source\RevitPythonServer\implementation_plan.md](file:///C:/Users/hoyer/source/RevitPythonServer/implementation_plan.md) in the companion `RevitPythonServer` repository, then build the local release-candidate MSI against your locally built `revire\dist` wheels (after Step 2 below):

```powershell
# Inside c:\Users\hoyer\source\RevitPythonServer:
.\installer\build-msi.ps1 -WheelSourceDir ..\revire\dist -RevitRpcVersion 1.0.0
```

Install `installer\dist\RevitPythonServer.msi` on your test Revit workstation (supports Revit 2022–2026 with bundled CPython 3.13.2 + `revit-rpc==1.0.0`).

---

## 2. Build & Install Local Release-Candidate Wheels

From `c:\Users\hoyer\source\revire` in **PowerShell 7 (`pwsh`)** (or Windows PowerShell):

```powershell
# 1. Rebuild OmniScript.bundle.zip (verifies C# Release build, CPython 3.12.9 SHA-256, and notices)
pwsh -NoProfile -ExecutionPolicy Bypass -File .\packages\revit-da-runner\dotnet\OmniScript\build-bundle.ps1

# 2. Run the offline test suite (automatically skips -m revit and -m da)
python -m pip install --upgrade pip build twine pytest
python -m pytest -v

# 3. Build all 3 sdists + 3 wheels into .\dist and validate PyPI metadata
Remove-Item -Recurse -Force .\dist -ErrorAction SilentlyContinue
python -m build packages/revit-wire --outdir dist/revit-wire
python -m build packages/revit-rpc --outdir dist/revit-rpc
python -m build packages/revit-da-runner --outdir dist/revit-da-runner
python -m twine check --strict dist/revit-wire/* dist/revit-rpc/* dist/revit-da-runner/*
```

Install the candidate wheels into the base x64 Python (`>= 3.10`) resolved on Revit's `PATH` (and/or your test `venv` with `pytest` installed):

```powershell
python -m pip install --force-reinstall --find-links dist/revit-wire --find-links dist/revit-rpc --find-links dist/revit-da-runner revit-wire==1.0.0 revit-rpc==1.0.0 revit-da-runner==1.0.0
python -m pip check
revit-rpc --version       # Expected: revit-rpc 1.0.0
revit-da-runner --version # Expected: revit-da-runner 1.0.0
```

---

## 3. Run Live Desktop Revit Integration Suite (`pytest -m revit`)

The automated suite in [packages/revit-rpc/tests/live_revit_test.py](packages/revit-rpc/tests/live_revit_test.py) creates its own disposable `.rvt` project files via `app.NewProjectDocument(...)`, exercises every `revit-rpc` feature and transaction-group rollback edge case, restores the host add-in's safeguard callback, and closes its temporary `.rvt` files on teardown.

1. Open **Autodesk Revit** (with `RevitPythonServer.msi` installed).
2. **Run the automated live Revit test suite:**
   ```powershell
   python -m pytest -m revit -v
   ```
   - [ ] **All 4 live test functions pass:**
     - `test_live_revit_discovery_inline_eval_stale_result_and_document_metadata`
     - `test_live_revit_safeguard_on_rolls_back_clean_commit`
     - `test_live_revit_safeguard_off_persists_clean_commit_and_rolls_back_failures`
     - `test_live_revit_package_extra_files_and_remote_staging`
3. **Quick one-time UI button check:** Click the physical **Safeguard** toggle button on the Revit ribbon once (OFF -> ON) and verify `revit-rpc -c "import revit_rpc.safeguard as s; s.is_enabled()"` prints `False` when toggled off and `True` when toggled back on.

*(Tip: If you have Revit 2026 open and want a tiny blank `.rvt` file for Section 4 below, generate one in 1 second with:)*
```powershell
revit-rpc -c "from Autodesk.Revit.DB import UnitSystem, SaveAsOptions; d = app.NewProjectDocument(UnitSystem.Metric); o = SaveAsOptions(); o.OverwriteExistingFile = True; d.SaveAs(r'$env:TEMP\Disposable_DA_2026.rvt', o); d.Close(False)"
```

---

## 4. Run Live APS Design Automation Integration Suite (`pytest -m da`)

The automated suite in [packages/revit-da-runner/tests/live_da_test.py](packages/revit-da-runner/tests/live_da_test.py) exercises explicit `--update-bundle` deployment (`[bundle:<sha12>]`), stale-bundle `stderr` warnings without overwriting `prod`, inline expression evaluation (`21 / 2`), local `.rvt` edits + per-run `<Downloads>/revit-da-<run_id>/` output folders + `files` mapping + `sys.exit(0)`, and save/sync suppression on exceptions, non-JSON results, and unclosed transactions.

1. **One-time credential setup** (if not already stored in Windows Credential Manager):
   ```powershell
   revit-da-runner --configure
   ```
   *(If also testing ACC Cloud Models, make sure your APS Traditional Web App has Callback URL `http://localhost:8080/` and complete one interactive login via `revit-da-runner --sync-token` so your 3-legged refresh token is cached in `keyring`.)*

2. **Point `REVIRE_TEST_LOCAL_RVT` (and optional `REVIRE_TEST_ACC_URL`) at disposable Revit 2026 test models and run `pytest -m da -v`:**
   ```powershell
   $env:REVIRE_TEST_LOCAL_RVT = "$env:TEMP\Disposable_DA_2026.rvt"
   # Optional — set to a disposable Revit 2026 ACC Cloud Model URL to also run the live ACC sync/headless test:
   # $env:REVIRE_TEST_ACC_URL = "https://acc.autodesk.com/docs/files/projects/<project-id>?entityId=..."

   python -m pytest -m da -v -s
   ```
   - [ ] **All live DA tests pass** (`6 passed` with `REVIRE_TEST_ACC_URL` set, or `5 passed, 1 skipped` for local `.rvt` only).

---

## 5. Step-by-Step GitHub & PyPI Publishing Walkthrough (OIDC Trusted Publishing)

`revire` uses **PyPI Trusted Publishing (OpenID Connect)** via [.github/workflows/publish.yml](.github/workflows/publish.yml) (`pypa/gh-action-pypi-publish@release/v1`). **No PyPI API tokens or GitHub Actions secrets are needed.**

### Step 1 — Register the 3 Pending Trusted Publishers on PyPI
Log in to [pypi.org](https://pypi.org/) -> **Account settings** -> **Publishing** (`https://pypi.org/manage/account/publishing/`).

Scroll to **"Add a new pending publisher"** and add **three separate entries** (one for each package) using these exact values:

| Field | Entry 1 | Entry 2 | Entry 3 |
| :--- | :--- | :--- | :--- |
| **PyPI Project Name** | `revit-wire` | `revit-rpc` | `revit-da-runner` |
| **Publisher** | GitHub | GitHub | GitHub |
| **Owner** | `fireschnupfen` | `fireschnupfen` | `fireschnupfen` |
| **Repository name** | `revire` | `revire` | `revire` |
| **Workflow name** | `publish.yml` | `publish.yml` | `publish.yml` |
| **Environment name** | *(leave blank)* | *(leave blank)* | *(leave blank)* |

> [!WARNING]
> Enter **only** `publish.yml` in **Workflow name** (do **not** include `.github/workflows/`), and leave **Environment name** empty so it matches `.github/workflows/publish.yml` exactly.

### Step 2 — Commit Final Changes & Push `revire`
1. Optionally move this walkthrough to `docs/release-walkthrough.md` (or remove it if you don't want it at the repo root).
2. Verify versions in `packages/revit-wire/pyproject.toml`, `packages/revit-rpc/pyproject.toml`, and `packages/revit-da-runner/pyproject.toml` are all `"1.0.0"`:
   ```powershell
   git status
   git add -A
   git commit -m "Add live Revit & DA pytest suites and finalize v1.0.0 release"
   git push origin master
   ```
3. Wait for the **CI** workflow (`.github/workflows/ci.yml`) on GitHub Actions to turn green across all Windows/Linux Python 3.10 & 3.12 jobs.

### Step 3 — Run the `publish.yml` Dry-Run (`workflow_dispatch`)
1. On GitHub (`fireschnupfen/revire`), open **Actions** -> **Publish Packages to PyPI** -> click **Run workflow** -> select branch `master` -> click **Run workflow**.
2. Confirm:
   - **`build-and-test` succeeds** (builds `OmniScript.bundle.zip`, runs offline `pytest`, builds all 6 distributions, runs `twine check --strict`, verifies third-party notices, and uploads the `pypi-distributions` artifact).
   - **`publish-pypi` is skipped** (`if: github.event_name == 'release'`), confirming manual dispatches never upload to PyPI.

### Step 4 — Switch `fireschnupfen/revire` to Public
1. Go to `https://github.com/fireschnupfen/revire/settings` -> **Danger Zone** -> **Change repository visibility** -> **Change to public**.
   *(Making the repository public before publishing ensures PyPI OIDC Trusted Publishing, Digital Attestations, and all `pyproject.toml` repository links resolve publicly.)*

### Step 5 — Create & Publish GitHub Release `v1.0.0` on `revire` (Triggers PyPI Upload)
1. Go to `https://github.com/fireschnupfen/revire/releases/new`.
2. Click **Choose a tag** -> type **`v1.0.0`** -> select **Create new tag: `v1.0.0` on publish** (targeting `master`).
   > [!IMPORTANT]
   > `publish.yml` asserts that `RELEASE_TAG.lstrip('v') == "1.0.0"` across all three `pyproject.toml` files. The tag **must** be `v1.0.0` (or `1.0.0`).
3. Set **Release title** to `v1.0.0` and paste the release notes from [CHANGELOG.md](CHANGELOG.md).
4. Click **Publish release** (not *Save draft*).
5. Open the **Actions** tab and watch **Publish Packages to PyPI** (`v1.0.0`):
   - `build-and-test` builds and validates all 6 artifacts.
   - `publish-pypi` exchanges the GitHub OIDC token with PyPI and publishes `revit-wire`, `revit-rpc`, and `revit-da-runner` in dependency order.

### Step 6 — Publish Companion `RevitPythonServer` `v1.0.0` Release (Bundles `revit-rpc==1.0.0` from PyPI)
1. Now that `revit-rpc==1.0.0` is live on PyPI, rename/push `fireschnupfen/RevitPythonServer` and switch its GitHub visibility to **Public**.
2. Run `release.yml` via **Run workflow** (`workflow_dispatch` dry-run) on `fireschnupfen/RevitPythonServer` to confirm it pulls `revit-rpc==1.0.0` from PyPI and builds `RevitPythonServer.msi`.
3. Create and publish GitHub Release **`v1.0.0`** on `fireschnupfen/RevitPythonServer` — `release.yml` automatically builds and attaches `RevitPythonServer.msi` (+ `RevitPythonServer.msi.sha256`), making `https://github.com/fireschnupfen/RevitPythonServer/releases` live.

### Step 7 — Post-Publish Smoke Verification from Live PyPI
Once `publish-pypi` turns green, verify public installation from PyPI in a brand-new temporary virtual environment (without `--find-links`):

```powershell
python -m venv "$env:TEMP\pypi-live-smoke"
& "$env:TEMP\pypi-live-smoke\Scripts\python.exe" -m pip install --upgrade pip
& "$env:TEMP\pypi-live-smoke\Scripts\python.exe" -m pip install revit-rpc==1.0.0 revit-da-runner==1.0.0
& "$env:TEMP\pypi-live-smoke\Scripts\python.exe" -m pip check
& "$env:TEMP\pypi-live-smoke\Scripts\revit-rpc.exe" --version
& "$env:TEMP\pypi-live-smoke\Scripts\revit-da-runner.exe" --version
Remove-Item -Recurse -Force "$env:TEMP\pypi-live-smoke"
```

Verify the three live PyPI project pages:
- https://pypi.org/project/revit-wire/1.0.0/
- https://pypi.org/project/revit-rpc/1.0.0/
- https://pypi.org/project/revit-da-runner/1.0.0/
