"""
Unit and mocked integration tests for `revit-da-runner`:
  - `os.environ` + `keyring` credential resolution, inline interactive auto-prompt, and `--configure`
  - App-scoped, keychain-first 3LO token caching, OAuth `state` validation, HTML escaping, and explicit `--sync-token`
  - Idempotency-aware HTTP retries (`GET` backoff vs single-attempt `POST /workitems` and token exchanges)
  - AppBundle `[bundle:<sha12>]` freshness marker & stale-bundle warning
  - Content-addressed (SHA-256) OSS caching for scripts, local `.rvt` models, extra files, and dependency layers
  - Per-run `<Downloads>/revit-da-<run_id>/` output directories, explicit `-o`, and `--no-download` validation
"""
import io
import json
import os
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from unittest.mock import patch

import pytest

import aps_wire
from aps_wire import auth as aps_auth, oss as aps_oss
import revit_da_runner as da_runner
from revit_da_runner import (
    aps_request,
    auth,
    cli_main,
    da,
    ensure_dependencies_layer,
    ensure_oss_file_cached,
    ensure_oss_script_cached,
    get_aps_headers,
    get_bundle_zip_path,
    oss,
    parse_acc_url,
    pipeline,
    resolve_aps_credentials,
    resolve_output_model_path,
)


@pytest.fixture(autouse=True)
def _clear_aps_caches():
    da_runner.clear_token_cache()
    aps_oss._STATE_BUCKET_READY.clear()
    yield
    da_runner.clear_token_cache()
    aps_oss._STATE_BUCKET_READY.clear()


def _pick_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_resolve_aps_credentials_from_env_and_keyring(monkeypatch):
    monkeypatch.delenv("APS_CLIENT_ID", raising=False)
    monkeypatch.delenv("APS_CLIENT_SECRET", raising=False)

    store = {"APS_CLIENT_ID": "key_id_123", "APS_CLIENT_SECRET": "key_sec_456"}
    monkeypatch.setattr(aps_auth, "_keyring_get", lambda k: store.get(k))
    monkeypatch.setattr(aps_auth, "load_dotenv", lambda *a, **kw: None)

    cid, csecret = resolve_aps_credentials(interactive=False)
    assert (cid, csecret) == ("key_id_123", "key_sec_456")

    monkeypatch.setenv("APS_CLIENT_ID", "env_id_999")
    monkeypatch.setenv("APS_CLIENT_SECRET", "env_sec_999")
    cid2, csecret2 = resolve_aps_credentials(interactive=False)
    assert (cid2, csecret2) == ("env_id_999", "env_sec_999")


