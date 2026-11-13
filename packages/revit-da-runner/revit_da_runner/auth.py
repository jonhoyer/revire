"""
Authentication and HTTP request helpers for `revit-da-runner`:
  - `os.environ` + OS keychain (`keyring`) credential lookup with inline interactive auto-prompt and `--configure`
  - 2-legged APS OAuth (`get_access_token`)
  - 3-legged APS OAuth (`get_3legged_token`, `refresh_3legged_token`) backed by persistent OSS state bucket (`omniscript-state-<hash>/token_cache.json`)
"""
import base64
import getpass
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

try:
    import keyring
except ImportError:
    keyring = None

from revit_wire.packaging import get_cache_root

APS_BASE_URL = "https://developer.api.autodesk.com"
DA_BASE_URL = f"{APS_BASE_URL}/da/us-east/v3"
OSS_BASE_URL = f"{APS_BASE_URL}/oss/v2"
DATA_V1_URL = f"{APS_BASE_URL}/data/v1"

DEFAULT_CALLBACK_URL = "http://localhost:8080/"
KEYRING_SERVICE = "revit-da-runner"
TOKEN_CACHE_OBJECT_KEY = "token_cache.json"


def _get_local_token_cache_path():
    return os.path.join(get_cache_root(), "token_cache.json")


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
    """Return True when running inside Azure Functions, CI, or when OMNI_HEADLESS=1."""
    return bool(
        os.environ.get("AZURE_FUNCTIONS_ENVIRONMENT")
        or os.environ.get("WEBSITE_SITE_NAME")
        or os.environ.get("OMNI_HEADLESS", "").strip().lower() in ("1", "true", "yes")
    )


def _keyring_get(key):
    if keyring is None:
        return None
    try:
        val = keyring.get_password(KEYRING_SERVICE, key)
        return val.strip() if val else None
    except Exception:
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
    OS native credential manager via `keyring`.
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
      3. OS native credential store (`keyring.get_password('revit-da-runner', ...)`)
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
        "or stored in your OS keychain via `revit-da-runner --configure`."
    )


def api_request(method, url, token=None, json_body=None, data=None, headers=None, retries=4):
    req_headers = {}
    if token:
        req_headers["Authorization"] = f"Bearer {token}"
    if headers:
        req_headers.update(headers)

    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
                if not raw:
                    return resp.status, None
                content_type = resp.headers.get("Content-Type", "")
                if "application/json" in content_type or "application/vnd.api+json" in content_type:
                    return resp.status, json.loads(raw.decode("utf-8"))
                try:
                    return resp.status, json.loads(raw.decode("utf-8"))
                except Exception:
                    return resp.status, raw
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            return e.code, err_body
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            if attempt < retries - 1:
                wait_s = 2 ** (attempt + 1)
                print(f"   [Network blip: {e}; retrying in {wait_s}s...]", file=sys.stderr)
                time.sleep(wait_s)
            else:
                raise


def get_access_token(client_id=None, client_secret=None):
    cid, csecret = resolve_aps_credentials(client_id, client_secret)
    print("1. Authenticating with APS OAuth v2 (2-legged)...")
    credentials = f"{cid}:{csecret}".encode("utf-8")
    b64_auth = base64.b64encode(credentials).decode("ascii")

    form_data = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "scope": "code:all data:write data:read bucket:create bucket:read bucket:delete",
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
    )
    if status != 200:
        raise RuntimeError(f"Failed to authenticate ({status}): {resp}")
    print("   Successfully obtained 2-legged access token.")
    return resp["access_token"]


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
    from .oss import ensure_state_bucket, upload_bytes_to_oss

    try:
        bucket_key = ensure_state_bucket(token_2legged, client_id)
        data_bytes = json.dumps(token_dict, indent=2).encode("utf-8")
        upload_bytes_to_oss(
            token_2legged,
            bucket_key,
            TOKEN_CACHE_OBJECT_KEY,
            data_bytes,
            label="3-legged OAuth token cache",
        )
    except Exception as e:
        print(f"   WARNING: Could not persist token cache to cloud storage: {e}", file=sys.stderr)


def _save_local_token_cache(token_dict):
    try:
        cache_path = _get_local_token_cache_path()
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(token_dict, f, indent=2)
    except OSError:
        pass


def _load_local_token_cache():
    try:
        cache_path = _get_local_token_cache_path()
        if os.path.isfile(cache_path):
            with open(cache_path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return None


def refresh_3legged_token(client_id, client_secret, refresh_token_str, token_2legged=None):
    """Exchange a 3-legged `refresh_token` for a new `access_token` + rotated `refresh_token`."""
    credentials = f"{client_id}:{client_secret}".encode("utf-8")
    b64_auth = base64.b64encode(credentials).decode("ascii")
    form_data = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token_str,
            "scope": "code:all data:read data:write",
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
    )
    if status != 200 or not isinstance(resp, dict) or "access_token" not in resp:
        raise RuntimeError(f"Failed to refresh 3-legged token ({status}): {resp}")

    resp["expires_at"] = time.time() + int(resp.get("expires_in", 3600))
    _save_local_token_cache(resp)

    tok_2lo = token_2legged or get_access_token(client_id, client_secret)
    _save_cloud_token_cache(tok_2lo, client_id, resp)
    return resp


