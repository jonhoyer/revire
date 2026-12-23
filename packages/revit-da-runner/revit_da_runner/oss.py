"""
APS Object Storage Service (OSS) wrappers for `revit-da-runner`, delegating core
bucket/object operations to `aps-wire` and adding Design Automation dependency
wheelhouse staging (`ensure_dependencies_layer`) via `revit-wire`.
"""
from aps_wire import oss as _aps_oss
from aps_wire.oss import (
    download_bytes_from_oss,
    ensure_state_bucket,
    get_signed_s3_download_url,
    get_state_bucket_key,
    parse_oss_urn,
)
from revit_wire.packaging import (
    compute_deps_hash,
    ensure_cached_wheelhouse_zip,
    normalize_dependency_list,
)


def ensure_bucket(token, client_id):
    return _aps_oss.ensure_bucket(token, client_id, verbose=True)


def upload_bytes_to_oss(token, bucket_key, object_key, data_bytes, label=None):
    return _aps_oss.upload_bytes_to_oss(
        token,
        bucket_key,
        object_key,
        data_bytes,
        label=label,
        verbose=True,
    )


def upload_to_oss(token, bucket_key, object_key, file_path):
    return _aps_oss.upload_to_oss(token, bucket_key, object_key, file_path, verbose=True)


def ensure_oss_script_cached(token, bucket_key, script_bytes, label="script.py", force=False):
    return _aps_oss.ensure_oss_script_cached(
        token,
        bucket_key,
        script_bytes,
        label=label,
        force=force,
        verbose=True,
    )


def ensure_oss_file_cached(
    token,
    bucket_key,
    file_path,
    prefix="models",
    custom_name=None,
    force=False,
):
    return _aps_oss.ensure_oss_file_cached(
        token,
        bucket_key,
        file_path,
        prefix=prefix,
        custom_name=custom_name,
        force=force,
        verbose=True,
    )


def download_from_oss(token, bucket_key, object_key, destination_path):
    return _aps_oss.download_from_oss(
        token,
        bucket_key,
        object_key,
        destination_path,
        verbose=True,
    )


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
