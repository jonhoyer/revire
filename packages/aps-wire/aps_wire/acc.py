"""
Autodesk Construction Cloud (ACC) / BIM 360 / Autodesk Docs / Forma URL parsing,
Data Management v1 item/version metadata lookup, and signed download URL resolution.
"""
import re
import urllib.parse

from .auth import DATA_V1_URL, aps_request, get_3legged_token, get_access_token
from .oss import get_signed_s3_download_url, parse_oss_urn

_UUID_RE = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_BARE_PROJECT_ID_RE = re.compile(rf"^(?:b\.)?({_UUID_RE})$")
_URL_PROJECT_ID_RE = re.compile(rf"/projects/(?:b\.)?({_UUID_RE})(?=[/?#]|$)")


def is_cloud_model_input(model_input):
    """Return True if `model_input` represents a cloud model URL, URN, or dict."""
    if isinstance(model_input, dict):
        return True
    if not isinstance(model_input, str):
        raise ValueError("model must be a file path string, cloud URL string, or cloud model dict.")
    s = model_input.strip()
    return s.startswith(("http://", "https://", "urn:"))


def parse_acc_url(url_or_id):
    """
    Parse an ACC / BIM 360 / Autodesk Docs / Forma URL or raw project UUID (`b.<uuid>` or `<uuid>`) into:
        `{"project_id": "<bare-uuid>", "b_project_id": "b.<uuid>", "region": "US" | "EMEA", "entity_urn": str | None}`
    """
    if not isinstance(url_or_id, str) or not url_or_id.strip():
        raise ValueError("url_or_id must be a non-empty ACC URL or project UUID string.")

    s = url_or_id.strip()
    bare_match = _BARE_PROJECT_ID_RE.match(s)
    if bare_match:
        bare_id = bare_match.group(1)
        return {
            "project_id": bare_id,
            "b_project_id": f"b.{bare_id}",
            "region": "US",
            "entity_urn": None,
        }

    parsed = urllib.parse.urlparse(s)
    qs = urllib.parse.parse_qs(parsed.query)

    proj_match = _URL_PROJECT_ID_RE.search(parsed.path)
    if not proj_match:
        raise ValueError(
            f"Could not extract ACC/BIM360 project ID from URL: '{s}'. "
            "Expected a bare UUID, 'b.<uuid>', or a URL containing '/projects/<project-id>'."
        )
    bare_id = proj_match.group(1)

    entity_urn = None
    for key in ("entityId", "urn", "itemUrn", "versionId"):
        if key in qs and qs[key]:
            cand = urllib.parse.unquote(qs[key][0]).strip()
            if cand:
                entity_urn = cand
                break

    if not entity_urn:
        path_match = re.search(r"/(?:items|versions)/([^/?#]+)", parsed.path)
        if path_match:
            unquoted = urllib.parse.unquote(path_match.group(1)).strip()
            if unquoted.startswith("urn:"):
                entity_urn = unquoted

    explicit_region = qs.get("region", [""])[0].strip().upper()
    netloc_low = parsed.netloc.lower()
    unquoted_low = urllib.parse.unquote(s).lower()
    if (
        explicit_region in ("EMEA", "EU")
        or netloc_low.endswith(".eu")
        or ".eu." in netloc_low
        or "wipemea" in (entity_urn or "").lower()
        or "wipemea" in unquoted_low
    ):
        region = "EMEA"
    else:
        region = "US"

    return {
        "project_id": bare_id,
        "b_project_id": f"b.{bare_id}",
        "region": region,
        "entity_urn": entity_urn,
    }


