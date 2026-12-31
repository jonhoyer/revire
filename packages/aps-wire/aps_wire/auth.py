"""
Authentication and HTTP request helpers for `aps-wire`:
  - `os.environ` + OS keychain (`keyring`) credential lookup (`service='aps-wire'` with transparent
    fallback read from `'revit-da-runner'`), inline interactive auto-prompt, and `--configure`
  - Quiet 2-legged APS OAuth (`get_access_token`) with thread-safe in-memory `(client_id, scopes)` caching
  - App-scoped 3-legged APS OAuth (`get_3legged_token`, `refresh_3legged_token`) with configurable `scopes`
    (defaulting to ACC/Forma-safe `"data:read data:write"`), storing refresh tokens in OS `keyring`
    (`APS_3LO_REFRESH_<app_hash>`) and short-lived access tokens in `<cache_root>/token_cache_<app_hash>.json`,
    with explicit `--sync-token` cloud sharing to `omniscript-state-<app_hash>/token_cache.json`
  - High-level `aps_request(...)` and `get_aps_headers(...)` with relative APS path resolution, query `params`,
    idempotency-aware `429`/`5xx` retry backoff, and one-time `401 Unauthorized` token auto-refresh.
"""
import base64
import getpass
import hashlib
import html
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

try:
    import keyring
except ImportError:
    keyring = None

APS_BASE_URL = "https://developer.api.autodesk.com"
DA_BASE_URL = f"{APS_BASE_URL}/da/us-east/v3"
MD_BASE_URL = f"{APS_BASE_URL}/modelderivative/v2"
OSS_BASE_URL = f"{APS_BASE_URL}/oss/v2"
DATA_V1_URL = f"{APS_BASE_URL}/data/v1"

DEFAULT_CALLBACK_URL = "http://localhost:8080/"
KEYRING_SERVICE = "aps-wire"
LEGACY_KEYRING_SERVICES = ("revit-da-runner",)
TOKEN_CACHE_OBJECT_KEY = "token_cache.json"

DEFAULT_2LO_SCOPES = "data:read data:write bucket:create bucket:read"
DEFAULT_3LO_SCOPES = "data:read data:write"

_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "PUT", "DELETE", "OPTIONS"})
_2LO_CACHE_LOCK = threading.Lock()
_2LO_TOKEN_CACHE = {}


def _format_scopes(scopes, default=None):
    if scopes is None:
        raw = default or ""
    elif isinstance(scopes, (list, tuple, set, frozenset)):
        raw = " ".join(str(s).strip() for s in scopes if str(s).strip())
    else:
        raw = str(scopes).strip()
    if not raw and default:
        raw = default
    seen = []
    for tok in raw.split():
        if tok not in seen:
            seen.append(tok)
    return " ".join(seen)


def _scope_set(scopes):
    if not scopes:
        return frozenset()
    if isinstance(scopes, (list, tuple, set, frozenset)):
        return frozenset(str(s).strip() for s in scopes if str(s).strip())
    return frozenset(t for t in str(scopes).split() if t)


def clear_token_cache():
    """Clear the in-memory 2-legged OAuth access token cache."""
    with _2LO_CACHE_LOCK:
        _2LO_TOKEN_CACHE.clear()


def get_cache_root(override=None):
    """Return the persistent local cache root directory for `aps-wire`."""
    if override:
        root = os.path.abspath(override)
    elif os.environ.get("APS_WIRE_CACHE_DIR"):
        root = os.path.abspath(os.environ["APS_WIRE_CACHE_DIR"])
    elif os.environ.get("REVIT_WIRE_CACHE_DIR"):
        root = os.path.abspath(os.environ["REVIT_WIRE_CACHE_DIR"])
    elif sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
        root = os.path.join(base, "aps-wire", "cache")
    elif sys.platform == "darwin":
        root = os.path.expanduser("~/Library/Caches/aps-wire")
    else:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
        root = os.path.join(base, "aps-wire")
    os.makedirs(root, exist_ok=True)
    return root


def _get_legacy_cache_roots():
    if os.environ.get("APS_WIRE_CACHE_DIR") or os.environ.get("REVIT_WIRE_CACHE_DIR"):
        return []
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
        cand = os.path.join(base, "revit-wire", "cache")
    elif sys.platform == "darwin":
        cand = os.path.expanduser("~/Library/Caches/revit-wire")
    else:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
        cand = os.path.join(base, "revit-wire")
    return [cand] if os.path.isdir(cand) else []


