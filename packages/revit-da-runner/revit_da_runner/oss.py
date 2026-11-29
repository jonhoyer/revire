"""
APS Object Storage Service (OSS) helpers and content-addressed (SHA-256) caching
for scripts, local `.rvt` models, extra input files, and dependency wheelhouse zips.
"""
import hashlib
import json
import os
import urllib.parse

from revit_wire.packaging import (
    compute_deps_hash,
    compute_file_sha256,
    ensure_cached_wheelhouse_zip,
    normalize_dependency_list,
)

from .auth import OSS_BASE_URL, api_request

_STATE_BUCKET_READY = set()


def get_state_bucket_key(client_id):
    short_hash = hashlib.sha256(client_id.encode("utf-8")).hexdigest()[:12]
    return f"omniscript-state-{short_hash}"


def ensure_state_bucket(token_2legged, client_id):
    bucket_key = get_state_bucket_key(client_id)
    if bucket_key in _STATE_BUCKET_READY:
        return bucket_key

    status, resp = api_request(
        "POST",
        f"{OSS_BASE_URL}/buckets",
        token=token_2legged,
        json_body={"bucketKey": bucket_key, "policyKey": "persistent"},
    )
    if status not in (200, 409):
        raise RuntimeError(f"Failed to ensure persistent state bucket '{bucket_key}' ({status}): {resp}")

    _STATE_BUCKET_READY.add(bucket_key)
    return bucket_key


def ensure_bucket(token, client_id):
    short_hash = hashlib.sha256(client_id.encode("utf-8")).hexdigest()[:12]
    bucket_key = f"omniscript-test-{short_hash}"
    print(f"5. Ensuring OSS Bucket '{bucket_key}'...")

    status, resp = api_request(
        "POST",
        f"{OSS_BASE_URL}/buckets",
        token=token,
        json_body={"bucketKey": bucket_key, "policyKey": "transient"},
    )
    if status not in (200, 409):
        raise RuntimeError(f"Failed to create bucket ({status}): {resp}")

    print(f"   Bucket '{bucket_key}' ready.")
    return bucket_key


def get_signed_s3_download_url(token, bucket_key, object_key, allow_404=False):
    encoded_key = urllib.parse.quote(object_key, safe="")
    status, sign_resp = api_request(
        "GET",
        f"{OSS_BASE_URL}/buckets/{bucket_key}/objects/{encoded_key}/signeds3download?minutesExpiration=60",
        token=token,
    )
    if status == 404 and allow_404:
        return None
    if status != 200 or not isinstance(sign_resp, dict) or "url" not in sign_resp:
        raise RuntimeError(
            f"Failed to get signed S3 download URL for {bucket_key}/{object_key} ({status}): {sign_resp}"
        )
    return sign_resp["url"]


def upload_bytes_to_oss(token, bucket_key, object_key, data_bytes, label=None):
    display_label = label or object_key
    print(f"   Uploading {display_label} -> {bucket_key}/{object_key} ({len(data_bytes)} bytes)...")
    encoded_key = urllib.parse.quote(object_key, safe="")

    status, sign_resp = api_request(
        "GET",
        f"{OSS_BASE_URL}/buckets/{bucket_key}/objects/{encoded_key}/signeds3upload?minutesExpiration=60",
        token=token,
    )
    if status != 200:
        raise RuntimeError(f"Failed to get signed S3 upload URL ({status}): {sign_resp}")

    upload_url = sign_resp["urls"][0]
    upload_key = sign_resp["uploadKey"]

    put_status, put_resp = api_request("PUT", upload_url, data=data_bytes, timeout=300)
    if put_status not in (200, 201):
        raise RuntimeError(f"Failed to PUT data to S3 ({put_status}): {put_resp}")

    comp_status, comp_resp = api_request(
        "POST",
        f"{OSS_BASE_URL}/buckets/{bucket_key}/objects/{encoded_key}/signeds3upload",
        token=token,
        json_body={"uploadKey": upload_key},
    )
    if comp_status != 200:
        raise RuntimeError(f"Failed to finalize S3 upload ({comp_status}): {comp_resp}")

    return comp_resp["objectId"]


def upload_to_oss(token, bucket_key, object_key, file_path):
    with open(file_path, "rb") as f:
        data_bytes = f.read()
    return upload_bytes_to_oss(
        token,
        bucket_key,
        object_key,
        data_bytes,
        label=f"file '{os.path.basename(file_path)}'",
    )


