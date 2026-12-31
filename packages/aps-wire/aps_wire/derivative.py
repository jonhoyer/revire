"""
Foundational APS Model Derivative v2 wire primitives:
  - Idempotent unpadded URL-safe Base64 URN encoding/decoding (`encode_derivative_urn`, `decode_derivative_urn`)
  - Regional endpoint & header resolution (`infer_derivative_region`, `get_derivative_base_path`)
  - CloudFront `signedcookies` handshake + `Set-Cookie` -> `Cookie:` binary download transport
    (`get_signed_derivative_download`, `download_derivative_bytes`, `download_derivative`)
"""
import base64
import binascii
import json
import os
import urllib.parse

from .auth import MD_BASE_URL, api_request, aps_request

_REGION_ALIASES = {
    "EU": "EMEA",
    "APAC": "AUS",
}


def decode_derivative_urn(urn):
    """
    Decode a Base64 / URL-safe Base64 Model Derivative URN back into its raw `'urn:...'` string.
    Idempotent if `urn` is already a raw `'urn:...'` string.
    """
    if not isinstance(urn, str) or not urn.strip():
        raise ValueError("urn must be a non-empty APS URN or base64-encoded URN string.")
    s = urn.strip()
    if s.startswith("urn:"):
        return s

    normalized = s.replace("+", "-").replace("/", "_").rstrip("=")
    padded = normalized + ("=" * (-len(normalized) % 4))
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(
            f"Expected an APS URN ('urn:...') or base64-encoded URN, got: {urn!r}"
        ) from exc

    if not decoded.startswith("urn:"):
        raise ValueError(
            f"Decoded value does not start with 'urn:': {urn!r}"
        )
    return decoded


def encode_derivative_urn(urn):
    """
    Encode a raw APS URN (`'urn:adsk...'`) into the unpadded URL-safe Base64 format
    required by APS Model Derivative v2 endpoints.
    Idempotent if `urn` is already Base64 / Base64url-encoded.
    """
    raw_urn = decode_derivative_urn(urn)
    return base64.urlsafe_b64encode(raw_urn.encode("utf-8")).decode("ascii").rstrip("=")


def infer_derivative_region(urn=None, region=None):
    """
    Resolve the canonical APS Model Derivative region code (`'US'`, `'EMEA'`, `'AUS'`, `'CAN'`,
    `'DEU'`, `'GBR'`, `'IND'`, `'JPN'`), normalizing `'EU'` -> `'EMEA'` and `'APAC'` -> `'AUS'`,
    or inferring `'EMEA'` / `'AUS'` from `wipemea` / `wipapac` / `wipaus` in `urn`.
    """
    if region is not None and str(region).strip():
        reg = str(region).strip().upper()
        return _REGION_ALIASES.get(reg, reg)

    if urn:
        try:
            raw_low = decode_derivative_urn(urn).lower()
        except ValueError:
            raw_low = str(urn).lower()
        if "wipemea" in raw_low:
            return "EMEA"
        if "wipapac" in raw_low or "wipaus" in raw_low:
            return "AUS"

    return "US"


def get_derivative_base_path(region=None, urn=None):
    """
    Return the relative APS Model Derivative v2 `designdata` path prefix for `region` / `urn`:
      - `'EMEA'` / `'EU'` -> `'/modelderivative/v2/regions/eu/designdata'`
      - `'AUS'` / `'APAC'` -> `'/modelderivative/v2/regions/aus/designdata'`
      - `'US'` (and other regions paired with the `region` HTTP header) -> `'/modelderivative/v2/designdata'`
    """
    reg = infer_derivative_region(urn=urn, region=region)
    if reg == "EMEA":
        return "/modelderivative/v2/regions/eu/designdata"
    if reg == "AUS":
        return "/modelderivative/v2/regions/aus/designdata"
    return "/modelderivative/v2/designdata"


def _extract_cookie_header(resp_headers):
    if resp_headers is None:
        return ""
    if hasattr(resp_headers, "get_all"):
        raw_cookies = resp_headers.get_all("Set-Cookie") or []
    elif isinstance(resp_headers, dict):
        val = resp_headers.get("Set-Cookie") or resp_headers.get("set-cookie")
        if isinstance(val, (list, tuple)):
            raw_cookies = list(val)
        elif val:
            raw_cookies = [val]
        else:
            raw_cookies = []
    else:
        raw_cookies = []

    pairs = []
    for item in raw_cookies:
        pair = str(item).split(";", 1)[0].strip()
        if pair and "=" in pair:
            pairs.append(pair)
    return "; ".join(pairs)