def test_resolve_aps_credentials_auto_prompts_and_saves_to_keyring(monkeypatch):
    monkeypatch.delenv("APS_CLIENT_ID", raising=False)
    monkeypatch.delenv("APS_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(aps_auth, "load_dotenv", lambda *a, **kw: None)

    saved = {}
    monkeypatch.setattr(aps_auth, "_keyring_get", lambda k: saved.get(k))
    monkeypatch.setattr(aps_auth, "_keyring_set", lambda k, v: saved.__setitem__(k, v))

    with patch("builtins.input", return_value="prompted_id"), patch(
        "getpass.getpass", return_value="prompted_secret"
    ):
        cid, csecret = resolve_aps_credentials(interactive=True)

    assert (cid, csecret) == ("prompted_id", "prompted_secret")
    assert saved["APS_CLIENT_ID"] == "prompted_id"
    assert saved["APS_CLIENT_SECRET"] == "prompted_secret"


def test_api_request_idempotent_retries_and_single_attempt_posts(monkeypatch):
    """
    Exercise Issue 2.3 retry semantics:
      - `GET` retries HTTP `429` (`Retry-After`), `503`, and `TimeoutError` with backoff.
      - `POST /workitems`, auth-code exchange, and refresh-token rotation send strictly 1 `POST`.
      - S3 binary `PUT`/`GET` in `oss.py` pass `timeout=300`.
    """
    slept = []
    monkeypatch.setattr(aps_auth.time, "sleep", lambda s: slept.append(s))

    def make_http_err(code, body=b"transient", retry_after=None):
        hdrs = Message()
        if retry_after is not None:
            hdrs["Retry-After"] = str(retry_after)
        return urllib.error.HTTPError("https://api.example/item", code, "err", hdrs, io.BytesIO(body))

    class OkJsonResp:
        status = 200
        headers = {"Content-Type": "application/json"}

        def __init__(self, payload):
            self._raw = json.dumps(payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self._raw

    # 1. Idempotent `GET` retries 429 + 503 + TimeoutError and succeeds on 4th attempt
    get_calls = []
    outcomes = [
        make_http_err(429, retry_after="1.5"),
        make_http_err(503),
        TimeoutError("socket timeout"),
        OkJsonResp({"status": "success"}),
    ]

    def fake_urlopen_get(req, timeout=60):
        get_calls.append((req.get_method(), timeout))
        nxt = outcomes.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    with patch("urllib.request.urlopen", side_effect=fake_urlopen_get):
        status, data = auth.api_request("GET", "https://developer.api.autodesk.com/da/us-east/v3/workitems/wi-1")
    assert status == 200
    assert data == {"status": "success"}
    assert len(get_calls) == 4
    assert slept[0] == 1.5

    # 2. `POST /workitems` sends strictly 1 POST on 503 AND on TimeoutError
    post_calls = []

    def fake_urlopen_post_503(req, timeout=60):
        post_calls.append((req.get_method(), req.full_url))
        raise make_http_err(503, b"service unavailable")

    with patch("urllib.request.urlopen", side_effect=fake_urlopen_post_503):
        with pytest.raises(RuntimeError, match="Failed to submit WorkItem"):
            da.run_workitem("tok2", "nick.Act+prod", "bkt", "urn:script", {"saveResultFile": False}, wait=False)
    assert len(post_calls) == 1

    post_calls.clear()

    def fake_urlopen_post_timeout(req, timeout=60):
        post_calls.append((req.get_method(), req.full_url))
        raise TimeoutError("lost response after submit")

    with patch("urllib.request.urlopen", side_effect=fake_urlopen_post_timeout):
        with pytest.raises(TimeoutError):
            da.run_workitem("tok2", "nick.Act+prod", "bkt", "urn:script", {"saveResultFile": False}, wait=False)
    assert len(post_calls) == 1

    # 3. Refresh-token rotation sends strictly 1 POST even on 429 or TimeoutError
    post_calls.clear()
    with patch("urllib.request.urlopen", side_effect=fake_urlopen_post_timeout):
        with pytest.raises(TimeoutError):
            auth.refresh_3legged_token("cid", "csec", "single_use_rt", save_local=False, sync_to_cloud=False)
    assert len(post_calls) == 1

    # 4. S3 upload & download in `oss.py` pass `timeout=300`
    recorded_timeouts = []

    def fake_api_req(method, url, **kwargs):
        recorded_timeouts.append((method, url, kwargs.get("timeout")))
        if "/signeds3upload" in url and method == "GET":
            return 200, {"urls": ["https://s3.example/put"], "uploadKey": "uk1"}
        if url == "https://s3.example/put":
            return 200, b""
        if "/signeds3download" in url:
            return 200, {"url": "https://s3.example/get"}
        if url == "https://s3.example/get":
            return 200, b"RVT_BYTES"
        return 200, {"objectId": "urn:adsk.objects:os.object:bkt/obj"}

    monkeypatch.setattr(aps_oss, "api_request", fake_api_req)
    oss.upload_bytes_to_oss("tok", "bkt", "obj", b"123")
    oss.download_bytes_from_oss("tok", "bkt", "obj")
    assert ("PUT", "https://s3.example/put", 300) in recorded_timeouts
    assert ("GET", "https://s3.example/get", 300) in recorded_timeouts


def test_3lo_app_scoped_keyring_isolation_legacy_ignore_and_fallback(tmp_path, monkeypatch, capsys):
    """
    Exercise Issue 5.1:
      - Two APS `client_id`s never collide in `keyring` or `token_cache_<hash>.json`.
      - When `keyring` works, `refresh_token` is stored ONLY in `keyring` and omitted from JSON.
      - When `keyring` fails, `refresh_token` falls back to app-scoped JSON with a `stderr` notice.
      - Legacy unscoped `token_cache.json` is ignored and never migrated into app cache or OSS.
    """
    monkeypatch.setenv("REVIT_WIRE_CACHE_DIR", str(tmp_path))
    kr_store = {}
    monkeypatch.setattr(aps_auth, "_keyring_get", lambda k: kr_store.get(k))
    monkeypatch.setattr(aps_auth, "_keyring_set", lambda k, v: kr_store.__setitem__(k, v))

    # Create legacy unscoped `token_cache.json` with unknown app ownership
    legacy_file = tmp_path / "token_cache.json"
    legacy_file.write_text(
        json.dumps({"access_token": "legacy_acc", "refresh_token": "legacy_ref", "expires_at": 9999999999}),
        encoding="utf-8",
    )
    assert auth._load_local_token_cache("client_app_A") is None
    assert "Ignoring legacy unscoped" in capsys.readouterr().err

    # Save distinct tokens for two different APS client IDs
    auth._save_local_token_cache(
        "client_app_A",
        {"access_token": "acc_A", "refresh_token": "ref_A", "expires_at": 4000000000},
    )
    auth._save_local_token_cache(
        "client_app_B",
        {"access_token": "acc_B", "refresh_token": "ref_B", "expires_at": 4000000000},
    )

    path_a = auth._get_local_token_cache_path("client_app_A")
    path_b = auth._get_local_token_cache_path("client_app_B")
    assert path_a != path_b

    # JSON files must NOT contain `refresh_token` when `keyring` succeeded
    raw_a = json.loads(open(path_a, "r", encoding="utf-8").read())
    raw_b = json.loads(open(path_b, "r", encoding="utf-8").read())
    assert "refresh_token" not in raw_a
    assert "refresh_token" not in raw_b
    assert kr_store[auth._get_3lo_keyring_username("client_app_A")] == "ref_A"
    assert kr_store[auth._get_3lo_keyring_username("client_app_B")] == "ref_B"

    loaded_a = auth._load_local_token_cache("client_app_A")
    loaded_b = auth._load_local_token_cache("client_app_B")
    assert (loaded_a["access_token"], loaded_a["refresh_token"]) == ("acc_A", "ref_A")
    assert (loaded_b["access_token"], loaded_b["refresh_token"]) == ("acc_B", "ref_B")

    # Simulate unavailable OS keychain -> falls back to app-scoped JSON and prints notice
    def broken_kr_set(k, v):
        raise RuntimeError("No keyring backend")

    monkeypatch.setattr(aps_auth, "_keyring_set", broken_kr_set)
    monkeypatch.setattr(aps_auth, "_keyring_get", lambda k: None)
    auth._save_local_token_cache(
        "client_app_C",
        {"access_token": "acc_C", "refresh_token": "ref_C", "expires_at": 4000000000},
    )
    err_fb = capsys.readouterr().err
    path_c = auth._get_local_token_cache_path("client_app_C")
    assert path_c in err_fb
    raw_c = json.loads(open(path_c, "r", encoding="utf-8").read())
    assert raw_c["refresh_token"] == "ref_C"


def test_oauth_state_validation_html_escaping_local_only_login_and_2lo_scope(tmp_path, monkeypatch):
    """
    Exercise Issue 5.2 & 5.3:
      - 2-legged OAuth scope omits `bucket:delete`.
      - OAuth callback rejects mismatched `state` with HTTP `400`.
      - OAuth callback HTML-escapes `<script>` tags in `error_description`.
      - Valid desktop login stays local (zero OSS writes!) and exchanges authorization code once.
    """
    monkeypatch.setenv("REVIT_WIRE_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("APS_THREE_LEGGED_TOKEN", raising=False)
    monkeypatch.delenv("APS_REFRESH_TOKEN", raising=False)

    # 1. Check 2LO scope has no `bucket:delete`
    captured_2lo = {}

    def fake_2lo_req(method, url, **kw):
        captured_2lo["data"] = kw.get("data", b"").decode("utf-8")
        return 200, {"access_token": "tok_2lo"}

    with patch.object(aps_auth, "api_request", side_effect=fake_2lo_req):
        assert auth.get_access_token("cid", "csec") == "tok_2lo"
    assert "bucket%3Adelete" not in captured_2lo["data"] and "bucket:delete" not in captured_2lo["data"]
    assert "code%3Aall" in captured_2lo["data"] or "code:all" in captured_2lo["data"]

    # 2. Exercise live `_OAuthCallbackHandler`: state mismatch, XSS error escaping, and valid login
    kr_store = {}
    monkeypatch.setattr(aps_auth, "_keyring_get", lambda k: kr_store.get(k))
    monkeypatch.setattr(aps_auth, "_keyring_set", lambda k, v: kr_store.__setitem__(k, v))
    oss_writes = []
    monkeypatch.setattr(aps_auth, "_save_cloud_token_cache", lambda *a, **kw: oss_writes.append(a))

    # Bypass idp pre-check network call (verifying URLError resilience!) without poisoning global _opener
    real_opener = urllib.request.build_opener()

    class FailingOpener:
        def open(self, fullurl, data=None, timeout=10):
            url_s = fullurl.full_url if hasattr(fullurl, "full_url") else str(fullurl)
            if "autodesk.com" in url_s:
                raise urllib.error.URLError("offline precheck")
            return real_opener.open(fullurl, data=data, timeout=timeout)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: FailingOpener())

    # 2a. State mismatch -> HTTP 400 and RuntimeError
    cb_port1 = _pick_free_port()
    bg_threads = []

    def hit_bad_state(authorize_url):
        def _send():
            req = urllib.request.Request(f"http://127.0.0.1:{cb_port1}/?code=abc&state=WRONG_STATE")
            try:
                urllib.request.urlopen(req, timeout=2)
            except urllib.error.HTTPError as e:
                hit_bad_state.status = e.code

        th = threading.Thread(target=_send, daemon=True)
        bg_threads.append(th)
        th.start()

    monkeypatch.setattr(aps_auth.webbrowser, "open", hit_bad_state)
    with pytest.raises(RuntimeError, match="Invalid or missing OAuth state"):
        auth.get_3legged_token("cid_1", "csec_1", callback_url=f"http://127.0.0.1:{cb_port1}/", headless=False)
    for th in bg_threads:
        th.join(timeout=2.0)
    assert getattr(hit_bad_state, "status", None) == 400

    # 2b. XSS in `error_description` -> HTML escaped in 400 response body
    cb_port2 = _pick_free_port()
    bg_threads.clear()

    def hit_xss_error(authorize_url):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(authorize_url).query)
        st = qs["state"][0]

        def _send():
            evil = urllib.parse.quote("<script>alert('xss')</script>")
            req = urllib.request.Request(f"http://127.0.0.1:{cb_port2}/?state={st}&error_description={evil}")
            try:
                urllib.request.urlopen(req, timeout=2)
            except urllib.error.HTTPError as e:
                hit_xss_error.status = e.code
                hit_xss_error.body = e.read().decode("utf-8", errors="replace")

        th = threading.Thread(target=_send, daemon=True)
        bg_threads.append(th)
        th.start()

    monkeypatch.setattr(aps_auth.webbrowser, "open", hit_xss_error)
    with pytest.raises(RuntimeError):
        auth.get_3legged_token("cid_1", "csec_1", callback_url=f"http://127.0.0.1:{cb_port2}/", headless=False)
    for th in bg_threads:
        th.join(timeout=2.0)
    assert hit_xss_error.status == 400
    assert "<script>" not in hit_xss_error.body
    assert "&lt;script&gt;" in hit_xss_error.body

    # 2c. Valid OAuth callback -> exchanges code once, saves locally, performs ZERO cloud OSS writes
    cb_port3 = _pick_free_port()

    def hit_valid_code(authorize_url):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(authorize_url).query)
        st = qs["state"][0]

        def _send():
            urllib.request.urlopen(f"http://127.0.0.1:{cb_port3}/?state={st}&code=valid_code_xyz", timeout=2).read()

        threading.Thread(target=_send, daemon=True).start()

    exchange_calls = []

    def fake_token_exchange(method, url, **kw):
        exchange_calls.append((method, url))
        return 200, {"access_token": "3lo_acc_ok", "refresh_token": "3lo_ref_ok", "expires_in": 3600}

    monkeypatch.setattr(aps_auth.webbrowser, "open", hit_valid_code)
    with patch.object(aps_auth, "api_request", side_effect=fake_token_exchange):
        tok = auth.get_3legged_token(
            "cid_desktop",
            "csec_desktop",
            callback_url=f"http://127.0.0.1:{cb_port3}/",
            headless=False,
            sync_to_cloud=False,
        )
    assert tok == "3lo_acc_ok"
    assert len(exchange_calls) == 1
    assert oss_writes == []
    assert kr_store[auth._get_3lo_keyring_username("cid_desktop")] == "3lo_ref_ok"


