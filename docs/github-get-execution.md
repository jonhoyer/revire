# Idea: GitHub-Backed `GET` Execution for `revit-rpc`

> [!NOTE]
> **Status: Design Proposal / RFC (Not implemented in v1.0).**
> `revit-rpc` v1.0 serves only `GET /info` over `GET` and does not implement `GET /run`, `allowed_github_orgs`, `allowed_github_repos`, or `get_confirm`. This document records a candidate design for future discussion.

## Context & Motivation

Teams collaborating across locations and organizations (e.g., via **Autodesk Construction Cloud (ACC) / Forma** and **Excel Web**) often want clickable links in shared documents that trigger actions in a user's local Revit session—for example, clicking a sheet row in an ACC Excel sheet list to open that `ViewSheet` in Revit.

Rather than:
- Hardcoding domain-specific endpoints (like `/open-sheet`) into `revit-rpc`,
- Maintaining custom Windows URI protocol handlers (`revit-sheet://...`), or
- Requiring every teammate to install and configure `pyRevit Routes` or project-specific add-ins,

we can keep `revit-rpc` as a **single, generic local runtime** that everyone installs once (e.g., via a standard install image) while hosting project/team workflows centrally on GitHub.

---

## Core Architecture (Separation of Concerns)

| Layer | Responsibility |
| :--- | :--- |
| **ACC / Excel Web** | Holds project data and clickable `http://127.0.0.1:9001/...` links referencing a GitHub repo + data arguments (e.g., sheet number). |
| **GitHub Organization** | Acts as both **code host** and **security/trust boundary**. Only authorized org members/maintainers can push or merge scripts. |
| **`revit-rpc` (Local)** | Generic RPC runtime. Enforces the local GitHub org/repo allowlist, fetches/caches the repo, executes it in Revit, and returns a browser-friendly response. |

---

## Proposed Design

### 1. Local Configuration (`config.json` / Install Image)
Users (or IT install images) configure which GitHub sources are trusted for `GET`-triggered execution:

```json
{
  "allowed_github_orgs": ["your-org"],
  "allowed_github_repos": ["your-org/revit-safe-actions"],
  "get_confirm": "prompt"
}
```

- `allowed_github_orgs` / `allowed_github_repos`: Allowlist checked before any repo is fetched or executed.
- `github_token` *(optional)*: Needed only if the org repos are private (public org repos require zero per-user auth).
- `get_confirm` *(optional)*:
  - `"prompt"` *(safer default)*: `GET` returns a small HTML confirmation page showing the repo, entry point, and arguments; clicking **Run** submits a `POST` to execute.
  - `"none"` *(for strictly harmless, idempotent repos)*: Executes immediately on `GET`.

### 2. Request Flow (`GET /github` or `GET /run`)
Example link in an ACC Excel cell:
```text
http://127.0.0.1:9001/run?repo=https://github.com/your-org/revit-actions&ref=v1.0.0&entry=open_sheet.py&sheet=A101
```

Server-side steps in `revit_rpc/server.py`:
1. **Parse query parameters**: Extract `repo` (and optional `ref`, `entry`, `args`).
2. **Validate trust boundary**: Parse with `parse_github_url` (`revit_rpc.deps`) and verify `owner` is in `allowed_github_orgs` (or `owner/repo` is in `allowed_github_repos`). Return `403 Forbidden` otherwise.
3. **Confirm (if configured)**: If `get_confirm == "prompt"`, render an HTML confirmation form that `POST`s to execute.
4. **Fetch & cache**: Move/reuse the `fetch_and_cache_github_repo` flow (currently driven by `revit_rpc/client.py`) so `server.py` can resolve and cache the repo directly.
5. **Dispatch to Revit**: Run via `_dispatch(...)` on Revit's main thread (`ExternalEvent`), passing query parameters strictly as data (`argv` / env / CLI args).
6. **Respond to browser**: Return a clean HTML status page (e.g., `"Opened sheet A101 in Revit"`).

---

## Security & Operational Notes

1. **No raw code over `GET`**: Arbitrary `?code=...` over `GET` must remain disallowed. Only allowlisted GitHub repos are runnable.
2. **Drive-by `GET` / CSRF mitigation**: Any website can silently issue a `GET` to `127.0.0.1:9001`.
   - Keep `GET`-allowlisted repos limited to **safe, non-destructive actions** (e.g., UI navigation like `open_sheet`), **or** require the `"prompt"` HTML confirmation step (`GET` -> user click -> `POST`).
3. **Treat query arguments as untrusted data**: Scripts must never `eval()` or pass raw query params into shell commands or unrestricted file paths.
4. **Version pinning**: Links can pin a tag/commit (`ref=v1.0.0`) for stability, or track `main` for instant team-wide updates without touching user machines.
5. **Multiple Revit instances**: Since `revit-rpc` scans ports starting at `9001`, links targeting `9001` hit the first Revit instance. Passing `&doc=<ModelTitle>` allows scripts to verify the active document and warn if the wrong model is on `9001`.
