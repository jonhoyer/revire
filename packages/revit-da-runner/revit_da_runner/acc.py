"""
ACC / BIM 360 Cloud Model resolution and extra input file staging for `revit-da-runner`,
built on `aps-wire` URL parsing and Data Management helpers.
"""
import os
import urllib.parse

from aps_wire.acc import fetch_dm_version_data, is_cloud_model_input, parse_acc_url
from aps_wire.oss import parse_oss_urn

from .auth import get_3legged_token
from .oss import ensure_oss_file_cached, get_signed_s3_download_url

_parse_oss_urn = parse_oss_urn


def _fetch_dm_version_data(model_url_str, token):
    """Parse an ACC / BIM 360 browser URL and query the APS Data Management API."""
    info = parse_acc_url(model_url_str)
    if not info["entity_urn"]:
        raise ValueError(
            f"Could not find 'entityId' (item/version URN) in cloud model URL: '{model_url_str.strip()}'. "
            "Click on the Revit model in Autodesk Docs so the URL includes '&entityId=urn:...'."
        )
    version_data = fetch_dm_version_data(model_url_str, token=token, verbose=True)
    return urllib.parse.urlparse(model_url_str.strip()), info["entity_urn"], version_data


def resolve_acc_storage_urn(model_input, token_2legged, client_id=None, client_secret=None):
    """
    Resolve an ACC / BIM 360 browser URL (or direct OSS URN / direct HTTP URL) into a
    pre-signed S3 download URL so Design Automation can download `input.rvt`.
    """
    if isinstance(model_input, str) and model_input.strip().startswith("urn:adsk.objects:os.object:"):
        storage_urn = model_input.strip()
        oss_bucket, oss_key = parse_oss_urn(storage_urn)
        try:
            signed_url = get_signed_s3_download_url(token_2legged, oss_bucket, oss_key)
        except RuntimeError:
            if client_id and client_secret:
                tok_3lo = get_3legged_token(client_id, client_secret, token_2legged=token_2legged)
                signed_url = get_signed_s3_download_url(tok_3lo, oss_bucket, oss_key)
            else:
                raise
        print(f"   Resolved direct OSS storage URN to pre-signed S3 download URL ({oss_bucket}/{oss_key})")
        return signed_url, None

    if not isinstance(model_input, str):
        raise ValueError(
            "When `sync_with_central=False`, `model` must be an ACC/BIM360 URL, direct URL, or OSS storage URN."
        )

    s = model_input.strip()
    if s.startswith(("http://", "https://")) and "/projects/" not in s and "entityId=" not in s:
        print(f"   Using direct HTTP model URL: {s}")
        return s, None

    active_token = token_2legged
    try:
        _, _, version_data = _fetch_dm_version_data(model_input, active_token)
    except RuntimeError as e:
        if ("403" in str(e) or "401" in str(e)) and client_id and client_secret:
            print(
                "   2-legged token lacks ACC project permission (403); using cached 3-legged token to resolve URL..."
            )
            active_token = get_3legged_token(client_id, client_secret, token_2legged=token_2legged)
            _, _, version_data = _fetch_dm_version_data(model_input, active_token)
        else:
            raise

    storage_urn = (
        version_data.get("relationships", {})
        .get("storage", {})
        .get("data", {})
        .get("id")
    )
    if not storage_urn:
        raise RuntimeError(
            "Could not find a backing OSS storage URN ('relationships.storage.data.id') on the ACC item version."
        )

    oss_bucket, oss_key = parse_oss_urn(storage_urn)
    signed_url = get_signed_s3_download_url(active_token, oss_bucket, oss_key)
    print(f"   Resolved ACC storage URN ({oss_bucket}/{oss_key}) to pre-signed S3 download URL.")
    return signed_url, None


def resolve_cloud_model(model_input, token_3legged):
    """
    Resolve a Cloud Model URL (from ACC / Autodesk Docs / BIM 360) or a dict into:
        `{"region": "US" | "EMEA", "projectGuid": "...", "modelGuid": "..."}`
    """
    if isinstance(model_input, dict):
        region = model_input.get("region", "US")
        project_guid = model_input.get("projectGuid") or model_input.get("project_guid")
        model_guid = model_input.get("modelGuid") or model_input.get("model_guid")
        if not project_guid or not model_guid:
            raise ValueError("Cloud model dict must contain 'projectGuid' and 'modelGuid'.")
        return {"region": region, "projectGuid": project_guid, "modelGuid": model_guid}

    url_str = model_input.strip()
    parsed = urllib.parse.urlparse(url_str)
    qs = urllib.parse.parse_qs(parsed.query)

    if "projectGuid" in qs and "modelGuid" in qs:
        region = qs.get("region", ["EMEA" if ".eu" in parsed.netloc else "US"])[0]
        return {
            "region": region,
            "projectGuid": qs["projectGuid"][0],
            "modelGuid": qs["modelGuid"][0],
        }

    info = parse_acc_url(url_str)
    _, _, version_data = _fetch_dm_version_data(url_str, token_3legged)

    ext_data = version_data.get("attributes", {}).get("extension", {}).get("data", {})
    ext_type = version_data.get("attributes", {}).get("extension", {}).get("type", "")

    project_guid = ext_data.get("projectGuid")
    model_guid = ext_data.get("modelGuid")

    if not project_guid or not model_guid:
        raise RuntimeError(
            f"The selected file in Autodesk Docs (extension type '{ext_type}') does not have 'projectGuid'/'modelGuid' "
            "metadata. Make sure the file is a Revit Cloud Model (initiated from Revit via Collaborate / Save As Cloud Model) "
            "rather than a plain .rvt uploaded directly through the web browser."
        )

    region = info["region"]
    print(f"   Resolved Cloud Model: region={region}, projectGuid={project_guid}, modelGuid={model_guid}")
    return {
        "region": region,
        "projectGuid": project_guid,
        "modelGuid": model_guid,
    }


