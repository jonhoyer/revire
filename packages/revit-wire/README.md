# `revit-wire`

Shared zero-dependency runtime contract ([`SPEC.md`](../../SPEC.md)), `RemoteRevitError`, result envelope validation, GitHub & package target resolution, content-addressed SHA-256 manifest hashing, and ABI-targeted wheelhouse builder for [`revit-rpc`](../revit-rpc) and [`revit-da-runner`](../revit-da-runner).

Designed with zero third-party dependencies (`requires-python >= 3.8`) so it loads cleanly inside Autodesk Revit's embedded CPython runtime as well as external client environments.

