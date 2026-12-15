"""
APS Design Automation AppBundle, Activity, and WorkItem orchestration.
Loads `OmniScript.bundle.zip` via `importlib.resources` (or `OMNISCRIPT_BUNDLE_PATH` override)
so the package works out of the box when installed via `pip` or inside read-only cloud hosts.
"""
import importlib.resources
import json
import os
import re
import sys
import time
import urllib.parse
import uuid

from revit_wire.packaging import compute_file_sha256

from .auth import DA_BASE_URL, api_request
from .oss import ensure_bucket

ENGINE = "Autodesk.Revit+2026"
APPBUNDLE_NAME = "OmniScript"
ACTIVITY_NAME = "OmniScriptActivity"
ALIAS = "prod"

_SETUP_CACHE = {}


def get_bundle_zip_path():
    """Locate `OmniScript.bundle.zip` from `OMNISCRIPT_BUNDLE_PATH` or `revit_da_runner/data/`."""
    override = os.environ.get("OMNISCRIPT_BUNDLE_PATH", "").strip()
    if override:
        return os.path.abspath(override)
    try:
        ref = importlib.resources.files("revit_da_runner").joinpath("data/OmniScript.bundle.zip")
        return str(ref)
    except Exception:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "OmniScript.bundle.zip")


def get_nickname(token):
    print("2. Fetching Design Automation nickname...")
    status, resp = api_request("GET", f"{DA_BASE_URL}/forgeapps/me", token=token)
    if status != 200:
        raise RuntimeError(f"Failed to get nickname ({status}): {resp}")
    nickname = resp if isinstance(resp, str) else resp.get("nickname", resp)
    print(f"   Nickname: {nickname}")
    return nickname