def _app_short_hash(client_id):
    return hashlib.sha256(str(client_id).strip().encode("utf-8")).hexdigest()[:12]


def _get_legacy_unscoped_token_cache_path():
    return os.path.join(get_cache_root(), "token_cache.json")


def _get_local_token_cache_path(client_id):
    return os.path.join(get_cache_root(), f"token_cache_{_app_short_hash(client_id)}.json")


def _get_3lo_keyring_username(client_id):
    return f"APS_3LO_REFRESH_{_app_short_hash(client_id)}"


def load_dotenv(dotenv_path=None):
    """Load key=value pairs from `.env` if present (never overwrites existing `os.environ` keys)."""
    path = dotenv_path or os.path.join(os.getcwd(), ".env")
    if not path or not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except OSError:
        pass


def is_headless_environment():
    """Return True when running inside serverless hosts, CI, or when OMNI_HEADLESS=1."""
    return bool(
        os.environ.get("AZURE_FUNCTIONS_ENVIRONMENT")
        or os.environ.get("WEBSITE_SITE_NAME")
        or os.environ.get("OMNI_HEADLESS", "").strip().lower() in ("1", "true", "yes")
    )


def _keyring_get(key):
    if keyring is None:
        return None
    for service in (KEYRING_SERVICE, *LEGACY_KEYRING_SERVICES):
        try:
            val = keyring.get_password(service, key)
            if val and val.strip():
                return val.strip()
        except Exception:
            continue
    return None


def _keyring_set(key, value):
    if keyring is None:
        raise RuntimeError(
            "The 'keyring' package is required to store credentials in the OS keychain."
        )
    keyring.set_password(KEYRING_SERVICE, key, value.strip())


def configure_credentials(client_id=None, client_secret=None):
    """
    Prompt for (or store provided) `APS_CLIENT_ID` and `APS_CLIENT_SECRET` in the
    OS native credential manager via `keyring` (`service='aps-wire'`).
    """
    if not client_id:
        existing_id = _keyring_get("APS_CLIENT_ID") or ""
        prompt_id = (
            f"Enter APS_CLIENT_ID [{existing_id[:6]}...]: "
            if existing_id
            else "Enter APS_CLIENT_ID: "
        )
        entered_id = input(prompt_id).strip()
        client_id = entered_id or existing_id

    if not client_secret:
        entered_secret = getpass.getpass("Enter APS_CLIENT_SECRET: ").strip()
        if not entered_secret:
            entered_secret = _keyring_get("APS_CLIENT_SECRET") or ""
        client_secret = entered_secret

    if not client_id or not client_secret:
        raise ValueError("Both APS_CLIENT_ID and APS_CLIENT_SECRET are required.")

    _keyring_set("APS_CLIENT_ID", client_id)
    _keyring_set("APS_CLIENT_SECRET", client_secret)
    os.environ["APS_CLIENT_ID"] = client_id
    os.environ["APS_CLIENT_SECRET"] = client_secret
    print(f"Saved APS credentials to OS keychain (service='{KEYRING_SERVICE}').")
    return client_id, client_secret


def resolve_aps_credentials(client_id=None, client_secret=None, interactive=None):
    """
    Resolve `(client_id, client_secret)` in order:
      1. Explicit function arguments
      2. `os.environ` (`APS_CLIENT_ID`, `APS_CLIENT_SECRET`), with optional `.env` fallback
      3. OS native credential store (`keyring` service `'aps-wire'`, falling back to `'revit-da-runner'`)
      4. Interactive terminal prompt (`sys.stdin.isatty()`), saving to `keyring` for future runs.
    """
    load_dotenv()

    cid = (client_id or os.environ.get("APS_CLIENT_ID") or "").strip()
    csecret = (client_secret or os.environ.get("APS_CLIENT_SECRET") or "").strip()

    if cid == "your_aps_client_id_here":
        cid = ""

    if not cid:
        cid = _keyring_get("APS_CLIENT_ID") or ""
    if not csecret:
        csecret = _keyring_get("APS_CLIENT_SECRET") or ""

    if cid and csecret:
        return cid, csecret

    can_prompt = (
        (sys.stdin.isatty() and not is_headless_environment())
        if interactive is None
        else bool(interactive)
    )
    if can_prompt:
        print(
            "\nAPS credentials not found in environment or OS keychain. "
            "Please enter them once to save to your OS keychain:"
        )
        return configure_credentials(client_id=cid or None, client_secret=csecret or None)

    raise RuntimeError(
        "APS_CLIENT_ID and APS_CLIENT_SECRET must be set in environment variables "
        "or stored in your OS keychain via `aps-wire --configure`."
    )