def test_explicit_sync_token_errors_and_headless_refresh_rotation(tmp_path, monkeypatch):
    """
    Exercise Issue 5.2:
      - Access-token-only `APS_THREE_LEGGED_TOKEN` serves ordinary runs, but cannot yield false `--sync-token` success.
      - Failed OSS write during `--sync-token` propagates an error instead of printing success.
      - Explicit `--sync-token` persists to `omniscript-state-<hash>/token_cache.json`, and subsequent
        headless run (`headless=True`) rotates and persists the new refresh token back to that bucket.
    """
    monkeypatch.setenv("REVIT_WIRE_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("APS_CLIENT_ID", "cid_sync")
    monkeypatch.setenv("APS_CLIENT_SECRET", "csec_sync")
    kr_store = {}
    monkeypatch.setattr(aps_auth, "_keyring_get", lambda k: kr_store.get(k))
    monkeypatch.setattr(aps_auth, "_keyring_set", lambda k, v: kr_store.__setitem__(k, v))

    # 1. Access-token-only `APS_THREE_LEGGED_TOKEN` works for ordinary run, fails `--sync-token` when non-interactive
    monkeypatch.setenv("APS_THREE_LEGGED_TOKEN", "only_access_tok")
    assert auth.get_3legged_token("cid_sync", "csec_sync", sync_to_cloud=False) == "only_access_tok"

    with patch("sys.stdin.isatty", return_value=False):
        with pytest.raises(RuntimeError, match="APS_THREE_LEGGED_TOKEN provides an access token only"):
            auth.get_3legged_token("cid_sync", "csec_sync", headless=False, sync_to_cloud=True)
    monkeypatch.delenv("APS_THREE_LEGGED_TOKEN")

    # 2. Failed cloud OSS upload propagates error (`cli_main(["--sync-token"])` exits non-zero)
    auth._save_local_token_cache(
        "cid_sync",
        {"access_token": "valid_acc", "refresh_token": "valid_rt_1", "expires_at": 4000000000},
    )
    monkeypatch.setattr(pipeline, "get_access_token", lambda *a, **kw: "tok_2lo")
    monkeypatch.setattr(
        aps_oss,
        "ensure_state_bucket",
        lambda tok, cid: f"omniscript-state-{auth._app_short_hash(cid)}",
    )
    monkeypatch.setattr(
        aps_oss,
        "upload_bytes_to_oss",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("OSS S3 write failed")),
    )
    with pytest.raises(SystemExit) as sync_fail:
        cli_main(["--sync-token"])
    assert sync_fail.value.code == 1

    # 3. Successful `--sync-token` writes to cloud state bucket; headless expired cache refreshes & persists rotated token
    cloud_bucket_objects = {}

    def fake_upload_oss(tok, bkt, key, data_bytes, label=None, **kw):
        cloud_bucket_objects[(bkt, key)] = json.loads(data_bytes.decode("utf-8"))
        return f"urn:adsk.objects:os.object:{bkt}/{key}"

    monkeypatch.setattr(aps_oss, "upload_bytes_to_oss", fake_upload_oss)
    cli_main(["--sync-token"])

    expected_bkt = f"omniscript-state-{auth._app_short_hash('cid_sync')}"
    assert cloud_bucket_objects[(expected_bkt, "token_cache.json")]["refresh_token"] == "valid_rt_1"

    # Expire cloud access token and run `get_3legged_token(headless=True)` -> rotates to `rotated_rt_2`!
    cloud_bucket_objects[(expected_bkt, "token_cache.json")]["expires_at"] = 0
    monkeypatch.setattr(
        aps_auth,
        "_load_cloud_token_cache",
        lambda tok, cid: dict(cloud_bucket_objects[(expected_bkt, "token_cache.json")]),
    )
    monkeypatch.setattr(
        aps_auth,
        "api_request",
        lambda method, url, **kw: (
            200,
            {"access_token": "headless_acc_2", "refresh_token": "rotated_rt_2", "expires_in": 3600},
        ),
    )

    hl_tok = auth.get_3legged_token("cid_sync", "csec_sync", token_2legged="tok_2lo", headless=True)
    assert hl_tok == "headless_acc_2"
    assert cloud_bucket_objects[(expected_bkt, "token_cache.json")]["refresh_token"] == "rotated_rt_2"


