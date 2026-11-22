# `revit-wire`

Shared zero-dependency runtime contract ([`SPEC.md`](https://github.com/fireschnupfen/revire/blob/HEAD/SPEC.md)), `RemoteRevitError`, result envelope validation, GitHub & package target resolution, content-addressed SHA-256 manifest hashing, and ABI-targeted wheelhouse builder for [`revit-rpc`](https://pypi.org/project/revit-rpc/) and [`revit-da-runner`](https://pypi.org/project/revit-da-runner/).

Part of the **[`revire`](https://github.com/fireschnupfen/revire)** monorepo.

## Installation

```bash
pip install revit-wire
```

*(Installed automatically when you install `revit-rpc` or `revit-da-runner`.)*

## Design Goals

* **Zero third-party dependencies (`requires-python >= 3.8`):** Loads cleanly inside Autodesk Revit's embedded CPython runtime as well as external CLI and serverless environments.
* **Canonical Runtime Contract:** Provides `RemoteRevitError`, `validate_json_result`, `make_success_response`, and `make_error_response` enforcing the [`SPEC.md`](https://github.com/fireschnupfen/revire/blob/HEAD/SPEC.md) contract across live desktop Revit and APS Design Automation.
* **Unified Target & Dependency Packaging:** Resolves `.py` scripts, `__main__.py` packages, `src/` layouts, and GitHub URLs (cached by commit SHA), and builds ABI-targeted wheelhouses via `uv` or `pip`.
