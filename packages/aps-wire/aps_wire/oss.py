"""
Pure-stdlib APS Object Storage Service (OSS) helpers and content-addressed (SHA-256)
object caching with zero `revit-wire` dependency.
"""
import hashlib
import json
import os
import urllib.parse

from .auth import OSS_BASE_URL, api_request

_STATE_BUCKET_READY = set()


def compute_file_sha256(file_path):
    """Compute the hex SHA-256 digest of a local file in 64 KB chunks."""
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def parse_oss_urn(storage_urn):
    """Parse `urn:adsk.objects:os.object:<bucket>/<key>` into `(bucket, key)`."""
    if not isinstance(storage_urn, str):
        raise ValueError(f"Invalid OSS object URN: {storage_urn!r}")
    s = storage_urn.strip()
    prefix = "urn:adsk.objects:os.object:"
    if not s.startswith(prefix):
        raise ValueError(f"Invalid OSS object URN: {storage_urn}")
    rest = s[len(prefix) :]
    if "/" not in rest:
        raise ValueError(f"Invalid OSS object URN (missing object key): {storage_urn}")
    bucket, key = rest.split("/", 1)
    if not bucket or not key:
        raise ValueError(f"Invalid OSS object URN: {storage_urn}")
    return bucket, key


def get_state_bucket_key(client_id, prefix="omniscript-state"):
    short_hash = hashlib.sha256(str(client_id).strip().encode("utf-8")).hexdigest()[:12]
    return f"{prefix}-{short_hash}"


def ensure_state_bucket(token_2legged, client_id, prefix="omniscript-state"):
    bucket_key = get_state_bucket_key(client_id, prefix=prefix)
    if bucket_key in _STATE_BUCKET_READY:
        return bucket_key

    status, resp = api_request(
        "POST",
        f"{OSS_BASE_URL}/buckets",
        token=token_2legged,
        json_body={"bucketKey": bucket_key, "policyKey": "persistent"},
    )
    if status not in (200, 409):
        raise RuntimeError(
            f"Failed to ensure persistent state bucket '{bucket_key}' ({status}): {resp}"
        )

    _STATE_BUCKET_READY.add(bucket_key)
    return bucket_key


def ensure_bucket(
    token,
    client_id,
    bucket_key=None,
    policy_key="transient",
    prefix="omniscript-test",
    verbose=False,
):
    if not bucket_key:
        short_hash = hashlib.sha256(str(client_id).strip().encode("utf-8")).hexdigest()[:12]
        bucket_key = f"{prefix}-{short_hash}"
    if verbose:
        print(f"5. Ensuring OSS Bucket '{bucket_key}'...")

    status, resp = api_request(
        "POST",
        f"{OSS_BASE_URL}/buckets",
        token=token,
        json_body={"bucketKey": bucket_key, "policyKey": policy_key},
    )
    if status not in (200, 409):
        raise RuntimeError(f"Failed to create bucket ({status}): {resp}")

    if verbose:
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


def upload_bytes_to_oss(token, bucket_key, object_key, data_bytes, label=None, verbose=False):
    display_label = label or object_key
    if verbose:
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


def upload_to_oss(token, bucket_key, object_key, file_path, verbose=False):
    with open(file_path, "rb") as f:
        data_bytes = f.read()
    return upload_bytes_to_oss(
        token,
        bucket_key,
        object_key,
        data_bytes,
        label=f"file '{os.path.basename(file_path)}'",
        verbose=verbose,
    )


def ensure_oss_script_cached(
    token,
    bucket_key,
    script_bytes,
    label="script.py",
    force=False,
    verbose=False,
):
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
            if verbose:
                print(f"   [Script Cache Hit] Reusing cached script in OSS: {object_key}")
            return urn

    return upload_bytes_to_oss(
        token,
        bucket_key,
        object_key,
        script_bytes,
        label=label,
        verbose=verbose,
    )


def ensure_oss_file_cached(
    token,
    bucket_key,
    file_path,
    prefix="models",
    custom_name=None,
    force=False,
    verbose=False,
):
    """
    Store a local file in OSS under content-addressed key `<prefix>/<file_sha256>/<filename>`.
    Checks `allow_404=True` first to avoid re-uploading unchanged files across runs.
    Returns `(object_urn, signed_download_url, object_key)`.
    """
    sha = compute_file_sha256(file_path)
    filename = custom_name or os.path.basename(file_path)
    object_key = f"{prefix}/{sha}/{filename}"
    urn = f"urn:adsk.objects:os.object:{bucket_key}/{object_key}"

    if not force:
        signed_url = get_signed_s3_download_url(token, bucket_key, object_key, allow_404=True)
        if signed_url:
            if verbose:
                print(f"   [File Cache Hit] Reusing cached file in OSS: {object_key}")
            return urn, signed_url, object_key

    urn = upload_to_oss(token, bucket_key, object_key, file_path, verbose=verbose)
    signed_url = get_signed_s3_download_url(token, bucket_key, object_key)
    return urn, signed_url, object_key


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


def download_from_oss(token, bucket_key, object_key, destination_path, verbose=False):
    if verbose:
        print(f"   Downloading {bucket_key}/{object_key} -> '{destination_path}'...")
    raw_bytes = download_bytes_from_oss(token, bucket_key, object_key)
    with open(destination_path, "wb") as f:
        f.write(raw_bytes)
    if verbose:
        print(f"   Saved '{object_key}' to: {destination_path} ({len(raw_bytes)} bytes)")
    return raw_bytes
