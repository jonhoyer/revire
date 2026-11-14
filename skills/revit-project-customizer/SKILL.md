---
name: revit-project-customizer
description: Tailor a base Revit Python GitHub repository to a specific AEC project on a dedicated project branch or fork, test it live in Revit via revit-rpc, push the snapshot, and run or hand it off to revit-da-runner or webhooks.
---

# `revit-project-customizer` — Project-Specific Tailoring Workflow

Use this skill when the user wants to take an existing base Revit Python GitHub repository, adapt its code for a specific project's quirks, test it against a live Revit model (`revit-rpc`), and publish a frozen project snapshot for cloud Design Automation (`revit-da-runner`) or webhooks.

---

## 1. Branch & Fork Strategy (Keep Base Repo Clean)

Keep the base repository (`<org>/<base-repo>`) clean on `main`, and isolate project-specific snapshots in a dedicated projects mirror/fork (`<org>/<base-repo>-projects`) using `proj/<project-name>` branches:

1. **First project customization for a base repo:**
   * Fork (or create a mirror repo `<org>/<base-repo>-projects` if inside the same GitHub org) from `<org>/<base-repo>`.
   * Clone locally and add `upstream` pointing to `<org>/<base-repo>`:
     ```bash
     git clone https://github.com/<org>/<base-repo>-projects.git
     cd <base-repo>-projects
     git remote add upstream https://github.com/<org>/<base-repo>.git
     ```
2. **Every project customization (new or existing):**
   * Create a project branch (or `git worktree`) from `upstream/main` (or the pinned base commit):
     ```bash
     git fetch upstream
     git worktree add -b proj/<project-name> ../<base-repo>-<project-name> upstream/main
     ```
   * Work inside that isolated worktree/branch so the base repo's `main` stays untouched and every project remains frozen until explicitly rebased.

---

## 2. Edit Under the Portable Contract (`SPEC.md`)

Ensure all edits work identically in both live Revit (`revit-rpc`) and headless Design Automation (`revit-da-runner`):

* **Built-ins:** Use `doc`, `app`, and `files` (avoid relying on desktop-only `uidoc`, `view`, or `selection` unless guarded for headless DA).
* **Return data:** Assign JSON-serialisable data to module-level `result = ...`.
* **Transactions:** Wrap every model modification in an explicit `Autodesk.Revit.DB.Transaction(doc, "...")` (`t.Start()` / `t.Commit()`).
* **CLI arguments:** Pass project-level parameters via `sys.argv` / `argparse` rather than hardcoding values when simple flags suffice; reserve code edits for structural project quirks.

---

## 3. Test Live Against Revit (`revit-rpc`)

Run the local worktree directly in the open Revit session while iterating:

```bash
python -m revit_rpc ../<base-repo>-<project-name> -- <project-cli-args>
```

* Verify behavior, check stdout/returned `result`, and run any `pytest` suite via `python -m revit_rpc -m pytest tests/` before committing.

---

## 4. Commit, Push & Hand Off (`revit-da-runner` / Webhooks)

1. **Commit and push** the tested project branch:
   ```bash
   cd ../<base-repo>-<project-name>
   git status
   git add -A
   git commit -m "Tailor <base-repo> for <project-name>"
   git push -u origin proj/<project-name>
   ```
2. **Capture the exact URL** (use the branch URL for ongoing project tweaks, or the pinned commit SHA URL for immutable webhook/production runs):
   * Branch URL: `https://github.com/<org>/<base-repo>-projects/tree/proj/<project-name>`
   * Pinned SHA URL: `https://github.com/<org>/<base-repo>-projects/tree/<commit_sha>`
3. **Run via `revit-da-runner`** (cloud Revit / ACC model) or embed that URL in a webhook:
   ```bash
   # Against a local .rvt
   python -m revit_da_runner -s "https://github.com/<org>/<base-repo>-projects/tree/proj/<project-name>" -m sample.rvt --download -o out.rvt -- <project-cli-args>

   # Against an ACC Cloud Model (with --sync or --no-sync)
   python -m revit_da_runner -s "https://github.com/<org>/<base-repo>-projects/tree/proj/<project-name>" -m "https://acc.autodesk.eu/..." --sync -- <project-cli-args>
   ```

> **Auth note:** Private repositories work automatically when the user is logged in via `gh auth login`, or when `GITHUB_TOKEN` / `GH_TOKEN` is set in the environment (or stored in `keyring`).

---

## 5. Upgrading or Distilling Later

* **Pull upstream fixes into a project:** `git fetch upstream && git rebase upstream/main`, re-test with `revit-rpc`, and push.
* **Distill common fixes back to base:** Inspect `git diff upstream/main..origin/proj/<project-name>` across project branches and open a PR to `<org>/<base-repo>` for patterns shared by multiple projects.