def test_appbundle_freshness_marker_warning_and_explicit_update(tmp_path, monkeypatch, capsys):
    """
    Exercise Issue 5.4 AppBundle freshness checks:
      - First deploy writes `[bundle:<sha12>]` in AppBundle description.
      - Ordinary run with matching zip prints no warning and leaves `prod` untouched.
      - Ordinary run with differing zip or unmarked version prints `stderr` warning naming hashes + `--update-bundle`
        and leaves `prod` untouched.
      - Failed version lookup does not abort the run.
      - `--update-bundle` (`force_update=True`) publishes a new version and updates `prod`.
    """
    zip_v1 = tmp_path / "OmniScript_v1.zip"
    zip_v1.write_bytes(b"PK\x03\x04BUNDLE_V1_BYTES")
    sha_v1 = da._get_local_bundle_short_sha(str(zip_v1))

    zip_v2 = tmp_path / "OmniScript_v2.zip"
    zip_v2.write_bytes(b"PK\x03\x04BUNDLE_V2_DIFFERENT_BYTES")
    sha_v2 = da._get_local_bundle_short_sha(str(zip_v2))
    assert sha_v1 != sha_v2

    deployed = {"exists": False, "version": 1, "description": ""}
    mutations = []

    def fake_da_api(method, url, token=None, json_body=None, **kw):
        if method == "GET" and url.endswith("/aliases/prod"):
            if not deployed["exists"]:
                return 404, "not found"
            return 200, {"id": "prod", "version": deployed["version"]}
        if method == "GET" and "/versions/" in url:
            if deployed.get("fail_version_lookup"):
                return 500, "internal error"
            return 200, {"version": deployed["version"], "description": deployed["description"]}
        if method == "POST" and url.endswith("/appbundles"):
            mutations.append(("create_bundle", json_body))
            if deployed["exists"]:
                return 409, "conflict"
            deployed["exists"] = True
            deployed["version"] = 1
            deployed["description"] = json_body["description"]
            return 200, {"version": 1, "uploadParameters": {"endpointURL": "https://s3/up", "formData": {}}}
        if method == "POST" and url.endswith("/versions"):
            mutations.append(("new_version", json_body))
            deployed["version"] += 1
            deployed["description"] = json_body["description"]
            return 200, {
                "version": deployed["version"],
                "uploadParameters": {"endpointURL": "https://s3/up", "formData": {}},
            }
        if method in ("POST", "PATCH") and "/aliases" in url:
            mutations.append(("alias", method, json_body))
            return 200, {"id": "prod", "version": deployed["version"]}
        raise AssertionError(f"Unexpected call: {method} {url}")

    monkeypatch.setattr(da, "api_request", fake_da_api)
    monkeypatch.setattr(da, "upload_multipart_s3", lambda *a, **kw: None)

    # 1. First deployment writes `[bundle:<sha_v1>]`
    qid = da.ensure_appbundle("tok", "my_nick", zip_path=str(zip_v1), force_update=False)
    assert qid == "my_nick.OmniScript+prod"
    assert f"[bundle:{sha_v1}]" in deployed["description"]
    capsys.readouterr()

    # 2. Ordinary run with matching zip_v1 -> zero mutations, zero warnings
    mutations.clear()
    da.ensure_appbundle("tok", "my_nick", zip_path=str(zip_v1), force_update=False)
    assert mutations == []
    assert capsys.readouterr().err == ""

    # 3. Ordinary run from client with zip_v2 -> prints warning naming both hashes & `--update-bundle`, leaves `prod` untouched!
    da.ensure_appbundle("tok", "my_nick", zip_path=str(zip_v2), force_update=False)
    err_diff = capsys.readouterr().err
    assert mutations == []
    assert sha_v1 in err_diff and sha_v2 in err_diff
    assert "--update-bundle" in err_diff

    # 4. Marker-less legacy deployment -> prints warning (`bundle=unmarked`) and leaves `prod` untouched
    deployed["description"] = "Legacy OmniScript without marker"
    da.ensure_appbundle("tok", "my_nick", zip_path=str(zip_v2), force_update=False)
    err_unmarked = capsys.readouterr().err
    assert mutations == []
    assert "unmarked" in err_unmarked and sha_v2 in err_unmarked

    # 5. Failed version description lookup -> non-fatal, does not abort run
    deployed["fail_version_lookup"] = True
    assert da.ensure_appbundle("tok", "my_nick", zip_path=str(zip_v2), force_update=False) == "my_nick.OmniScript+prod"
    deployed["fail_version_lookup"] = False

    # 6. Explicit `--update-bundle` (`force_update=True`) upgrades `prod` to `sha_v2`
    da.ensure_appbundle("tok", "my_nick", zip_path=str(zip_v2), force_update=True)
    assert deployed["version"] == 2
    assert f"[bundle:{sha_v2}]" in deployed["description"]