def resolve_extra_files(
    extra_files,
    token_2legged,
    bucket_key,
    client_id,
    client_secret,
    token_3legged=None,
    force_cache=False,
):
    """
    Resolve additional input files (ACC/Forma URLs, OSS URNs, or local files) into
    `[{"fileName": "...", "downloadUrl": "https://..."}]`, using content-addressed OSS
    caching (`ensure_oss_file_cached`) for local files.
    """
    if not extra_files:
        return []

    resolved_list = []
    cached_3lo = token_3legged
    items = []

    if isinstance(extra_files, str):
        items.append((None, extra_files))
    elif isinstance(extra_files, dict):
        items.extend(extra_files.items())
    elif isinstance(extra_files, (list, tuple)):
        for item in extra_files:
            if isinstance(item, dict):
                if "fileName" in item and "downloadUrl" in item:
                    resolved_list.append(item)
                else:
                    items.extend(item.items())
            elif item is not None:
                items.append((None, item))
    else:
        raise ValueError(
            "`extra_files` must be a list/tuple of URLs/paths, a dict {filename: url_or_path}, or a string."
        )

    for custom_name, source in items:
        if not source or not isinstance(source, str):
            continue
        src = source.strip()

        if src.startswith(("http://", "https://")) and ("/projects/" in src or "entityId=" in src):
            active_tok = cached_3lo or token_2legged
            try:
                _, _, version_data = _fetch_dm_version_data(src, active_tok)
            except RuntimeError as e:
                if ("403" in str(e) or "401" in str(e)) and not cached_3lo:
                    cached_3lo = get_3legged_token(client_id, client_secret)
                    active_tok = cached_3lo
                    _, _, version_data = _fetch_dm_version_data(src, active_tok)
                else:
                    raise

            attrs = version_data.get("attributes", {})
            file_name = (
                custom_name
                or attrs.get("displayName")
                or attrs.get("name")
                or f"extra_{len(resolved_list) + 1}"
            )
            storage_urn = (
                version_data.get("relationships", {})
                .get("storage", {})
                .get("data", {})
                .get("id")
            )
            if not storage_urn:
                raise RuntimeError(f"Could not find storage URN for extra file '{file_name}'.")

            oss_bucket, oss_key = parse_oss_urn(storage_urn)
            signed_url = get_signed_s3_download_url(active_tok, oss_bucket, oss_key)
            print(f"   Prepared extra ACC file '{file_name}' (storage={oss_bucket}/{oss_key})")
            resolved_list.append({"fileName": file_name, "downloadUrl": signed_url})

        elif src.startswith("urn:adsk.objects:os.object:"):
            oss_bucket, oss_key = parse_oss_urn(src)
            file_name = custom_name or os.path.basename(oss_key)
            active_tok = cached_3lo or token_2legged
            try:
                signed_url = get_signed_s3_download_url(active_tok, oss_bucket, oss_key)
            except RuntimeError:
                cached_3lo = cached_3lo or get_3legged_token(client_id, client_secret)
                signed_url = get_signed_s3_download_url(cached_3lo, oss_bucket, oss_key)
            print(f"   Prepared extra OSS file '{file_name}' ({src})")
            resolved_list.append({"fileName": file_name, "downloadUrl": signed_url})

        elif src.startswith(("http://", "https://")):
            parsed_url = urllib.parse.urlparse(src)
            file_name = (
                custom_name
                or os.path.basename(parsed_url.path)
                or f"extra_{len(resolved_list) + 1}"
            )
            print(f"   Prepared extra URL file '{file_name}' ({src})")
            resolved_list.append({"fileName": file_name, "downloadUrl": src})

        else:
            local_path = os.path.abspath(src)
            if not os.path.isfile(local_path):
                raise FileNotFoundError(f"Extra file not found locally: '{src}'")
            file_name = custom_name or os.path.basename(local_path)
            _, signed_url, _ = ensure_oss_file_cached(
                token_2legged,
                bucket_key,
                local_path,
                prefix="files",
                custom_name=file_name,
                force=force_cache,
            )
            print(f"   Prepared extra local file '{file_name}'")
            resolved_list.append({"fileName": file_name, "downloadUrl": signed_url})

    return resolved_list