def get_3legged_token(client_id=None, client_secret=None, callback_url=None, token_2legged=None, headless=None):
    """Obtain a 3-legged OAuth token with `code:all data:read data:write` scope."""
    env_token = os.environ.get("APS_THREE_LEGGED_TOKEN", "").strip()
    if env_token:
        print("   Using 3-legged token from APS_THREE_LEGGED_TOKEN.")
        return env_token

    cid, csecret = resolve_aps_credentials(client_id, client_secret)
    is_headless = is_headless_environment() if headless is None else bool(headless)
    tok_2lo = token_2legged or get_access_token(cid, csecret)

    cloud_cache = _load_cloud_token_cache(tok_2lo, cid)
    local_cache = _load_local_token_cache()

    cache = None
    local_is_newer = False
    if cloud_cache and local_cache:
        if local_cache.get("expires_at", 0) > cloud_cache.get("expires_at", 0):
            cache = local_cache
            local_is_newer = True
        else:
            cache = cloud_cache
            if cloud_cache.get("expires_at", 0) > local_cache.get("expires_at", 0):
                _save_local_token_cache(cloud_cache)
    elif local_cache:
        cache = local_cache
        local_is_newer = True
    elif cloud_cache:
        cache = cloud_cache
        _save_local_token_cache(cloud_cache)
    else:
        env_refresh = os.environ.get("APS_REFRESH_TOKEN", "").strip()
        if env_refresh:
            cache = {"refresh_token": env_refresh, "expires_at": 0}

    if cache:
        if cache.get("expires_at", 0) > time.time() + 120 and cache.get("access_token"):
            if local_is_newer:
                _save_cloud_token_cache(tok_2lo, cid, cache)
            print("   Using cached 3-legged OAuth token.")
            return cache["access_token"]

        if cache.get("refresh_token"):
            try:
                print("   Refreshing 3-legged OAuth token...")
                refreshed = refresh_3legged_token(
                    cid,
                    csecret,
                    cache["refresh_token"],
                    token_2legged=tok_2lo,
                )
                print("   Successfully refreshed and persisted 3-legged token.")
                return refreshed["access_token"]
            except Exception as e:
                if is_headless:
                    raise RuntimeError(
                        f"Headless 3-legged OAuth token refresh failed: {e}. "
                        "Run `revit-da-runner --sync-token` locally to re-authenticate and push a fresh token to cloud storage."
                    ) from e
                print(f"   Could not refresh cached token ({e}); starting interactive login...")

    if is_headless:
        raise RuntimeError(
            "No valid 3-legged OAuth token found in cloud storage or APS_REFRESH_TOKEN environment variable, "
            "and interactive browser login is disabled in headless/Azure mode. "
            "Run `revit-da-runner --sync-token` locally to push your 3-legged token to cloud storage."
        )

    redirect_uri = callback_url or os.environ.get("APS_CALLBACK_URL") or DEFAULT_CALLBACK_URL
    credentials = f"{cid}:{csecret}".encode("utf-8")
    b64_auth = base64.b64encode(credentials).decode("ascii")

    parsed_cb = urllib.parse.urlparse(redirect_uri)
    host = parsed_cb.hostname or "localhost"
    port = parsed_cb.port or 8080
    callback_path = parsed_cb.path or "/"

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
            if "code" in qs:
                auth_code_holder["code"] = qs["code"][0]
                body = (
                    b"<html><body><h2>revit-da-runner 3-Legged Authentication Successful!</h2>"
                    b"<p>You can close this browser tab and return to your terminal.</p></body></html>"
                )
                self.send_response(200)
            else:
                auth_code_holder["error"] = qs.get(
                    "error_description", qs.get("error", ["Unknown OAuth error"])
                )[0]
                body = f"<html><body><h2>Authentication Failed</h2><p>{auth_code_holder['error']}</p></body></html>".encode(
                    "utf-8"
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
            "scope": "code:all data:read data:write",
        }
    )
    authorize_url = f"{APS_BASE_URL}/authentication/v2/authorize?{auth_params}"

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    try:
        opener.open(f"https://idp.auth.autodesk.com/as/authorize?{auth_params}")
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location", "")
        if "request-error" in loc:
            raise RuntimeError(
                f"Autodesk rejected the 3-legged OAuth request (redirected to {loc}).\n"
                f"Please check https://aps.autodesk.com/myapps and verify that:\n"
                f"  1. Your APS Application type is 'Traditional Web App' (not 'Server-to-Server').\n"
                f"  2. Its Callback URL is set to '{redirect_uri}'."
            )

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
    )
    if status != 200:
        raise RuntimeError(f"Failed to exchange authorization code for 3-legged token ({status}): {resp}")

    resp["expires_at"] = time.time() + int(resp.get("expires_in", 3600))
    _save_local_token_cache(resp)
    _save_cloud_token_cache(tok_2lo, cid, resp)

    print("   Successfully obtained and cached 3-legged OAuth token (local + cloud).")
    return resp["access_token"]