def test_per_run_output_directories_explicit_output_and_no_download_conflict(tmp_path, monkeypatch):
    """
    Exercise Issue 5.5:
      - Two local-model CLI runs with default settings write to two distinct `<Downloads>/revit-da-<run_id>/`
        directories for both `output_model.rvt` and `workitem_report.txt`.
      - Explicit `-o` writes to the requested destination.
      - `--no-download` sets `saveResultFile=False` and skips model download.
      - Conflicting `-o out.rvt --no-download` fails before submission (`SystemExit(2)`).
    """
    # 1. Conflicting `-o` and `--no-download` rejected before any credential/network call
    with pytest.raises(SystemExit) as conflict_exc:
        cli_main(["-s", "1+1", "-m", "in.rvt", "-o", "out.rvt", "--no-download"])
    assert conflict_exc.value.code == 2

    downloads_root = tmp_path / "Downloads"
    downloads_root.mkdir()
    monkeypatch.setattr(pipeline, "_get_downloads_dir", lambda: str(downloads_root))

    input_rvt = tmp_path / "input_sample.rvt"
    input_rvt.write_bytes(b"INPUT_RVT")

    monkeypatch.setattr(pipeline, "resolve_aps_credentials", lambda *a, **kw: ("cid", "csec"))
    monkeypatch.setattr(pipeline, "get_access_token", lambda *a, **kw: "tok2")
    monkeypatch.setattr(
        pipeline,
        "ensure_da_infrastructure",
        lambda *a, **kw: ("nick", "nick.Omni+prod", "nick.Act+prod", "bkt"),
    )
    monkeypatch.setattr(pipeline, "ensure_oss_script_cached", lambda *a, **kw: "urn:script")
    monkeypatch.setattr(
        pipeline, "ensure_oss_file_cached", lambda *a, **kw: ("urn:model", "https://s3/m", "models/m.rvt")
    )
    monkeypatch.setattr(pipeline, "get_signed_s3_download_url", lambda *a, **kw: "https://s3/out.rvt")

    recorded_runs = []

    def fake_run_workitem(**kwargs):
        recorded_runs.append(kwargs)
        rpt = kwargs.get("save_report_path")
        if rpt:
            with open(rpt, "w", encoding="utf-8") as fh:
                fh.write("workitem report log")
        return {"workitemId": f"wi-{len(recorded_runs)}", "status": "success", "reportUrl": "https://s3/r"}

    def fake_download_from_oss(tok, bkt, obj_key, local_path):
        data = (
            json.dumps({"status": "success", "result": {"walls": 4}, "stdout": "", "stderr": ""}).encode("utf-8")
            if obj_key.endswith("results.json")
            else b"MODIFIED_RVT_BYTES"
        )
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        with open(local_path, "wb") as fh:
            fh.write(data)
        return data

    monkeypatch.setattr(pipeline, "run_workitem", fake_run_workitem)
    monkeypatch.setattr(pipeline, "download_from_oss", fake_download_from_oss)

    # 2. Two default local-model runs produce two distinct per-run directories & report paths
    assert pipeline.main(script="result = {'walls': 4}", model=str(input_rvt)) == {"walls": 4}
    assert pipeline.main(script="result = {'walls': 4}", model=str(input_rvt)) == {"walls": 4}

    run_dirs = sorted(d for d in downloads_root.iterdir() if d.is_dir() and d.name.startswith("revit-da-"))
    assert len(run_dirs) == 2
    assert (run_dirs[0] / "output_model.rvt").read_bytes() == b"MODIFIED_RVT_BYTES"
    assert (run_dirs[1] / "output_model.rvt").read_bytes() == b"MODIFIED_RVT_BYTES"
    assert (run_dirs[0] / "workitem_report.txt").is_file()
    assert (run_dirs[1] / "workitem_report.txt").is_file()
    assert recorded_runs[0]["save_report_path"] != recorded_runs[1]["save_report_path"]

    # 3. Explicit `-o` writes directly to explicit destination
    explicit_target = tmp_path / "custom_out" / "final_model.rvt"
    pipeline.main(
        script="result = {'walls': 4}",
        model=str(input_rvt),
        download_result=True,
        output_path=str(explicit_target),
    )
    assert explicit_target.read_bytes() == b"MODIFIED_RVT_BYTES"

    # 4. `--no-download` (`download_result=False`) sets `saveResultFile=False` and skips model download
    no_dl_target = tmp_path / "should_not_exist.rvt"
    pipeline.main(
        script="result = {'walls': 4}",
        model=str(input_rvt),
        download_result=False,
        output_path=None,
    )
    assert recorded_runs[-1]["execution_options"]["saveResultFile"] is False
    assert not no_dl_target.exists()


