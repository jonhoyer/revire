# `revit-da-runner`

Stateless Autodesk Platform Services (APS) Design Automation for Revit runner + bundled `OmniScript` C# AppBundle.

Part of the **[`revire`](../../README.md)** monorepo and compliant with the shared **[`SPEC.md`](../../SPEC.md)** runtime contract.

## Features
* **Zero-import plain Python scripts & packages:** Run single `.py` scripts, multi-file packages (`__main__.py`), or GitHub repository URLs against ACC Cloud Models or local `.rvt` files.
* **Content-addressed OSS & local caching:** Scripts (`scripts/script-<sha256>.py`), local `.rvt` input models (`models/<sha256>/<filename>`), extra input files, and Python wheelhouse layers (`deps/dependencies-<hash>.zip`) are content-addressed by SHA-256 in APS OSS and cached locally on disk so unchanged payloads are never re-packaged or re-uploaded.
* **Secure OS Keychain + Environment Credentials:** Reads `APS_CLIENT_ID` and `APS_CLIENT_SECRET` from environment variables (`os.environ`) or the OS native credential manager (`keyring`), auto-prompting inline on first interactive CLI run (`revit-da-runner --configure` to update).