def get_signed_derivative_download(
    urn,
    derivative_urn,
    *,
    region=None,
    token=None,
    auth="3lo",
    client_id=None,
    client_secret=None,
    scopes=None,
):
    """
    Exchange an APS token for a CloudFront download URL and signed cookie headers via
    `GET .../designdata/{urn}/manifest/{derivativeUrn}/signedcookies?useCdn=true`.

    Returns `{"url": str, "cookies": str, "headers": dict, "etag": str | None, "size": int | None}`.
    """
    if not isinstance(derivative_urn, str) or not derivative_urn.strip():
        raise ValueError("derivative_urn must be a non-empty derivative URN string.")

    encoded_urn = encode_derivative_urn(urn)
    encoded_deriv = urllib.parse.quote(derivative_urn.strip(), safe="")
    resolved_region = infer_derivative_region(urn=urn, region=region)
    base_path = get_derivative_base_path(region=resolved_region)
    extra_headers = {"region": resolved_region} if resolved_region != "US" else None

    status, sign_resp, resp_headers = aps_request(
        "GET",
        f"{base_path}/{encoded_urn}/manifest/{encoded_deriv}/signedcookies",
        params={"useCdn": "true"},
        headers=extra_headers,
        auth=auth,
        scopes=scopes,
        token=token,
        client_id=client_id,
        client_secret=client_secret,
        return_headers=True,
    )
    if status != 200 or not isinstance(sign_resp, dict) or "url" not in sign_resp:
        raise RuntimeError(
            f"Failed to obtain signed CloudFront cookies for derivative '{derivative_urn}' ({status}): {sign_resp}"
        )

    cookie_str = _extract_cookie_header(resp_headers)
    return {
        "url": sign_resp["url"],
        "cookies": cookie_str,
        "headers": {"Cookie": cookie_str} if cookie_str else {},
        "etag": sign_resp.get("etag"),
        "size": sign_resp.get("size"),
    }


def download_derivative_bytes(
    urn,
    derivative_urn,
    *,
    region=None,
    token=None,
    auth="3lo",
    client_id=None,
    client_secret=None,
    scopes=None,
    timeout=300,
):
    """
    Download a Model Derivative output artifact (`derivative_urn`) from CloudFront into memory
    using `signedcookies` and return raw `bytes`.
    """
    signed = get_signed_derivative_download(
        urn,
        derivative_urn,
        region=region,
        token=token,
        auth=auth,
        client_id=client_id,
        client_secret=client_secret,
        scopes=scopes,
    )
    dl_status, dl_body = api_request(
        "GET",
        signed["url"],
        headers=signed["headers"],
        timeout=timeout,
    )
    if dl_status != 200:
        raise RuntimeError(
            f"Failed to download derivative from CloudFront ({dl_status}): {dl_body}"
        )

    if isinstance(dl_body, (dict, list)):
        return json.dumps(dl_body, indent=2).encode("utf-8")
    if isinstance(dl_body, str):
        return dl_body.encode("utf-8")
    return dl_body if dl_body is not None else b""


def download_derivative(
    urn,
    derivative_urn,
    destination_path,
    *,
    region=None,
    token=None,
    auth="3lo",
    client_id=None,
    client_secret=None,
    scopes=None,
    timeout=300,
    verbose=False,
):
    """
    Download a Model Derivative output artifact (`derivative_urn`) to `destination_path`
    and return the downloaded `bytes`.
    """
    if verbose:
        print(f"   Downloading derivative '{derivative_urn}' -> '{destination_path}'...")
    raw_bytes = download_derivative_bytes(
        urn,
        derivative_urn,
        region=region,
        token=token,
        auth=auth,
        client_id=client_id,
        client_secret=client_secret,
        scopes=scopes,
        timeout=timeout,
    )
    parent = os.path.dirname(os.path.abspath(destination_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(destination_path, "wb") as f:
        f.write(raw_bytes)
    if verbose:
        print(f"   Saved derivative to: {destination_path} ({len(raw_bytes)} bytes)")
    return raw_bytes


__all__ = [
    "MD_BASE_URL",
    "decode_derivative_urn",
    "download_derivative",
    "download_derivative_bytes",
    "encode_derivative_urn",
    "get_derivative_base_path",
    "get_signed_derivative_download",
    "infer_derivative_region",
]