def test_content_addressed_oss_caching_for_scripts_and_models(tmp_path, monkeypatch):
    uploaded_keys = []

    def fake_upload_bytes(token, bucket_key, object_key, data_bytes, label=None, **kw):
        uploaded_keys.append(object_key)
        return f"urn:adsk.objects:os.object:{bucket_key}/{object_key}"

    cached_in_oss = set()

    def fake_signed_download(token, bucket_key, object_key, allow_404=False):
        if object_key in cached_in_oss:
            return f"https://s3.example.com/{bucket_key}/{object_key}"
        if allow_404:
            return None
        return f"https://s3.example.com/{bucket_key}/{object_key}"

    monkeypatch.setattr(aps_oss, "upload_bytes_to_oss", fake_upload_bytes)
    monkeypatch.setattr(aps_oss, "get_signed_s3_download_url", fake_signed_download)

    script_bytes = b"result = 123\n"
    urn1 = ensure_oss_script_cached("tok", "bkt", script_bytes)
    assert len(uploaded_keys) == 1
    assert uploaded_keys[0].startswith("scripts/script-")
    cached_in_oss.add(uploaded_keys[0])

    urn2 = ensure_oss_script_cached("tok", "bkt", script_bytes)
    assert urn1 == urn2
    assert len(uploaded_keys) == 1

    rvt_file = tmp_path / "sample.rvt"
    rvt_file.write_bytes(b"FAKE_RVT_CONTENT_V1")

    m_urn1, _, m_key1 = ensure_oss_file_cached("tok", "bkt", str(rvt_file), prefix="models")
    assert len(uploaded_keys) == 2
    assert m_key1.startswith("models/") and m_key1.endswith("/sample.rvt")
    cached_in_oss.add(m_key1)

    m_urn2, _, _ = ensure_oss_file_cached("tok", "bkt", str(rvt_file), prefix="models")
    assert m_urn1 == m_urn2
    assert len(uploaded_keys) == 2


