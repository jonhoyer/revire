# `revit-wire`

Shared zero-dependency runtime contract ([`SPEC.md`](https://github.com/fireschnupfen/revire/blob/HEAD/SPEC.md)), `RemoteRevitError`, result envelope validation, GitHub & package target resolution, content-addressed SHA-256 manifest hashing, and ABI-targeted wheelhouse builder for [`revit-rpc`](https://pypi.org/project/revit-rpc/) and [`revit-da-runner`](https://pypi.org/project/revit-da-runner/).

Part of the **[`revire`](https://github.com/fireschnupfen/revire)** monorepo.

## Installation

```bash
pip install revit-wire
```

*(Requires **Python >= 3.10**. Installed automatically when you install `revit-rpc` or `revit-da-runner`.)*

## Design Goals

* **Zero third-party dependencies (`requires-python >= 3.10`):** Loads cleanly inside Autodesk Revit's CPython runtime as well as external CLI and serverless environments.
* **Canonical Runtime Contract:** Provides `RemoteRevitError`, `validate_json_result`, `make_success_response`, and `make_error_response` enforcing the [`SPEC.md`](https://github.com/fireschnupfen/revire/blob/HEAD/SPEC.md) contract across live desktop Revit and APS Design Automation.
* **Unified Target & Dependency Packaging:** Resolves `.py` scripts, `__main__.py` packages, `src/` layouts, and GitHub URLs (cached by commit SHA), and builds ABI-targeted wheelhouses via `uv` or `pip`.

## Automatic Project Packaging Exclusions

When `compute_project_manifest` or `zip_project_directory` packages a project folder for remote `revit-rpc` staging or APS Design Automation, `revit-wire` automatically excludes:
* **Build, environment, and model artifacts:** `.git/`, `__pycache__/`, `.venv/`, `venv/`, `env/`, `node_modules/`, `bin/`, `obj/`, `build/`, `dist/`, `.revit-rpc/`, `.revit-wire/`, `*.pyc`, `*.pyo`, `*.pyd`, `*.rvt`, `*.rfa`, `*.rte`.
* **Credential directories & secret files (with a `stderr` notice when encountered):** `.aws/`, `.ssh/`, `.gnupg/`, `.azure/`, `.kube/`, `.docker/`, `.env`, `.env.*` *(except `.env.example`, `.env.sample`, `.env.template`)*, `credentials.json`, `local.settings.json`, `*.local.json`, `token_cache*.json`, `.entra_token_cache.json`, `.pypirc`, `.npmrc`, `.netrc`, `id_rsa`, `id_ed25519`, `id_ecdsa`, `id_dsa`, `*.pem`, `*.key`, `*.pfx`, `*.p12`, `*.kdbx`.
* **External symlinks & junctions:** Any symbolic link or Windows directory junction whose real target resolves outside the project root is skipped and never read.

> **Security Note:** This exclusion filter is a **best-effort deny-list, not a guarantee**. Never store credentials or sensitive keys under non-standard filenames inside project directories that are staged remotely or uploaded to cloud Design Automation.