def _compute_retry_delay(attempt, headers=None):
    if headers is not None:
        ra = headers.get("Retry-After")
        if ra is not None:
            try:
                return min(30.0, max(0.0, float(str(ra).strip())))
            except ValueError:
                pass
    return float(min(30, 2 ** (attempt + 1)))


def api_request(
    method,
    url,
    token=None,
    json_body=None,
    data=None,
    headers=None,
    retries=None,
    timeout=60,
    return_headers=False,
):
    """
    Execute an HTTP request against APS or S3/CloudFront.
    Idempotent methods (`GET`, `HEAD`, `PUT`, `DELETE`, `OPTIONS`) default to 4 attempts,
    retrying transient HTTP statuses (`429`, `502`, `503`, `504`, plus `500` on `GET`/`HEAD`)
    and transport drops with `Retry-After` / exponential backoff.
    Non-idempotent submissions and single-use credential exchanges (`POST`) default to 1 attempt.
    When `return_headers=True`, returns `(status, body, response_headers)`.
    """
    upper_method = str(method).upper()
    is_idempotent = upper_method in _IDEMPOTENT_METHODS
    max_attempts = (4 if is_idempotent else 1) if retries is None else max(1, int(retries))

    req_headers = {}
    if token:
        req_headers["Authorization"] = f"Bearer {token}"
    if headers:
        req_headers.update(headers)

    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    for attempt in range(max_attempts):
        req = urllib.request.Request(url, data=data, headers=req_headers, method=upper_method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp_hdrs = resp.headers
                raw = resp.read()
                if not raw:
                    parsed = None
                else:
                    content_type = resp_hdrs.get("Content-Type", "")
                    if "application/json" in content_type or "application/vnd.api+json" in content_type:
                        parsed = json.loads(raw.decode("utf-8"))
                    else:
                        try:
                            parsed = json.loads(raw.decode("utf-8"))
                        except Exception:
                            parsed = raw
                return (resp.status, parsed, resp_hdrs) if return_headers else (resp.status, parsed)
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            err_hdrs = getattr(e, "headers", None)
            retryable_status = e.code in (429, 502, 503, 504) or (
                e.code == 500 and upper_method in ("GET", "HEAD")
            )
            if is_idempotent and retryable_status and attempt < max_attempts - 1:
                wait_s = _compute_retry_delay(attempt, err_hdrs)
                print(
                    f"   [HTTP {e.code} on {upper_method} {url}; retrying in {wait_s}s...]",
                    file=sys.stderr,
                )
                time.sleep(wait_s)
                continue
            return (e.code, err_body, err_hdrs) if return_headers else (e.code, err_body)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            if is_idempotent and attempt < max_attempts - 1:
                wait_s = _compute_retry_delay(attempt)
                print(f"   [Network blip: {e}; retrying in {wait_s}s...]", file=sys.stderr)
                time.sleep(wait_s)
            else:
                raise


def get_access_token(client_id=None, client_secret=None, scopes=None, force_refresh=False):
    """
    Obtain a 2-legged APS OAuth v2 access token (cached in memory per `(client_id, scopes)`
    until 60 seconds before expiry).
    """
    cid, csecret = resolve_aps_credentials(client_id, client_secret)
    resolved_scopes = _format_scopes(scopes, default=DEFAULT_2LO_SCOPES)
    cache_key = (cid, _scope_set(resolved_scopes))

    if not force_refresh:
        with _2LO_CACHE_LOCK:
            cached = _2LO_TOKEN_CACHE.get(cache_key)
            if cached and cached.get("expires_at", 0) > time.time() + 60:
                return cached["access_token"]

    credentials = f"{cid}:{csecret}".encode("utf-8")
    b64_auth = base64.b64encode(credentials).decode("ascii")

    form_data = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "scope": resolved_scopes,
        }
    ).encode("utf-8")

    status, resp = api_request(
        "POST",
        f"{APS_BASE_URL}/authentication/v2/token",
        data=form_data,
        headers={
            "Authorization": f"Basic {b64_auth}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        retries=1,
    )
    if status != 200 or not isinstance(resp, dict) or "access_token" not in resp:
        raise RuntimeError(f"Failed to authenticate ({status}): {resp}")

    access_token = resp["access_token"]
    expires_in = int(resp.get("expires_in", 3600))
    with _2LO_CACHE_LOCK:
        _2LO_TOKEN_CACHE[cache_key] = {
            "access_token": access_token,
            "expires_at": time.time() + expires_in,
        }
    return access_token


def _load_cloud_token_cache(token_2legged, client_id):
    from .oss import ensure_state_bucket

    try:
        bucket_key = ensure_state_bucket(token_2legged, client_id)
        encoded_key = urllib.parse.quote(TOKEN_CACHE_OBJECT_KEY, safe="")
        status, sign_resp = api_request(
            "GET",
            f"{OSS_BASE_URL}/buckets/{bucket_key}/objects/{encoded_key}/signeds3download",
            token=token_2legged,
        )
        if status != 200 or not isinstance(sign_resp, dict) or "url" not in sign_resp:
            return None
        dl_status, dl_body = api_request("GET", sign_resp["url"])
        if dl_status != 200 or not dl_body:
            return None
        if isinstance(dl_body, dict):
            return dl_body
        if isinstance(dl_body, bytes):
            return json.loads(dl_body.decode("utf-8"))
        if isinstance(dl_body, str):
            return json.loads(dl_body)
    except Exception:
        pass
    return None


def _save_cloud_token_cache(token_2legged, client_id, token_dict):
    """Persist `token_dict` (requiring a usable `refresh_token`) to the app's OSS state bucket, propagating errors."""
    from .oss import ensure_state_bucket, upload_bytes_to_oss

    refresh_tok = (token_dict or {}).get("refresh_token")
    if not refresh_tok or not str(refresh_tok).strip():
        raise RuntimeError(
            "Cannot sync 3-legged OAuth token to cloud storage because no refresh_token is available."
        )

    bucket_key = ensure_state_bucket(token_2legged, client_id)
    data_bytes = json.dumps(token_dict, indent=2).encode("utf-8")
    upload_bytes_to_oss(
        token_2legged,
        bucket_key,
        TOKEN_CACHE_OBJECT_KEY,
        data_bytes,
        label="3-legged OAuth token cache",
    )


def _write_restricted_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    try:
        fd = os.open(path, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        if os.name != "nt":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    except OSError:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)


def _save_local_token_cache(client_id, token_dict):
    """
    Save the app-scoped 3LO credential locally:
      - Refresh token is stored ONLY in OS `keyring` (`APS_3LO_REFRESH_<app_hash>`).
      - Short-lived `access_token` + `expires_at` + `scopes` (without `refresh_token`) go in `token_cache_<app_hash>.json`.
      - Only when `keyring` is unavailable does the app-scoped file store `refresh_token` (with owner-only permissions and a notice).
    """
    cache_path = _get_local_token_cache_path(client_id)
    refresh_tok = str((token_dict or {}).get("refresh_token") or "").strip()
    keyring_stored = False

    if refresh_tok:
        try:
            _keyring_set(_get_3lo_keyring_username(client_id), refresh_tok)
            keyring_stored = True
        except Exception as kr_exc:
            print(
                f"WARNING: OS keychain unavailable ({kr_exc}); falling back to app-scoped token file '{cache_path}'.",
                file=sys.stderr,
            )

    file_payload = {
        k: v
        for k, v in (token_dict or {}).items()
        if k != "refresh_token" or not keyring_stored
    }
    try:
        _write_restricted_json(cache_path, file_payload)
    except OSError:
        pass


def _load_local_token_cache(client_id):
    """
    Load the app-scoped 3LO credential for `client_id` from `token_cache_<app_hash>.json`
    (with fallback read from legacy `revit-wire` cache root when unconfigured) combined with
    `keyring`'s `APS_3LO_REFRESH_<app_hash>`.
    Never reads or migrates an unscoped legacy `token_cache.json`.
    """
    filename = f"token_cache_{_app_short_hash(client_id)}.json"
    candidate_paths = [_get_local_token_cache_path(client_id)]
    for legacy_root in _get_legacy_cache_roots():
        legacy_cand = os.path.join(legacy_root, filename)
        if legacy_cand not in candidate_paths:
            candidate_paths.append(legacy_cand)

    data = {}
    for cache_path in candidate_paths:
        if os.path.isfile(cache_path):
            try:
                with open(cache_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    data.update(loaded)
                    break
            except Exception:
                continue

    kr_refresh = _keyring_get(_get_3lo_keyring_username(client_id))
    if kr_refresh:
        data["refresh_token"] = kr_refresh

    if data:
        return data

    legacy_path = _get_legacy_unscoped_token_cache_path()
    if os.path.isfile(legacy_path):
        print(
            f"NOTE: Ignoring legacy unscoped '{legacy_path}' with unknown app ownership; fresh sign-in is required for client_id '{str(client_id)[:6]}...'.",
            file=sys.stderr,
        )
    return None


def refresh_3legged_token(
    client_id,
    client_secret,
    refresh_token_str,
    token_2legged=None,
    sync_to_cloud=False,
    save_local=True,
    scopes=None,
):
    """Exchange a single-use 3-legged `refresh_token` for a new `access_token` + rotated `refresh_token`."""
    resolved_scopes = _format_scopes(scopes, default=DEFAULT_3LO_SCOPES)
    credentials = f"{client_id}:{client_secret}".encode("utf-8")
    b64_auth = base64.b64encode(credentials).decode("ascii")
    form_data = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token_str,
            "scope": resolved_scopes,
        }
    ).encode("utf-8")

    status, resp = api_request(
        "POST",
        f"{APS_BASE_URL}/authentication/v2/token",
        data=form_data,
        headers={
            "Authorization": f"Basic {b64_auth}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        retries=1,
    )
    if status != 200 or not isinstance(resp, dict) or "access_token" not in resp:
        raise RuntimeError(f"Failed to refresh 3-legged token ({status}): {resp}")

    resp["expires_at"] = time.time() + int(resp.get("expires_in", 3600))
    resp["scopes"] = _format_scopes(resp.get("scope") or resolved_scopes)
    if not resp.get("refresh_token"):
        resp["refresh_token"] = refresh_token_str

    if save_local:
        _save_local_token_cache(client_id, resp)

    if sync_to_cloud:
        tok_2lo = token_2legged or get_access_token(client_id, client_secret)
        _save_cloud_token_cache(tok_2lo, client_id, resp)

    return resp


def get_3legged_token(
    client_id=None,
    client_secret=None,
    callback_url=None,
    token_2legged=None,
    headless=None,
    sync_to_cloud=False,
    scopes=None,
    force_refresh=False,
):
    """
    Obtain a 3-legged OAuth token with `scopes` (defaulting to `"data:read data:write"`).
    - Ordinary desktop runs (`headless=False, sync_to_cloud=False`) stay strictly local (app-scoped `keyring` + cache file).
    - If a cached 3LO token has a narrower recorded scope grant than `scopes`, desktop runs prompt a one-time browser
      re-login requesting the union of scopes so wider grants persist seamlessly across calls.
    - Explicit `--sync-token` (`sync_to_cloud=True`) requires a refresh-capable credential and persists it to OSS.
    - Headless runs (`headless=True`) read and rotate the app's refresh token in `omniscript-state-<app_hash>/token_cache.json`.
    """
    resolved_scopes = _format_scopes(scopes, default=DEFAULT_3LO_SCOPES)
    requested_set = _scope_set(resolved_scopes)

    env_token = os.environ.get("APS_THREE_LEGGED_TOKEN", "").strip()
    if env_token and not sync_to_cloud and not force_refresh:
        return env_token

    cid, csecret = resolve_aps_credentials(client_id, client_secret)
    is_headless = is_headless_environment() if headless is None else bool(headless)

    if is_headless:
        tok_2lo = token_2legged or get_access_token(cid, csecret)
        cache = _load_cloud_token_cache(tok_2lo, cid)
        if not cache:
            env_refresh = os.environ.get("APS_REFRESH_TOKEN", "").strip()
            if env_refresh:
                cache = {"refresh_token": env_refresh, "expires_at": 0}
        if cache:
            cached_scopes_str = _format_scopes(cache.get("scopes") or cache.get("scope"))
            granted_set = _scope_set(cached_scopes_str) if cached_scopes_str else None
            if granted_set is not None and not (requested_set <= granted_set):
                raise RuntimeError(
                    f"Headless 3-legged OAuth token only grants scopes '{cached_scopes_str}', "
                    f"which does not cover requested scopes '{resolved_scopes}'. "
                    f"Run `aps-wire --sync-token --scopes \"{resolved_scopes}\"` locally to push a wider token to cloud storage."
                )

            if (
                not force_refresh
                and not sync_to_cloud
                and cache.get("expires_at", 0) > time.time() + 120
                and cache.get("access_token")
            ):
                return cache["access_token"]
            if cache.get("refresh_token"):
                refresh_scope_str = cached_scopes_str if granted_set else resolved_scopes
                try:
                    refreshed = refresh_3legged_token(
                        cid,
                        csecret,
                        cache["refresh_token"],
                        token_2legged=tok_2lo,
                        sync_to_cloud=True,
                        save_local=False,
                        scopes=refresh_scope_str,
                    )
                    return refreshed["access_token"]
                except Exception as e:
                    raise RuntimeError(
                        f"Headless 3-legged OAuth token refresh failed: {e}. "
                        "Run `aps-wire --sync-token` (or `revit-da-runner --sync-token`) locally to re-authenticate and push a fresh token to cloud storage."
                    ) from e

        raise RuntimeError(
            "No valid 3-legged OAuth token found in cloud storage or APS_REFRESH_TOKEN environment variable, "
            "and interactive browser login is disabled in headless mode. "
            "Run `aps-wire --sync-token` (or `revit-da-runner --sync-token`) locally to push your 3-legged token to cloud storage."
        )

    # Desktop mode: read ONLY local app-scoped cache (never read cloud cache on desktop)
    cache = _load_local_token_cache(cid)
    if not cache:
        env_refresh = os.environ.get("APS_REFRESH_TOKEN", "").strip()
        if env_refresh:
            cache = {"refresh_token": env_refresh, "expires_at": 0}

    cached_scopes_str = ""
    if cache:
        cached_scopes_str = _format_scopes(cache.get("scopes") or cache.get("scope"))
        granted_set = _scope_set(cached_scopes_str) if cached_scopes_str else None
        scopes_satisfied = (granted_set is None) or (requested_set <= granted_set)

        has_valid_access = (
            not force_refresh
            and cache.get("expires_at", 0) > time.time() + 120
            and bool(cache.get("access_token"))
        )
        has_refresh = bool(cache.get("refresh_token"))

        if scopes_satisfied and has_valid_access and (not sync_to_cloud or has_refresh):
            if sync_to_cloud:
                tok_2lo = token_2legged or get_access_token(cid, csecret)
                _save_cloud_token_cache(tok_2lo, cid, cache)
            return cache["access_token"]

        if scopes_satisfied and has_refresh:
            refresh_scope_str = cached_scopes_str if granted_set else resolved_scopes
            try:
                tok_2lo = (
                    (token_2legged or get_access_token(cid, csecret))
                    if sync_to_cloud
                    else token_2legged
                )
                refreshed = refresh_3legged_token(
                    cid,
                    csecret,
                    cache["refresh_token"],
                    token_2legged=tok_2lo,
                    sync_to_cloud=sync_to_cloud,
                    save_local=True,
                    scopes=refresh_scope_str,
                )
                return refreshed["access_token"]
            except Exception as e:
                if sync_to_cloud and not sys.stdin.isatty():
                    raise
                print(
                    f"   Could not refresh cached 3-legged token ({e}); starting interactive login...",
                    file=sys.stderr,
                )

    if sync_to_cloud and env_token and not sys.stdin.isatty():
        raise RuntimeError(
            "APS_THREE_LEGGED_TOKEN provides an access token only and cannot satisfy `--sync-token` "
            "without a refresh token or interactive browser login."
        )

    login_scopes = (
        _format_scopes(f"{cached_scopes_str} {resolved_scopes}")
        if cached_scopes_str
        else resolved_scopes
    )
    redirect_uri = callback_url or os.environ.get("APS_CALLBACK_URL") or DEFAULT_CALLBACK_URL
    credentials = f"{cid}:{csecret}".encode("utf-8")
    b64_auth = base64.b64encode(credentials).decode("ascii")

    parsed_cb = urllib.parse.urlparse(redirect_uri)
    host = parsed_cb.hostname or "localhost"
    port = parsed_cb.port or 8080
    callback_path = parsed_cb.path or "/"

    oauth_state = secrets.token_urlsafe(24)
    auth_code_holder = {"code": None, "error": None}

    class _OAuthCallbackHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != callback_path:
                self.send_response(404)
                self.end_headers()
                return

            qs = urllib.parse.parse_qs(parsed.query)
            returned_state = qs.get("state", [None])[0]
            if returned_state != oauth_state:
                auth_code_holder["error"] = "Invalid or missing OAuth state parameter."
                safe_err = html.escape(auth_code_holder["error"])
                body = (
                    f"<html><body><h2>Authentication Failed</h2><p>{safe_err}</p></body></html>".encode(
                        "utf-8"
                    )
                )
                self.send_response(400)
            elif "code" in qs:
                auth_code_holder["code"] = qs["code"][0]
                body = (
                    b"<html><body><h2>APS 3-Legged Authentication Successful!</h2>"
                    b"<p>You can close this browser tab and return to your terminal.</p></body></html>"
                )
                self.send_response(200)
            else:
                raw_err = qs.get(
                    "error_description", qs.get("error", ["Unknown OAuth error"])
                )[0]
                auth_code_holder["error"] = str(raw_err)
                safe_err = html.escape(auth_code_holder["error"])
                body = (
                    f"<html><body><h2>Authentication Failed</h2><p>{safe_err}</p></body></html>".encode(
                        "utf-8"
                    )
                )
                self.send_response(400)

            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    auth_params = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": cid,
            "redirect_uri": redirect_uri,
            "scope": login_scopes,
            "state": oauth_state,
        }
    )
    authorize_url = f"{APS_BASE_URL}/authentication/v2/authorize?{auth_params}"

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    try:
        opener.open(f"https://idp.auth.autodesk.com/as/authorize?{auth_params}", timeout=10)
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location", "")
        if "request-error" in loc:
            raise RuntimeError(
                f"Autodesk rejected the 3-legged OAuth request (redirected to {loc}).\n"
                f"Please check https://aps.autodesk.com/myapps and verify that:\n"
                f"  1. Your APS Application type is 'Traditional Web App' (not 'Server-to-Server').\n"
                f"  2. Its Callback URL is set to '{redirect_uri}'."
            )
    except (urllib.error.URLError, TimeoutError, OSError):
        pass

    print("\n   [3-Legged Auth] Opening browser for Autodesk login (Press Ctrl+C to abort)...")
    print(f"   Authorize URL: {authorize_url}\n")

    server = HTTPServer((host, port), _OAuthCallbackHandler)
    server.timeout = 0.5
    webbrowser.open(authorize_url)

    deadline = time.time() + 300
    try:
        while auth_code_holder["code"] is None and auth_code_holder["error"] is None:
            if time.time() > deadline:
                raise TimeoutError("Timed out waiting for 3-legged OAuth login in the browser.")
            server.handle_request()
    finally:
        server.server_close()

    if auth_code_holder["error"] or not auth_code_holder["code"]:
        raise RuntimeError(f"3-legged OAuth authorization failed: {auth_code_holder['error']}")

    form_data = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": auth_code_holder["code"],
            "redirect_uri": redirect_uri,
        }
    ).encode("utf-8")

    status, resp = api_request(
        "POST",
        f"{APS_BASE_URL}/authentication/v2/token",
        data=form_data,
        headers={
            "Authorization": f"Basic {b64_auth}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        retries=1,
    )
    if status != 200 or not isinstance(resp, dict) or "access_token" not in resp:
        raise RuntimeError(
            f"Failed to exchange authorization code for 3-legged token ({status}): {resp}"
        )

    resp["expires_at"] = time.time() + int(resp.get("expires_in", 3600))
    resp["scopes"] = _format_scopes(resp.get("scope") or login_scopes)
    _save_local_token_cache(cid, resp)

    if sync_to_cloud:
        if not resp.get("refresh_token"):
            raise RuntimeError(
                "3-legged OAuth response did not include a refresh_token to persist for `--sync-token`."
            )
        tok_2lo = token_2legged or get_access_token(cid, csecret)
        _save_cloud_token_cache(tok_2lo, cid, resp)

    return resp["access_token"]


def get_aps_headers(
    auth="3lo",
    scopes=None,
    token=None,
    client_id=None,
    client_secret=None,
    extra_headers=None,
    force_refresh=False,
):
    """
    Build an HTTP headers dictionary containing `Authorization: Bearer <token>`
    for 3-legged (`auth="3lo"`, default) or 2-legged (`auth="2lo"`) APS API requests.
    """
    bearer = token
    if bearer is None and auth is not None:
        mode = str(auth).strip().lower()
        if mode in ("", "none", "false"):
            bearer = None
        elif mode in ("3lo", "3legged", "three_legged"):
            bearer = get_3legged_token(
                client_id=client_id,
                client_secret=client_secret,
                scopes=scopes,
                force_refresh=force_refresh,
            )
        elif mode in ("2lo", "2legged", "two_legged"):
            bearer = get_access_token(
                client_id=client_id,
                client_secret=client_secret,
                scopes=scopes,
                force_refresh=force_refresh,
            )
        else:
            raise ValueError(
                f"Unsupported auth mode: {auth!r}. Expected '3lo', '2lo', or None."
            )

    hdrs = {}
    if bearer:
        hdrs["Authorization"] = f"Bearer {bearer}"
    if extra_headers:
        hdrs.update(extra_headers)
    return hdrs


def _build_aps_url(url_or_path, params=None):
    if not url_or_path or not isinstance(url_or_path, str):
        raise ValueError("url_or_path must be a non-empty URL or APS endpoint path string.")
    raw = url_or_path.strip()
    if raw.startswith(("http://", "https://")):
        full_url = raw
    else:
        full_url = f"{APS_BASE_URL}/{raw.lstrip('/')}"

    if params:
        clean_params = {k: v for k, v in params.items() if v is not None}
        if clean_params:
            query_str = urllib.parse.urlencode(clean_params, doseq=True)
            sep = "&" if "?" in full_url else "?"
            full_url = f"{full_url}{sep}{query_str}"
    return full_url


def aps_request(
    method,
    url_or_path,
    params=None,
    json_body=None,
    data=None,
    headers=None,
    auth="3lo",
    scopes=None,
    token=None,
    client_id=None,
    client_secret=None,
    retries=None,
    timeout=60,
    return_headers=False,
):
    """
    One-call APS HTTP request helper:
      - Accepts relative APS paths (`'/construction/issues/v1/...'`) or full URLs.
      - Encodes optional `params={...}` query parameters and `json_body={...}`.
      - Authenticates via `auth='3lo'` (default) or `auth='2lo'` using OS keychain / env credentials.
      - Automatically refreshes a cached token and retries once on `401 Unauthorized`.
      - When `return_headers=True`, returns `(status, body, response_headers)`.
    """
    full_url = _build_aps_url(url_or_path, params=params)
    caller_has_auth_hdr = bool(
        headers and any(str(k).lower() == "authorization" for k in headers)
    )
    auth_mode = None if auth is None else str(auth).strip().lower()
    managed_auth = (
        token is None
        and not caller_has_auth_hdr
        and auth_mode not in (None, "", "none", "false")
    )

    req_headers = (
        dict(headers or {})
        if (token is not None or caller_has_auth_hdr)
        else get_aps_headers(
            auth=auth,
            scopes=scopes,
            client_id=client_id,
            client_secret=client_secret,
            extra_headers=headers,
            force_refresh=False,
        )
    )

    extra_kw = {"return_headers": True} if return_headers else {}
    res = api_request(
        method,
        full_url,
        token=token,
        json_body=json_body,
        data=data,
        headers=req_headers,
        retries=retries,
        timeout=timeout,
        **extra_kw,
    )

    if res[0] == 401 and managed_auth:
        if auth_mode in ("3lo", "3legged", "three_legged") and os.environ.get(
            "APS_THREE_LEGGED_TOKEN", ""
        ).strip():
            return res
        refreshed_headers = get_aps_headers(
            auth=auth,
            scopes=scopes,
            client_id=client_id,
            client_secret=client_secret,
            extra_headers=headers,
            force_refresh=True,
        )
        res = api_request(
            method,
            full_url,
            token=None,
            json_body=json_body,
            data=data,
            headers=refreshed_headers,
            retries=retries,
            timeout=timeout,
            **extra_kw,
        )

    return res
