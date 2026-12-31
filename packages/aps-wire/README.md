# `aps-wire`

Lightweight, zero-bundle Autodesk Platform Services (APS) OAuth (2-legged & app-scoped 3-legged OS keychain), HTTP retry transport (`aps_request`), Object Storage Service (OSS), Model Derivative (`signedcookies` CloudFront downloads & regional URN helpers), and Autodesk Construction Cloud (ACC) / Autodesk Docs / Forma URL helpers (`Python >= 3.10`, single runtime dependency: `keyring`).

Part of the **[`revire`](https://github.com/jonhoyer/revire)** monorepo — powers standalone ACC / Forma / Model Derivative scripts as well as [`revit-da-runner`](https://pypi.org/project/revit-da-runner/).

## Features
* **One-call `aps_request(...)`:** Accepts relative APS paths (`/construction/issues/v1/...`) or full URLs, `params={...}`, `json_body={...}`, and `auth="3lo"` (default) or `auth="2lo"`, with automatic one-time token refresh on `401 Unauthorized` and idempotency-aware `429`/`5xx` exponential backoff (`Retry-After`).
* **OS Keychain Credentials & Zero-Friction Migration:**
  * Resolves `APS_CLIENT_ID` and `APS_CLIENT_SECRET` from explicit arguments, `os.environ` / `.env`, or the OS native keychain (`keyring` service `"aps-wire"`, with transparent fallback read from `"revit-da-runner"`).
  * App-scoped 3-legged OAuth stores long-lived refresh tokens exclusively in the OS keychain (`APS_3LO_REFRESH_<app_hash>`) and short-lived access tokens in `<cache_root>/token_cache_<app_hash>.json`.
  * 2-legged access tokens are cached in memory per `(client_id, scopes)` until 60 seconds before expiry.
* **ACC / Forma Safe Default Scopes:**
  * 3-legged (`auth="3lo"`): `"data:read data:write"` (no `code:all` required, so pure ACC/Forma apps without Design Automation enabled never hit `invalid_scope`).
  * 2-legged (`auth="2lo"`): `"data:read data:write bucket:create bucket:read"`.
  * Configurable per call via `scopes=...`; cached 3-legged tokens automatically preserve wider grants and only prompt a browser re-login when new wider scopes are requested.
* **ACC / BIM 360 / Forma, Model Derivative & OSS Helpers:**
  * `parse_acc_url(url_or_id)` extracts bare `project_id`, `b.`-prefixed `b_project_id`, `region` (`"US"` | `"EMEA"`), and `entity_urn`.
  * `fetch_dm_version_data(...)` and `resolve_acc_download_url(...)` resolve Autodesk Docs / Forma files to Data Management metadata and pre-signed S3 download URLs.
  * `encode_derivative_urn(...)`, `decode_derivative_urn(...)`, `get_derivative_base_path(...)`, and `download_derivative(...)` / `download_derivative_bytes(...)` handle Model Derivative unpadded Base64url URNs, `US`/`EMEA`/`AUS` regional routing, and CloudFront `signedcookies` downloads.
  * Pure-stdlib content-addressed SHA-256 OSS helpers (`ensure_bucket`, `upload_bytes_to_oss`, `download_bytes_from_oss`, `ensure_oss_file_cached`, `ensure_oss_script_cached`).

## Installation & One-Time Setup

```bash
pip install aps-wire

# Save APS_CLIENT_ID and APS_CLIENT_SECRET once in your OS keychain
aps-wire --configure

# Optional: pre-authenticate 3-legged OAuth in your browser
aps-wire --login

# Optional: push a 3-legged refresh token to your app's OSS state bucket for headless cloud hosts (OMNI_HEADLESS=1)
aps-wire --sync-token
```

## Quick Start

```python
from aps_wire import aps_request, parse_acc_url

proj = parse_acc_url("https://acc.autodesk.eu/docs/files/projects/12345678-1234-1234-1234-123456789abc?...")

# List ACC Issues (3-legged auth by default)
status, issues = aps_request(
    "GET",
    f"/construction/issues/v1/projects/{proj['project_id']}/issues",
    params={"filter[status]": "open", "limit": 20},
)

# Create an ACC Issue
status, created = aps_request(
    "POST",
    f"/construction/issues/v1/projects/{proj['project_id']}/issues",
    json_body={
        "title": "Duct clearance clash on Level 2",
        "issueSubtypeId": subtype_id,
        "status": "open",
        "published": True,
    },
)

# 2-legged APS request (e.g. OSS / Model Derivative)
status, buckets = aps_request("GET", "/oss/v2/buckets", auth="2lo")

# Model Derivative manifest + CloudFront `signedcookies` download (auto-routes US vs EMEA)
from aps_wire import download_derivative, encode_derivative_urn, get_derivative_base_path

urn = encode_derivative_urn("urn:adsk.wipemea:fs.file:vf.example?version=1")
_, manifest = aps_request("GET", f"{get_derivative_base_path(urn=urn)}/{urn}/manifest", auth="2lo")
download_derivative(urn, derivative_urn, "output.pdf", auth="2lo")
```