def test_dependencies_layer_uses_oss_and_persistent_local_wheelhouse_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("REVIT_WIRE_CACHE_DIR", str(tmp_path / "wire_cache"))

    oss_objects = set()
    uploads = []
    wheel_builds = []

    def fake_signed_url(token, bucket_key, object_key, allow_404=False):
        if object_key in oss_objects:
            return f"https://s3.example.com/{bucket_key}/{object_key}"
        return None if allow_404 else f"https://s3.example.com/{bucket_key}/{object_key}"

    def fake_upload_bytes(token, bucket_key, object_key, data_bytes, label=None):
        uploads.append(object_key)
        oss_objects.add(object_key)
        return f"urn:adsk.objects:os.object:{bucket_key}/{object_key}"

    def fake_wheelhouse_install(deps, target_dir, py_ver="3.12", plat="win_amd64"):
        wheel_builds.append(deps)
        with open(f"{target_dir}/pkg.py", "w", encoding="utf-8") as fh:
            fh.write("X = 1\n")

    monkeypatch.setattr(da_runner.oss, "get_signed_s3_download_url", fake_signed_url)
    monkeypatch.setattr(da_runner.oss, "upload_bytes_to_oss", fake_upload_bytes)
    monkeypatch.setattr("revit_wire.packaging.run_wheelhouse_install", fake_wheelhouse_install)

    url1 = ensure_dependencies_layer(["shapely==2.0.0"], "tok", "bkt")
    assert url1 is not None
    assert len(wheel_builds) == 1
    assert len(uploads) == 1

    url2 = ensure_dependencies_layer(["shapely==2.0.0"], "tok", "bkt")
    assert url2 == url1
    assert len(wheel_builds) == 1
    assert len(uploads) == 1

    oss_objects.clear()
    url3 = ensure_dependencies_layer(["shapely==2.0.0"], "tok", "bkt")
    assert url3 == url1
    assert len(wheel_builds) == 1
    assert len(uploads) == 2


def test_cli_forwards_trailing_script_args_and_deps_expansion(monkeypatch):
    called = {}

    def fake_main(**kwargs):
        called.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(da_runner.pipeline, "main", fake_main)
    cli_main(
        [
            "-s",
            "my_script.py",
            "-m",
            "model.rvt",
            "-d",
            "openpyxl,pillow",
            "-d",
            "numpy>=1.20,<2.0",
            "--",
            "--floor",
            "Level 2",
            "--count",
            "3",
        ]
    )
    assert called["script"] == "my_script.py"
    assert called["model"] == "model.rvt"
    assert called["dependencies"] == ["openpyxl", "pillow", "numpy>=1.20,<2.0"]
    assert called["cli_args"] == ["--floor", "Level 2", "--count", "3"]