def upload_multipart_s3(endpoint_url, form_fields, file_path):
    boundary = f"----OmniScriptBoundary{uuid.uuid4().hex}"
    body_parts = []

    for key, value in form_fields.items():
        body_parts.append(f"--{boundary}\r\n".encode("utf-8"))
        body_parts.append(
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode("utf-8")
        )

    filename = os.path.basename(file_path)
    with open(file_path, "rb") as f:
        file_bytes = f.read()

    body_parts.append(f"--{boundary}\r\n".encode("utf-8"))
    body_parts.append(
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
    )
    body_parts.append(file_bytes)
    body_parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))

    payload = b"".join(body_parts)
    status, resp = api_request(
        "POST",
        endpoint_url,
        data=payload,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    if status not in (200, 201, 204):
        raise RuntimeError(f"AppBundle S3 upload failed ({status}): {resp}")


_BUNDLE_MARKER_RE = re.compile(r"\[bundle:([0-9a-fA-F]{12,64})\]")


def _get_local_bundle_short_sha(zip_path):
    if not zip_path or not os.path.isfile(zip_path):
        return None
    try:
        return compute_file_sha256(zip_path)[:12].lower()
    except OSError:
        return None


def _check_deployed_bundle_freshness(token, qualified_bundle_id, alias_resp, local_zip_path):
    """
    Compare the active `prod` AppBundle version's `[bundle:<sha12>]` description marker
    against the local `OmniScript.bundle.zip`. Emits a non-fatal `stderr` warning if the
    deployed bundle is unmarked or differs, leaving `prod` untouched.
    """
    try:
        local_sha = _get_local_bundle_short_sha(local_zip_path)
        if not local_sha:
            return

        desc = alias_resp.get("description") if isinstance(alias_resp, dict) else None
        version = alias_resp.get("version") if isinstance(alias_resp, dict) else None
        if desc is None and version is not None:
            ver_status, ver_resp = api_request(
                "GET",
                f"{DA_BASE_URL}/appbundles/{APPBUNDLE_NAME}/versions/{version}",
                token=token,
            )
            if ver_status == 200 and isinstance(ver_resp, dict):
                desc = ver_resp.get("description", "")
            else:
                return

        if desc is None:
            return

        match = _BUNDLE_MARKER_RE.search(str(desc))
        remote_sha = match.group(1).lower() if match else None
        if remote_sha != local_sha:
            deployed_label = remote_sha if remote_sha else "unmarked"
            print(
                f"WARNING: Deployed AppBundle '{qualified_bundle_id}' (bundle={deployed_label}) "
                f"differs from local OmniScript.bundle.zip (bundle={local_sha}); continuing with "
                "deployed AppBundle. Pass '--update-bundle' (e.g. `revit-da-runner --update-bundle ...`) to upgrade.",
                file=sys.stderr,
            )
    except Exception:
        pass


def ensure_appbundle(token, nickname, zip_path=None, force_update=False):
    qualified_bundle_id = f"{nickname}.{APPBUNDLE_NAME}+{ALIAS}"
    print(f"3. Checking AppBundle '{qualified_bundle_id}'...")
    resolved_zip = zip_path or get_bundle_zip_path()

    if not force_update:
        status, alias_resp = api_request(
            "GET",
            f"{DA_BASE_URL}/appbundles/{APPBUNDLE_NAME}/aliases/{ALIAS}",
            token=token,
        )
        if status == 200:
            print(f"   AppBundle already deployed: {qualified_bundle_id}")
            _check_deployed_bundle_freshness(token, qualified_bundle_id, alias_resp, resolved_zip)
            return qualified_bundle_id

    if not os.path.exists(resolved_zip):
        raise FileNotFoundError(
            f"Bundle zip not found at {resolved_zip}. Run dotnet/OmniScript/build-bundle.ps1 or set OMNISCRIPT_BUNDLE_PATH."
        )

    local_sha = _get_local_bundle_short_sha(resolved_zip)
    bundle_description = (
        f"OmniScript Universal Python Execution Engine [bundle:{local_sha}]"
        if local_sha
        else "OmniScript Universal Python Execution Engine"
    )

    status, resp = api_request(
        "POST",
        f"{DA_BASE_URL}/appbundles",
        token=token,
        json_body={
            "id": APPBUNDLE_NAME,
            "engine": ENGINE,
            "description": bundle_description,
        },
    )

    if status == 409:
        print("   AppBundle exists; publishing a new version...")
        status, resp = api_request(
            "POST",
            f"{DA_BASE_URL}/appbundles/{APPBUNDLE_NAME}/versions",
            token=token,
            json_body={
                "engine": ENGINE,
                "description": bundle_description,
            },
        )

    if status != 200:
        raise RuntimeError(f"Failed to register AppBundle ({status}): {resp}")

    version = resp["version"]
    upload_params = resp["uploadParameters"]
    print(f"   Uploading {os.path.basename(resolved_zip)} for version {version}...")
    upload_multipart_s3(upload_params["endpointURL"], upload_params["formData"], resolved_zip)

    alias_status, alias_resp = api_request(
        "POST",
        f"{DA_BASE_URL}/appbundles/{APPBUNDLE_NAME}/aliases",
        token=token,
        json_body={"id": ALIAS, "version": version},
    )
    if alias_status == 409:
        alias_status, alias_resp = api_request(
            "PATCH",
            f"{DA_BASE_URL}/appbundles/{APPBUNDLE_NAME}/aliases/{ALIAS}",
            token=token,
            json_body={"version": version},
        )
    if alias_status != 200:
        raise RuntimeError(f"Failed to set AppBundle alias ({alias_status}): {alias_resp}")

    print(f"   AppBundle ready: {qualified_bundle_id} (version {version})")
    return qualified_bundle_id


def ensure_activity(token, nickname, qualified_bundle_id, force_update=False):
    qualified_activity_id = f"{nickname}.{ACTIVITY_NAME}+{ALIAS}"
    print(f"4. Checking Activity '{qualified_activity_id}'...")

    if not force_update:
        status, act_resp = api_request(
            "GET",
            f"{DA_BASE_URL}/activities/{qualified_activity_id}",
            token=token,
        )
        if status == 200 and isinstance(act_resp, dict):
            params = act_resp.get("parameters", {})
            if "options" in params and "results" in params:
                print(f"   Activity already deployed: {qualified_activity_id}")
                return qualified_activity_id
            print("   Activity schema updated; upgrading AppBundle & Activity...")
            ensure_appbundle(token, nickname, get_bundle_zip_path(), force_update=True)

    activity_spec = {
        "commandLine": [
            f'$(engine.path)\\\\revitcoreconsole.exe /al "$(appbundles[{APPBUNDLE_NAME}].path)"'
        ],
        "parameters": {
            "rvtFile": {
                "verb": "get",
                "description": "Optional local input Revit model",
                "required": False,
                "localName": "input.rvt",
            },
            "options": {
                "verb": "get",
                "description": "Execution options JSON (local vs cloud model, sync vs download)",
                "required": True,
                "localName": "options.json",
            },
            "script": {
                "verb": "get",
                "description": "Python script to execute inside Revit",
                "required": True,
                "localName": "script.py",
            },
            "results": {
                "verb": "put",
                "description": "Structured execution output JSON (stdout, stderr, result, traceback)",
                "required": True,
                "localName": "results.json",
            },
            "result": {
                "verb": "put",
                "description": "Modified output Revit model (saved when download_result=True)",
                "required": False,
                "localName": "result.rvt",
            },
        },
        "engine": ENGINE,
        "appbundles": [qualified_bundle_id],
        "description": "Executes arbitrary Python scripts against local or Cloud Workshared Revit models.",
    }

    create_payload = dict(activity_spec, id=ACTIVITY_NAME)
    status, resp = api_request(
        "POST",
        f"{DA_BASE_URL}/activities",
        token=token,
        json_body=create_payload,
    )

    if status == 409:
        print("   Activity exists; publishing a new version...")
        status, resp = api_request(
            "POST",
            f"{DA_BASE_URL}/activities/{ACTIVITY_NAME}/versions",
            token=token,
            json_body=activity_spec,
        )

    if status != 200:
        raise RuntimeError(f"Failed to register Activity ({status}): {resp}")

    version = resp["version"]

    alias_status, alias_resp = api_request(
        "POST",
        f"{DA_BASE_URL}/activities/{ACTIVITY_NAME}/aliases",
        token=token,
        json_body={"id": ALIAS, "version": version},
    )
    if alias_status == 409:
        alias_status, alias_resp = api_request(
            "PATCH",
            f"{DA_BASE_URL}/activities/{ACTIVITY_NAME}/aliases/{ALIAS}",
            token=token,
            json_body={"version": version},
        )
    if alias_status != 200:
        raise RuntimeError(f"Failed to set Activity alias ({alias_status}): {alias_resp}")

    print(f"   Activity ready: {qualified_activity_id} (version {version})")
    return qualified_activity_id


def ensure_da_infrastructure(token_2legged, client_id, update_bundle=False):
    """Ensure AppBundle, Activity, and OSS Bucket exist, caching resolved IDs in memory."""
    if not update_bundle and client_id in _SETUP_CACHE:
        cached = _SETUP_CACHE[client_id]
        return (
            cached["nickname"],
            cached["qualified_bundle_id"],
            cached["qualified_activity_id"],
            cached["bucket_key"],
        )

    nickname = get_nickname(token_2legged)
    qualified_bundle_id = ensure_appbundle(
        token_2legged, nickname, get_bundle_zip_path(), force_update=update_bundle
    )
    qualified_activity_id = ensure_activity(
        token_2legged, nickname, qualified_bundle_id, force_update=update_bundle
    )
    bucket_key = ensure_bucket(token_2legged, client_id)

    _SETUP_CACHE[client_id] = {
        "nickname": nickname,
        "qualified_bundle_id": qualified_bundle_id,
        "qualified_activity_id": qualified_activity_id,
        "bucket_key": bucket_key,
    }
    return nickname, qualified_bundle_id, qualified_activity_id, bucket_key


def _extract_report_tail(report_text, max_lines=25):
    """Return the last `max_lines` of actual execution logs, stripping APS's trailing `Job Status:` JSON block."""
    if not report_text:
        return ""
    lines = report_text.strip().splitlines()
    for idx in range(len(lines) - 1, -1, -1):
        if "Job Status:" in lines[idx]:
            lines = lines[:idx]
            break
    tail_lines = lines[-max_lines:]
    return "\n--- Report Tail ---\n" + "\n".join(tail_lines) if tail_lines else ""


def cancel_workitem(token, workitem_id):
    print(f"\n   Cancelling remote WorkItem {workitem_id} on APS...")
    status, resp = api_request(
        "DELETE",
        f"{DA_BASE_URL}/workitems/{workitem_id}",
        token=token,
    )
    if status in (200, 202, 204):
        print(f"   WorkItem {workitem_id} cancelled successfully.")
    else:
        print(f"   Could not cancel WorkItem {workitem_id} (status {status}): {resp}")


def run_workitem(
    token_2legged,
    qualified_activity_id,
    bucket_key,
    script_urn,
    execution_options,
    input_urn=None,
    input_auth_token=None,
    token_3legged=None,
    timeout_seconds=None,
    results_object_key="results.json",
    output_object_key="result.rvt",
    wait=True,
    on_complete_url=None,
    save_report_path=None,
):
    print("6. Submitting WorkItem...")
    results_urn = f"urn:adsk.objects:os.object:{bucket_key}/{results_object_key}"
    output_urn = f"urn:adsk.objects:os.object:{bucket_key}/{output_object_key}"
    auth_header = {"Authorization": f"Bearer {token_2legged}"}

    options_json_str = json.dumps(execution_options)
    options_data_url = "data:application/json," + urllib.parse.quote(options_json_str)

    arguments = {
        "options": {
            "url": options_data_url,
            "verb": "get",
        },
        "script": {
            "url": script_urn,
            "verb": "get",
            "headers": auth_header,
        },
        "results": {
            "url": results_urn,
            "verb": "put",
            "headers": auth_header,
        },
    }

    if input_urn:
        rvt_arg = {
            "url": input_urn,
            "verb": "get",
        }
        if input_auth_token:
            rvt_arg["headers"] = {"Authorization": f"Bearer {input_auth_token}"}
        elif input_urn.startswith("urn:"):
            rvt_arg["headers"] = auth_header
        arguments["rvtFile"] = rvt_arg

    if execution_options.get("saveResultFile", True):
        arguments["result"] = {
            "url": output_urn,
            "verb": "put",
            "optional": True,
            "headers": auth_header,
        }

    if token_3legged:
        arguments["adsk3LeggedToken"] = token_3legged

    if on_complete_url:
        arguments["onComplete"] = {
            "url": on_complete_url,
            "verb": "post",
        }

    workitem_payload = {
        "activityId": qualified_activity_id,
        "arguments": arguments,
    }

    status, resp = api_request(
        "POST",
        f"{DA_BASE_URL}/workitems",
        token=token_2legged,
        json_body=workitem_payload,
    )
    if status != 200:
        raise RuntimeError(f"Failed to submit WorkItem ({status}): {resp}")

    workitem_id = resp["id"]
    print(f"   WorkItem submitted! ID: {workitem_id}", flush=True)

    if not wait:
        return {
            "workitemId": workitem_id,
            "status": resp.get("status", "pending"),
            "reportUrl": None,
            "reportText": None,
        }

    start_time = time.time()
    report_url = None
    report_text = None

    try:
        while True:
            time.sleep(5)
            elapsed = int(time.time() - start_time)
            poll_status, poll_resp = api_request(
                "GET",
                f"{DA_BASE_URL}/workitems/{workitem_id}",
                token=token_2legged,
            )
            if poll_status != 200:
                raise RuntimeError(f"Failed to poll WorkItem ({poll_status}): {poll_resp}")

            wi_status = poll_resp["status"]
            queue_pos = poll_resp.get("approximateQueuePosition")
            queue_info = (
                f", queue position: {queue_pos}"
                if queue_pos is not None and wi_status == "pending"
                else ""
            )
            print(f"   [WorkItem {workitem_id}] status: {wi_status} ({elapsed}s{queue_info})", flush=True)

            if wi_status not in ("pending", "inprogress"):
                report_url = poll_resp.get("reportUrl")
                report_saved = False
                if report_url:
                    short_report_url = report_url.split("?", 1)[0]
                    print(f"   Downloading execution report from: {short_report_url}")
                    _, report_bytes = api_request("GET", report_url)
                    if report_bytes:
                        report_text = (
                            report_bytes.decode("utf-8", errors="replace")
                            if isinstance(report_bytes, bytes)
                            else json.dumps(report_bytes, indent=2)
                        )
                        if save_report_path:
                            try:
                                with open(save_report_path, "w", encoding="utf-8") as rf:
                                    rf.write(report_text)
                                report_saved = True
                                print(f"   Saved full report to: {save_report_path}")
                            except OSError:
                                pass

                if wi_status != "success":
                    tail = _extract_report_tail(report_text)
                    if report_saved:
                        report_ref = f"report={save_report_path}"
                    elif report_url and report_text:
                        report_ref = f"reportUrl={report_url.split('?', 1)[0]}"
                    else:
                        report_ref = f"reportUrl={report_url}"
                    raise RuntimeError(
                        f"WorkItem {workitem_id} ended with status '{wi_status}' ({report_ref}).{tail}"
                    )
                break

            if timeout_seconds and elapsed >= timeout_seconds:
                cancel_workitem(token_2legged, workitem_id)
                raise TimeoutError(
                    f"WorkItem {workitem_id} timed out after {timeout_seconds}s and was cancelled."
                )
    except KeyboardInterrupt:
        cancel_workitem(token_2legged, workitem_id)
        raise

    return {
        "workitemId": workitem_id,
        "status": wi_status,
        "reportUrl": report_url,
        "reportText": report_text,
    }

