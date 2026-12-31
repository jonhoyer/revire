# `revit-wire`

Shared zero-dependency runtime contract ([`SPEC.md`](https://github.com/jonhoyer/revire/blob/HEAD/SPEC.md)), `RemoteRevitError` hierarchy, result envelope validation, GitHub & Forgejo/Gitea target resolution, content-addressed SHA-256 manifest hashing, pure-stdlib `ES256` (NIST P-256) bundle signing, and ABI-targeted wheelhouse builder for [`revit-rpc`](https://pypi.org/project/revit-rpc/) and [`revit-da-runner`](https://pypi.org/project/revit-da-runner/).

Part of the **[`revire`](https://github.com/jonhoyer/revire)** monorepo.

## Installation

```bash
pip install revit-wire
```

*(Requires **Python >= 3.10**. Installed automatically when you install `revit-rpc` or `revit-da-runner`.)*

## Design Goals

* **Zero third-party dependencies (`requires-python >= 3.10`):** Loads cleanly inside Autodesk Revit's embedded CPython runtime as well as external CLI, Hub, and serverless environments.
* **Canonical Runtime Contract:** Provides `RemoteRevitError` (and typed subclasses `RevitUIBusyError`, `PolicyViolationError`, `SignatureVerificationError`, `SessionNotFoundError`, `AmbiguousSessionError`), `validate_json_result`, `make_success_response`, and `make_error_response`.
* **Unified Target, Lockfile & Cryptographic Bundle Packaging:** Resolves `.py` scripts, `__main__.py` packages, `src/` layouts, GitHub URLs, and self-hosted Forgejo/Gitea URLs (`REVIT_WIRE_FORGEJO_HOSTS` / `FORGEJO_TOKEN`); builds hash-locked ABI-targeted wheelhouses (`requirements.lock` `--require-hashes`, `deps_zip_sha256`); and signs/verifies project manifests + wheelhouses using deterministic NIST P-256 `ES256` (`revit_wire.signing`).

## Automatic Project Packaging Exclusions

When `compute_project_manifest` or `zip_project_directory` packages a project folder for remote `revit-rpc` staging or APS Design Automation, `revit-wire` automatically excludes:
* **Build, environment, signature, and model artifacts:** `.git/`, `__pycache__/`, `.venv/`, `venv/`, `env/`, `node_modules/`, `bin/`, `obj/`, `build/`, `dist/`, `.revit-rpc/`, `.revit-wire/`, `.revit-rpc.sig`, `*.pyc`, `*.pyo`, `*.pyd`, `*.rvt`, `*.rfa`, `*.rte`.
* **Credential directories & secret files (with a `stderr` notice when encountered):** `.aws/`, `.ssh/`, `.gnupg/`, `.azure/`, `.kube/`, `.docker/`, `.env`, `.env.*` *(except `.env.example`, `.env.sample`, `.env.template`)*, `credentials.json`, `local.settings.json`, `*.local.json`, `token_cache*.json`, `.entra_token_cache.json`, `.pypirc`, `.npmrc`, `.netrc`, `id_rsa`, `id_ed25519`, `id_ecdsa`, `id_dsa`, `*.pem`, `*.key`, `*.pfx`, `*.p12`, `*.kdbx`.
* **External symlinks & junctions:** Any symbolic link or Windows directory junction whose real target resolves outside the project root is skipped and never read.

> **Security Note:** This exclusion filter is a **best-effort deny-list, not a guarantee**. Never store credentials or sensitive keys under non-standard filenames inside project directories that are staged remotely or uploaded to cloud Design Automation.