def test_bundle_zip_path_and_output_model_path_resolution(tmp_path, monkeypatch):
    custom_bundle = tmp_path / "CustomOmniScript.bundle.zip"
    custom_bundle.write_bytes(b"PK\x03\x04")
    monkeypatch.setenv("OMNISCRIPT_BUNDLE_PATH", str(custom_bundle))
    assert get_bundle_zip_path() == str(custom_bundle)

    out_file = resolve_output_model_path(str(tmp_path / "sub" / "out.rvt"))
    assert out_file.endswith("out.rvt")


def test_cli_version_and_clean_error_exit(monkeypatch, capsys):
    with pytest.raises(SystemExit) as ver_exc:
        cli_main(["--version"])
    assert ver_exc.value.code == 0
    assert da_runner.__version__ in capsys.readouterr().out

    def failing_main(**kwargs):
        raise da_runner.RemoteRevitError("boom", "ValueError", "ValueError: boom")

    monkeypatch.setattr(da_runner.pipeline, "main", failing_main)
    with pytest.raises(SystemExit) as err_exc:
        cli_main(["-s", "s.py", "-m", "m.rvt"])
    assert err_exc.value.code == 1
    assert "boom" in capsys.readouterr().err


def test_run_workitem_optional_result_and_clean_report_tail(tmp_path, monkeypatch):
    submitted_payloads = []
    sample_report = (
        "[12/14/2026 11:23:41] [ERROR] Python script failed (RuntimeError): abort after commit\n"
        "[12/14/2026 11:23:41] [WARN] Skipping model save/sync because Python script returned status='error'.\n"
        "[12/14/2026 11:23:48] Error: Non-optional output [result.rvt] is missing.\n"
        "[12/14/2026 11:23:49] Job finished with result FailedMissingOutput\n"
        "[12/14/2026 11:23:49] Job Status:\n"
        "{\n"
        '  "status": "failedInstructions",\n'
        '  "reportUrl": "https://dasprod-store.s3.amazonaws.com/report?X-Amz-Security-Token=SECRET_STS_TOKEN",\n'
        '  "id": "wi-test-123"\n'
        "}\n"
    ).encode("utf-8")

    def fake_api_request(method, url, token=None, json_body=None, **kwargs):
        if method == "POST" and url.endswith("/workitems"):
            submitted_payloads.append(json_body)
            return 200, {"id": "wi-test-123", "status": "pending"}
        if method == "GET" and url.endswith("/workitems/wi-test-123"):
            return 200, {
                "id": "wi-test-123",
                "status": "failedInstructions",
                "reportUrl": "https://dasprod-store.s3.amazonaws.com/report?X-Amz-Security-Token=SECRET_STS_TOKEN",
            }
        if method == "GET" and url.startswith("https://dasprod-store.s3.amazonaws.com/report"):
            return 200, sample_report
        raise AssertionError(f"Unexpected API call: {method} {url}")

    monkeypatch.setattr(da_runner.da, "api_request", fake_api_request)
    monkeypatch.setattr(da_runner.da.time, "sleep", lambda _: None)

    report_file = tmp_path / "workitem_report.txt"
    with pytest.raises(RuntimeError) as exc_info:
        da_runner.da.run_workitem(
            token_2legged="tok-2lo",
            qualified_activity_id="nick.OmniScriptActivity+prod",
            bucket_key="omniscript-test-bucket",
            script_urn="urn:adsk.objects:os.object:omniscript-test-bucket/script.py",
            execution_options={"isCloudModel": False, "syncWithCentral": False, "saveResultFile": True},
            input_urn="urn:adsk.objects:os.object:omniscript-test-bucket/input.rvt",
            save_report_path=str(report_file),
        )

    # 1. Bound `result` output argument must be marked `"optional": True` so skipped saves don't trigger FailedMissingOutput
    assert len(submitted_payloads) == 1
    result_arg = submitted_payloads[0]["arguments"]["result"]
    assert result_arg["verb"] == "put"
    assert result_arg["optional"] is True

    # 2. Error message includes real Revit/DA log tail and omits the trailing Job Status JSON / S3 STS query token
    err_text = str(exc_info.value)
    assert f"report={report_file}" in err_text
    assert "SECRET_STS_TOKEN" not in err_text
    assert "Job Status:" not in err_text
    assert "Skipping model save/sync" in err_text
    assert report_file.is_file()


def test_da_runner_reexports_aps_wire_helpers_and_overrides_da_scopes():
    assert aps_request is aps_wire.aps_request
    assert get_aps_headers is aps_wire.get_aps_headers
    assert parse_acc_url is aps_wire.parse_acc_url
    assert "code:all" in da_runner.DA_2LO_SCOPES
    assert "code:all" in da_runner.DA_3LO_SCOPES
    assert "code:all" not in aps_wire.DEFAULT_2LO_SCOPES
    assert "code:all" not in aps_wire.DEFAULT_3LO_SCOPES