def fetch_dm_version_data(
    url_or_id,
    token=None,
    *,
    entity_urn=None,
    auth="3lo",
    client_id=None,
    client_secret=None,
    scopes=None,
    verbose=False,
):
    """
    Resolve an ACC / BIM 360 / Autodesk Docs file URL (or project ID + `entity_urn`) via the
    APS Data Management v1 API and return the version resource `dict`.
    """
    info = parse_acc_url(url_or_id)
    b_project_id = info["b_project_id"]
    resolved_urn = entity_urn or info["entity_urn"]
    if not resolved_urn:
        raise ValueError(
            f"Could not find 'entityId' (item/version URN) in cloud model URL: '{url_or_id}'. "
            "Pass a file URL containing '&entityId=urn:...' or specify `entity_urn='urn:...'`."
        )

    if verbose:
        print(f"   Querying Data Management API (Project={b_project_id}, Entity={resolved_urn})...")

    if ":fs.file:" in resolved_urn:
        encoded_urn = urllib.parse.quote(resolved_urn, safe="")
        status, dm_resp = aps_request(
            "GET",
            f"{DATA_V1_URL}/projects/{b_project_id}/versions/{encoded_urn}",
            token=token,
            auth=auth,
            client_id=client_id,
            client_secret=client_secret,
            scopes=scopes,
        )
        if status != 200 or not isinstance(dm_resp, dict):
            raise RuntimeError(f"Failed to query version metadata ({status}): {dm_resp}")
        return dm_resp.get("data", {})

    lineage_urn = resolved_urn.split("?")[0]
    encoded_lineage = urllib.parse.quote(lineage_urn, safe="")
    status, dm_resp = aps_request(
        "GET",
        f"{DATA_V1_URL}/projects/{b_project_id}/items/{encoded_lineage}",
        token=token,
        auth=auth,
        client_id=client_id,
        client_secret=client_secret,
        scopes=scopes,
    )
    if status != 200 or not isinstance(dm_resp, dict):
        raise RuntimeError(f"Failed to query item metadata ({status}): {dm_resp}")
    included = dm_resp.get("included", [])
    return included[0] if included else dm_resp.get("data", {})


def resolve_acc_download_url(
    source,
    *,
    token=None,
    auth="3lo",
    token_2legged=None,
    client_id=None,
    client_secret=None,
    scopes=None,
):
    """
    Resolve an Autodesk Docs / ACC / BIM 360 / Forma file URL, OSS object URN,
    or direct HTTP URL into a pre-signed S3 download URL string.
    """
    if not isinstance(source, str) or not source.strip():
        raise ValueError("source must be a non-empty ACC URL, OSS URN, or HTTP URL string.")

    s = source.strip()

    def _default_token():
        if token:
            return token
        if token_2legged:
            return token_2legged
        mode = str(auth or "3lo").strip().lower()
        if mode in ("2lo", "2legged", "two_legged"):
            return get_access_token(client_id, client_secret, scopes=scopes)
        return get_3legged_token(client_id, client_secret, scopes=scopes)

    if s.startswith("urn:adsk.objects:os.object:"):
        oss_bucket, oss_key = parse_oss_urn(s)
        active_tok = _default_token()
        try:
            return get_signed_s3_download_url(active_tok, oss_bucket, oss_key)
        except RuntimeError:
            if token is None and token_2legged is not None:
                tok_3lo = get_3legged_token(
                    client_id,
                    client_secret,
                    token_2legged=token_2legged,
                    scopes=scopes,
                )
                return get_signed_s3_download_url(tok_3lo, oss_bucket, oss_key)
            raise

    if s.startswith(("http://", "https://")) and "/projects/" not in s and "entityId=" not in s:
        return s

    active_tok = _default_token()
    try:
        version_data = fetch_dm_version_data(
            s,
            token=active_tok,
            auth=auth,
            client_id=client_id,
            client_secret=client_secret,
            scopes=scopes,
        )
    except RuntimeError as e:
        if token is None and token_2legged is not None and ("403" in str(e) or "401" in str(e)):
            active_tok = get_3legged_token(
                client_id,
                client_secret,
                token_2legged=token_2legged,
                scopes=scopes,
            )
            version_data = fetch_dm_version_data(
                s,
                token=active_tok,
                auth="3lo",
                client_id=client_id,
                client_secret=client_secret,
                scopes=scopes,
            )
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
    return get_signed_s3_download_url(active_tok, oss_bucket, oss_key)