def ensure_oss_script_cached(token, bucket_key, script_bytes, label="script.py", force=False):
    """
    Store `script_bytes` in OSS under content-addressed key `scripts/script-<sha256>.py`.
    Checks `allow_404=True` first so unchanged scripts are not re-uploaded on every run.
    Returns the OSS URN (`urn:adsk.objects:os.object:<bucket>/<key>`).
    """
    sha = hashlib.sha256(script_bytes).hexdigest()
    object_key = f"scripts/script-{sha}.py"
    urn = f"urn:adsk.objects:os.object:{bucket_key}/{object_key}"

    if not force:
        signed_url = get_signed_s3_download_url(token, bucket_key, object_key, allow_404=True)
        if signed_url:
            print(f"   [Script Cache Hit] Reusing cached script in OSS: {object_key}")
            return urn

    return upload_bytes_to_oss(token, bucket_key, object_key, script_bytes, label=label)


def ensure_oss_file_cached(token, bucket_key, file_path, prefix="models", custom_name=None, force=False):
    """
    Store a local `.rvt` model or extra input file in OSS under content-addressed key
    `<prefix>/<file_sha256>/<filename>`. Checks `allow_404=True` first to avoid re-uploading
    unchanged models across runs.
    Returns `(object_urn, signed_download_url, object_key)`.
    """
    sha = compute_file_sha256(file_path)
    filename = custom_name or os.path.basename(file_path)
    object_key = f"{prefix}/{sha}/{filename}"
    urn = f"urn:adsk.objects:os.object:{bucket_key}/{object_key}"

    if not force:
        signed_url = get_signed_s3_download_url(token, bucket_key, object_key, allow_404=True)
        if signed_url:
            print(f"   [File Cache Hit] Reusing cached file in OSS: {object_key}")
            return urn, signed_url, object_key

    urn = upload_to_oss(token, bucket_key, object_key, file_path)
    signed_url = get_signed_s3_download_url(token, bucket_key, object_key)
    return urn, signed_url, object_key


def ensure_dependencies_layer(
    dependencies,
    token_2legged,
    bucket_key,
    python_version="3.12",
    platform="win_amd64",
    force=False,
):
    """
    Check APS OSS for `deps/dependencies-<dep_hash>.zip`. On an OSS cache miss (or 24h transient
    expiry), load or build the persistent local wheelhouse zip via `revit_wire.packaging` and upload it.
    """
    normalized = normalize_dependency_list(dependencies)
    if not normalized:
        return None

    dep_hash = compute_deps_hash(normalized, python_version, platform)
    object_key = f"deps/dependencies-{dep_hash}.zip"

    if not force:
        signed_url = get_signed_s3_download_url(token_2legged, bucket_key, object_key, allow_404=True)
        if signed_url:
            print(f"   [Dependencies Cache Hit] Reusing cached layer in OSS: {object_key}")
            return signed_url

    print(f"   [Dependencies Cache Miss] Staging dependencies for {normalized} (hash={dep_hash})...")
    _, zip_bytes, _ = ensure_cached_wheelhouse_zip(
        normalized,
        server_py_ver=python_version,
        server_platform=platform,
        force=force,
    )
    if not zip_bytes:
        return None

    upload_bytes_to_oss(
        token_2legged,
        bucket_key,
        object_key,
        zip_bytes,
        label=f"Dependencies ({', '.join(normalized[:3])}{'...' if len(normalized) > 3 else ''})",
    )
    signed_url = get_signed_s3_download_url(token_2legged, bucket_key, object_key)
    if not signed_url:
        raise RuntimeError(f"Failed to generate signed download URL for uploaded dependencies: {object_key}")
    return signed_url


def download_bytes_from_oss(token, bucket_key, object_key):
    """Download an OSS object into memory and return raw bytes."""
    encoded_key = urllib.parse.quote(object_key, safe="")
    status, sign_resp = api_request(
        "GET",
        f"{OSS_BASE_URL}/buckets/{bucket_key}/objects/{encoded_key}/signeds3download",
        token=token,
    )
    if status != 200:
        raise RuntimeError(f"Failed to get signed S3 download URL ({status}): {sign_resp}")

    download_url = sign_resp["url"]
    dl_status, dl_bytes = api_request("GET", download_url, timeout=300)
    if dl_status != 200:
        raise RuntimeError(f"Failed to download from S3 ({dl_status})")

    if isinstance(dl_bytes, (dict, list)):
        return json.dumps(dl_bytes, indent=2).encode("utf-8")
    if isinstance(dl_bytes, str):
        return dl_bytes.encode("utf-8")
    return dl_bytes


def download_from_oss(token, bucket_key, object_key, destination_path):
    print(f"   Downloading {bucket_key}/{object_key} -> '{destination_path}'...")
    raw_bytes = download_bytes_from_oss(token, bucket_key, object_key)
    with open(destination_path, "wb") as f:
        f.write(raw_bytes)
    print(f"   Saved '{object_key}' to: {destination_path} ({len(raw_bytes)} bytes)")
    return raw_bytes
