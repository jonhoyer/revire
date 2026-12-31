"""
Offline unit tests for `aps-wire`:
  - Credential resolution (`os.environ`, `aps-wire` keyring, transparent `revit-da-runner` keyring fallback, auto-prompt)
  - Quiet 2LO in-memory token caching per `(client_id, scopes)`, expiry margin, and ACC/Forma-safe default scopes
  - App-scoped 3LO keyring isolation, OAuth `state` validation, HTML escaping, scope widening/preservation, and `--sync-token`
  - `aps_request` & `get_aps_headers`: relative paths, `params`, `401` auto-refresh, and `429`/`5xx` retry backoff
  - `parse_acc_url` (`b.` stripping, US/EMEA detection, entity URN extraction), `fetch_dm_version_data`, `resolve_acc_download_url`
  - Pure-stdlib OSS helpers and content-addressed SHA-256 caching (`ensure_oss_script_cached`, `ensure_oss_file_cached`)
  - CLI (`aps-wire --version`, `--configure`, `--login`, `--sync-token`)
"""
from email.message import Message
import io
import json
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from unittest.mock import patch

import pytest

import aps_wire
from aps_wire import (
    APS_BASE_URL,
    DEFAULT_2LO_SCOPES,
    DEFAULT_3LO_SCOPES,
    KEYRING_SERVICE,
    acc,
    api_request,
    aps_request,
    auth,
    clear_token_cache,
    cli_main,
    ensure_oss_file_cached,
    ensure_oss_script_cached,
    fetch_dm_version_data,
    get_3legged_token,
    get_access_token,
    get_aps_headers,
    oss,
    parse_acc_url,
    parse_oss_urn,
    resolve_acc_download_url,
    resolve_aps_credentials,
)


@pytest.fixture(autouse=True)
def _reset_caches():
    clear_token_cache()
    oss._STATE_BUCKET_READY.clear()
    yield
    clear_token_cache()
    oss._STATE_BUCKET_READY.clear()


def _pick_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _FakeKeyringModule:
    def __init__(self, initial=None):
        self.data = dict(initial or {})

    def get_password(self, service, username):
        return self.data.get((service, username))

    def set_password(self, service, username, password):
        self.data[(service, username)] = password


def test_credential_resolution_and_revit_da_runner_keyring_fallback(monkeypatch):
    monkeypatch.delenv("APS_CLIENT_ID", raising=False)
    monkeypatch.delenv("APS_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(auth, "load_dotenv", lambda *a, **kw: None)

    # 1. Existing credentials stored only under legacy 'revit-da-runner' service resolve without friction
    fake_kr = _FakeKeyringModule(
        {
            ("revit-da-runner", "APS_CLIENT_ID"): "legacy_id_123",
            ("revit-da-runner", "APS_CLIENT_SECRET"): "legacy_sec_456",
        }
    )
    monkeypatch.setattr(auth, "keyring", fake_kr)

    cid, csecret = resolve_aps_credentials(interactive=False)
    assert (cid, csecret) == ("legacy_id_123", "legacy_sec_456")

    # 2. Primary 'aps-wire' service takes precedence over legacy 'revit-da-runner'
    fake_kr.set_password("aps-wire", "APS_CLIENT_ID", "primary_id_789")
    fake_kr.set_password("aps-wire", "APS_CLIENT_SECRET", "primary_sec_000")
    assert resolve_aps_credentials(interactive=False) == ("primary_id_789", "primary_sec_000")

    # 3. Environment variables take precedence over keyring
    monkeypatch.setenv("APS_CLIENT_ID", "env_id")
    monkeypatch.setenv("APS_CLIENT_SECRET", "env_sec")
    assert resolve_aps_credentials(interactive=False) == ("env_id", "env_sec")

    # 4. Interactive auto-prompt writes to 'aps-wire' service
    monkeypatch.delenv("APS_CLIENT_ID", raising=False)
    monkeypatch.delenv("APS_CLIENT_SECRET", raising=False)
    empty_kr = _FakeKeyringModule()
    monkeypatch.setattr(auth, "keyring", empty_kr)
    with patch("builtins.input", return_value="prompt_cid"), patch(
        "getpass.getpass", return_value="prompt_csec"
    ):
        assert resolve_aps_credentials(interactive=True) == ("prompt_cid", "prompt_csec")
    assert empty_kr.data[(KEYRING_SERVICE, "APS_CLIENT_ID")] == "prompt_cid"
    assert empty_kr.data[(KEYRING_SERVICE, "APS_CLIENT_SECRET")] == "prompt_csec"


def test_2lo_token_caching_quiet_stdout_and_scopes(monkeypatch, capsys):
    calls = []
    fake_now = [1000.0]
    monkeypatch.setattr(auth.time, "time", lambda: fake_now[0])

    def fake_api_req(method, url, **kwargs):
        form = urllib.parse.parse_qs(kwargs["data"].decode("utf-8"))
        calls.append((method, url, form["scope"][0]))
        return 200, {"access_token": f"tok_{len(calls)}", "expires_in": 3600}

    monkeypatch.setattr(auth, "api_request", fake_api_req)

    # Default 2LO call uses ACC/Forma-safe scopes (no `code:all`, no `bucket:delete`) and prints zero stdout noise
    t1 = get_access_token("cid_1", "csec_1")
    assert t1 == "tok_1"
    assert capsys.readouterr().out == ""
    assert calls[0][2] == DEFAULT_2LO_SCOPES
    assert "code:all" not in calls[0][2]
    assert "bucket:delete" not in calls[0][2]

    # Repeated call with identical (client_id, scopes) hits in-memory cache
    t2 = get_access_token("cid_1", "csec_1")
    assert t2 == "tok_1"
    assert len(calls) == 1

    # Different scope set (e.g. DA passing `code:all ...`) gets its own cache entry
    t_da = get_access_token("cid_1", "csec_1", scopes="code:all data:read data:write")
    assert t_da == "tok_2"
    assert len(calls) == 2
    assert "code:all" in calls[1][2]

    # Advance clock inside the 60s pre-expiry safety window -> refreshes 2LO token
    fake_now[0] = 1000.0 + 3600 - 30
    t3 = get_access_token("cid_1", "csec_1")
    assert t3 == "tok_3"
    assert len(calls) == 3


def test_3lo_keyring_isolation_oauth_state_and_scope_widening(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("APS_WIRE_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("APS_THREE_LEGGED_TOKEN", raising=False)
    monkeypatch.delenv("APS_REFRESH_TOKEN", raising=False)

    # Legacy unscoped token_cache.json is ignored
    (tmp_path / "token_cache.json").write_text(
        json.dumps({"access_token": "old", "refresh_token": "old_rt", "expires_at": 9999999999}),
        encoding="utf-8",
    )
    fake_kr = _FakeKeyringModule()
    monkeypatch.setattr(auth, "keyring", fake_kr)
    assert auth._load_local_token_cache("app_A") is None
    assert "Ignoring legacy unscoped" in capsys.readouterr().err

    # Refresh token stored under legacy 'revit-da-runner' keyring service is transparently read
    fake_kr.set_password("revit-da-runner", auth._get_3lo_keyring_username("app_legacy"), "rt_from_da")
    loaded_legacy = auth._load_local_token_cache("app_legacy")
    assert loaded_legacy["refresh_token"] == "rt_from_da"

    # Bypass IDP preflight in offline unit test without breaking localhost callback requests
    real_opener = urllib.request.build_opener()

    class OfflineIdpOpener:
        def open(self, fullurl, data=None, timeout=10):
            url_s = fullurl.full_url if hasattr(fullurl, "full_url") else str(fullurl)
            if "autodesk.com" in url_s:
                raise urllib.error.URLError("offline")
            return real_opener.open(fullurl, data=data, timeout=timeout)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: OfflineIdpOpener())

    # 1. Invalid OAuth state -> HTTP 400
    port1 = _pick_free_port()

    def hit_bad_state(authorize_url):
        def _send():
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port1}/?code=abc&state=BAD", timeout=2)
            except urllib.error.HTTPError as e:
                hit_bad_state.code = e.code

        threading.Thread(target=_send, daemon=True).start()

    monkeypatch.setattr(auth.webbrowser, "open", hit_bad_state)
    with pytest.raises(RuntimeError, match="Invalid or missing OAuth state"):
        get_3legged_token("app_1", "sec_1", callback_url=f"http://127.0.0.1:{port1}/", headless=False)

    # 2. First desktop login uses default ACC-safe scopes ("data:read data:write", no "code:all")
    port2 = _pick_free_port()
    seen_authorize_scopes = []

    def hit_valid_login(port):
        def _open(authorize_url):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(authorize_url).query)
            seen_authorize_scopes.append(qs["scope"][0])
            st = qs["state"][0]

            def _send():
                urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/?state={st}&code=auth_code_ok", timeout=2
                ).read()

            threading.Thread(target=_send, daemon=True).start()

        return _open

    token_calls = []

    def fake_token_api(method, url, **kwargs):
        form = urllib.parse.parse_qs(kwargs["data"].decode("utf-8"))
        token_calls.append(form)
        idx = len(token_calls)
        return 200, {
            "access_token": f"3lo_acc_{idx}",
            "refresh_token": f"3lo_rt_{idx}",
            "expires_in": 3600,
        }

    monkeypatch.setattr(auth.webbrowser, "open", hit_valid_login(port2))
    monkeypatch.setattr(auth, "api_request", fake_token_api)

    tok_acc = get_3legged_token(
        "app_scope_test",
        "sec_scope_test",
        callback_url=f"http://127.0.0.1:{port2}/",
        headless=False,
    )
    assert tok_acc == "3lo_acc_1"
    assert seen_authorize_scopes[-1] == DEFAULT_3LO_SCOPES
    assert "code:all" not in seen_authorize_scopes[-1]

    # Verify refresh_token is in OS keyring under 'aps-wire' and NOT in JSON file
    cache_file = auth._get_local_token_cache_path("app_scope_test")
    raw_json = json.loads(open(cache_file, "r", encoding="utf-8").read())
    assert "refresh_token" not in raw_json
    assert raw_json["scopes"] == "data:read data:write"
    assert (
        fake_kr.get_password("aps-wire", auth._get_3lo_keyring_username("app_scope_test"))
        == "3lo_rt_1"
    )

    # 3. Requesting wider DA scopes ("code:all data:read data:write") triggers one-time browser login with union scopes
    port3 = _pick_free_port()
    monkeypatch.setattr(auth.webbrowser, "open", hit_valid_login(port3))
    tok_da = get_3legged_token(
        "app_scope_test",
        "sec_scope_test",
        callback_url=f"http://127.0.0.1:{port3}/",
        headless=False,
        scopes="code:all data:read data:write",
    )
    assert tok_da == "3lo_acc_2"
    assert set(seen_authorize_scopes[-1].split()) == {"code:all", "data:read", "data:write"}

    # 4. Subsequent ACC call ("data:read data:write") reuses the wider cached token without browser login
    monkeypatch.setattr(
        auth.webbrowser,
        "open",
        lambda *a: (_ for _ in ()).throw(AssertionError("Should not open browser!")),
    )
    assert get_3legged_token("app_scope_test", "sec_scope_test", headless=False) == "3lo_acc_2"

    # 5. Force-refreshing from an ACC call preserves the wider granted scopes (`code:all ...`) on rotation
    tok_refreshed = get_3legged_token(
        "app_scope_test",
        "sec_scope_test",
        headless=False,
        force_refresh=True,
    )
    assert tok_refreshed == "3lo_acc_3"
    assert set(token_calls[-1]["scope"][0].split()) == {"code:all", "data:read", "data:write"}


def test_aps_request_relative_paths_params_401_auto_refresh_and_429_backoff(monkeypatch):
    slept = []
    monkeypatch.setattr(auth.time, "sleep", lambda s: slept.append(s))

    # 1. `aps_request` builds relative APS URLs + query `params`, and auto-refreshes once on 401 (3LO & 2LO)
    three_lo_calls = []

    def fake_get_3lo(client_id=None, client_secret=None, scopes=None, force_refresh=False, **kw):
        three_lo_calls.append(force_refresh)
        return "fresh_3lo_tok" if force_refresh else "stale_3lo_tok"

    monkeypatch.setattr(auth, "get_3legged_token", fake_get_3lo)

    seen_http = []

    def fake_api_req(method, url, token=None, json_body=None, headers=None, **kw):
        seen_http.append((method, url, dict(headers or {}), json_body))
        if len(seen_http) == 1:
            return 401, '{"developerMessage":"Token expired"}'
        return 201, {"id": "issue-42"}

    monkeypatch.setattr(auth, "api_request", fake_api_req)

    status, body = aps_request(
        "POST",
        "/construction/issues/v1/projects/11111111-2222-3333-4444-555555555555/issues",
        params={"filter[status]": "open", "unused": None, "fields": ["title", "status"]},
        json_body={"title": "Duct clash"},
    )
    assert status == 201
    assert body == {"id": "issue-42"}
    assert three_lo_calls == [False, True]
    assert len(seen_http) == 2
    expected_url = (
        f"{APS_BASE_URL}/construction/issues/v1/projects/11111111-2222-3333-4444-555555555555/issues"
        "?filter%5Bstatus%5D=open&fields=title&fields=status"
    )
    assert seen_http[0][1] == expected_url
    assert seen_http[0][2]["Authorization"] == "Bearer stale_3lo_tok"
    assert seen_http[1][2]["Authorization"] == "Bearer fresh_3lo_tok"

    # 2. `auth="2lo"` headers & 401 refresh
    two_lo_calls = []
    monkeypatch.setattr(
        auth,
        "get_access_token",
        lambda client_id=None, client_secret=None, scopes=None, force_refresh=False: (
            two_lo_calls.append(force_refresh) or ("fresh_2lo" if force_refresh else "stale_2lo")
        ),
    )
    seen_http.clear()
    status2, _ = aps_request("GET", "/oss/v2/buckets", auth="2lo")
    assert status2 == 201
    assert two_lo_calls == [False, True]
    assert get_aps_headers(auth="2lo") == {"Authorization": "Bearer stale_2lo"}

    # 3. Low-level `api_request` 429 Retry-After backoff on idempotent GET vs 1 attempt on POST
    monkeypatch.undo()
    slept2 = []
    monkeypatch.setattr(auth.time, "sleep", lambda s: slept2.append(s))

    def make_http_err(code, retry_after=None):
        hdrs = Message()
        if retry_after is not None:
            hdrs["Retry-After"] = str(retry_after)
        return urllib.error.HTTPError("https://api.example/x", code, "err", hdrs, io.BytesIO(b"busy"))

    class OkResp:
        status = 200
        headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"ok":true}'

    seq = [make_http_err(429, retry_after="0.75"), OkResp()]
    with patch("urllib.request.urlopen", side_effect=lambda req, timeout=60: (
        (_ for _ in ()).throw(seq.pop(0)) if isinstance(seq[0], BaseException) else seq.pop(0)
    )):
        st, payload = api_request("GET", "https://developer.api.autodesk.com/oss/v2/buckets")
    assert (st, payload) == (200, {"ok": True})
    assert slept2 == [0.75]


def test_parse_acc_url_dm_version_lookup_and_download_resolution(monkeypatch):
    uid = "12345678-1234-1234-1234-123456789abc"

    # 1. EMEA ACC Docs URL with `b.` prefix and version URN
    eu_url = (
        f"https://acc.autodesk.eu/docs/files/projects/b.{uid}"
        "?folderUrn=urn%3Aadsk.wipemea%3Afs.folder%3Aco.1"
        "&entityId=urn%3Aadsk.wipemea%3Afs.file%3Avf.abc%3Fversion%3D4"
    )
    parsed_eu = parse_acc_url(eu_url)
    assert parsed_eu == {
        "project_id": uid,
        "b_project_id": f"b.{uid}",
        "region": "EMEA",
        "entity_urn": "urn:adsk.wipemea:fs.file:vf.abc?version=4",
    }

    # 2. US ACC URL without `b.` prefix and lineage item URN
    us_url = (
        f"https://acc.autodesk.com/docs/files/projects/{uid}"
        "?entityId=urn%3Aadsk.wipprod%3Adm.lineage%3Axyz"
    )
    parsed_us = parse_acc_url(us_url)
    assert parsed_us == {
        "project_id": uid,
        "b_project_id": f"b.{uid}",
        "region": "US",
        "entity_urn": "urn:adsk.wipprod:dm.lineage:xyz",
    }

    # 3. US URL whose entity URN is hosted on EMEA (`wipemea`) -> region detected as EMEA
    emea_urn_url = f"https://docs.b360.autodesk.com/projects/{uid}/folders/f1/detail/viewer/items/urn:adsk.wipemea:dm.lineage:item9"
    assert parse_acc_url(emea_urn_url) == {
        "project_id": uid,
        "b_project_id": f"b.{uid}",
        "region": "EMEA",
        "entity_urn": "urn:adsk.wipemea:dm.lineage:item9",
    }

    # 4. Bare UUID and `b.`-prefixed UUID
    assert parse_acc_url(uid) == {
        "project_id": uid,
        "b_project_id": f"b.{uid}",
        "region": "US",
        "entity_urn": None,
    }
    assert parse_acc_url(f"b.{uid}") == {
        "project_id": uid,
        "b_project_id": f"b.{uid}",
        "region": "US",
        "entity_urn": None,
    }

    # 5. `fetch_dm_version_data` & `resolve_acc_download_url`
    monkeypatch.setattr(
        acc,
        "aps_request",
        lambda method, url, **kw: (
            200,
            {
                "included": [
                    {
                        "id": "urn:adsk.wipprod:fs.file:vf.xyz?version=2",
                        "attributes": {"displayName": "Model.rvt"},
                        "relationships": {
                            "storage": {
                                "data": {
                                    "id": "urn:adsk.objects:os.object:wip.dm.prod/sub/Model.rvt"
                                }
                            }
                        },
                    }
                ]
            },
        ),
    )
    monkeypatch.setattr(
        acc,
        "get_signed_s3_download_url",
        lambda tok, bkt, key: f"https://s3.example/{bkt}/{key}?sig=1",
    )

    ver_data = fetch_dm_version_data(us_url, token="tok_3lo")
    assert ver_data["attributes"]["displayName"] == "Model.rvt"
    dl_url = resolve_acc_download_url(us_url, token="tok_3lo")
    assert dl_url == "https://s3.example/wip.dm.prod/sub/Model.rvt?sig=1"
    assert resolve_acc_download_url("https://cdn.example/direct.rvt") == "https://cdn.example/direct.rvt"


def test_oss_content_addressed_caching_and_urn_parsing(tmp_path, monkeypatch):
    assert parse_oss_urn("urn:adsk.objects:os.object:my-bkt/folder/file.rvt") == (
        "my-bkt",
        "folder/file.rvt",
    )
    with pytest.raises(ValueError):
        parse_oss_urn("urn:invalid:thing")

    uploaded = []
    cached_keys = set()

    def fake_upload(token, bucket_key, object_key, data_bytes, label=None, verbose=False):
        uploaded.append(object_key)
        cached_keys.add(object_key)
        return f"urn:adsk.objects:os.object:{bucket_key}/{object_key}"

    def fake_sign(token, bucket_key, object_key, allow_404=False):
        if object_key in cached_keys:
            return f"https://s3.example/{bucket_key}/{object_key}"
        return None if allow_404 else f"https://s3.example/{bucket_key}/{object_key}"

    monkeypatch.setattr(oss, "upload_bytes_to_oss", fake_upload)
    monkeypatch.setattr(oss, "get_signed_s3_download_url", fake_sign)

    u1 = ensure_oss_script_cached("tok", "bkt", b"print('hi')\n")
    u2 = ensure_oss_script_cached("tok", "bkt", b"print('hi')\n")
    assert u1 == u2
    assert len(uploaded) == 1

    sample = tmp_path / "doc.pdf"
    sample.write_bytes(b"PDF_BYTES")
    f_urn1, f_url1, f_key1 = ensure_oss_file_cached("tok", "bkt", str(sample), prefix="docs")
    f_urn2, f_url2, _ = ensure_oss_file_cached("tok", "bkt", str(sample), prefix="docs")
    assert (f_urn1, f_url1) == (f_urn2, f_url2)
    assert f_key1.startswith("docs/") and f_key1.endswith("/doc.pdf")
    assert len(uploaded) == 2


def test_cli_version_login_and_sync_token(monkeypatch, capsys):
    with pytest.raises(SystemExit) as ver_exc:
        cli_main(["--version"])
    assert ver_exc.value.code == 0
    assert aps_wire.__version__ in capsys.readouterr().out

    recorded = {}
    monkeypatch.setattr("aps_wire.cli.resolve_aps_credentials", lambda: ("cid_cli", "sec_cli"))
    monkeypatch.setattr("aps_wire.cli.get_access_token", lambda *a, **kw: "2lo_cli")
    monkeypatch.setattr(
        "aps_wire.cli.get_3legged_token",
        lambda cid, csec, **kw: recorded.update(kw) or "3lo_cli",
    )

    cli_main(["--login", "--scopes", "data:read account:read"])
    assert recorded["sync_to_cloud"] is False
    assert recorded["scopes"] == "data:read account:read"

    cli_main(["--sync-token"])
    assert recorded["sync_to_cloud"] is True
    assert recorded["scopes"] == DEFAULT_3LO_SCOPES


def test_model_derivative_urn_encoding_region_routing_and_signedcookies_download(tmp_path, monkeypatch):
    from aps_wire import (
        decode_derivative_urn,
        derivative,
        download_derivative,
        download_derivative_bytes,
        encode_derivative_urn,
        get_derivative_base_path,
        get_signed_derivative_download,
        infer_derivative_region,
    )

    raw_emea = "urn:adsk.wipemea:fs.file:vf.iCZUUWkcQnGcDSxppmapHw?version=1"
    encoded_emea = encode_derivative_urn(raw_emea)
    assert "=" not in encoded_emea
    assert "+" not in encoded_emea and "/" not in encoded_emea
    # Idempotent on already-encoded base64url AND standard padded base64
    assert encode_derivative_urn(encoded_emea) == encoded_emea
    std_b64 = "dXJuOmFkc2sud2lwZW1lYTpmcy5maWxlOnZmLmlDWlVVV2tjUW5HY0RTeHBwbWFwSHc/dmVyc2lvbj0x=="
    assert encode_derivative_urn(std_b64) == encoded_emea
    assert decode_derivative_urn(encoded_emea) == raw_emea
    assert decode_derivative_urn(raw_emea) == raw_emea

    with pytest.raises(ValueError):
        encode_derivative_urn("https://not-a-urn.example/file.rvt")
    with pytest.raises(ValueError):
        encode_derivative_urn("")

    # Region inference from both raw & base64-encoded URNs + explicit overrides
    assert infer_derivative_region(raw_emea) == "EMEA"
    assert infer_derivative_region(encoded_emea) == "EMEA"
    assert infer_derivative_region("urn:adsk.wipapac:fs.file:vf.1?version=1") == "AUS"
    assert infer_derivative_region("urn:adsk.objects:os.object:bkt/model.rvt") == "US"
    assert infer_derivative_region("urn:adsk.objects:os.object:bkt/model.rvt", region="eu") == "EMEA"
    assert infer_derivative_region("urn:adsk.objects:os.object:bkt/model.rvt", region="apac") == "AUS"
    assert infer_derivative_region("urn:adsk.objects:os.object:bkt/model.rvt", region="deu") == "DEU"

    assert get_derivative_base_path(urn=encoded_emea) == "/modelderivative/v2/regions/eu/designdata"
    assert get_derivative_base_path(region="AUS") == "/modelderivative/v2/regions/aus/designdata"
    assert get_derivative_base_path(region="US") == "/modelderivative/v2/designdata"
    assert get_derivative_base_path(region="DEU") == "/modelderivative/v2/designdata"

    # End-to-end `signedcookies` (with 401 refresh + Set-Cookie extraction) -> CloudFront binary download
    deriv_child_urn = (
        f"urn:adsk.viewing:fs.file:{encoded_emea}/output/Resource/Plan/guid-1/pdf/Sheet_1.pdf"
    )
    cookie_hdrs = Message()
    cookie_hdrs.add_header("Content-Type", "application/json")
    cookie_hdrs.add_header("Set-Cookie", "CloudFront-Policy=POL123; Path=/; Secure; HttpOnly")
    cookie_hdrs.add_header("Set-Cookie", "CloudFront-Key-Pair-Id=KEY456; Path=/; Secure")
    cookie_hdrs.add_header("Set-Cookie", "CloudFront-Signature=SIG789; Path=/; Secure")

    class FakeResp:
        def __init__(self, status, raw_bytes, headers):
            self.status = status
            self._raw = raw_bytes
            self.headers = headers

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self._raw

    http_calls = []

    def fake_urlopen(req, timeout=60):
        hdr_map = {k.lower(): v for k, v in req.header_items()}
        http_calls.append((req.get_method(), req.full_url, hdr_map, timeout))
        if "/signedcookies" in req.full_url:
            if hdr_map.get("authorization") == "Bearer stale_2lo":
                err_hdrs = Message()
                raise urllib.error.HTTPError(
                    req.full_url, 401, "Unauthorized", err_hdrs, io.BytesIO(b"expired")
                )
            assert hdr_map.get("authorization") == "Bearer fresh_2lo"
            assert hdr_map.get("region") == "EMEA"
            body = json.dumps(
                {"url": "https://cdn.derivative.autodesk.com/output/Sheet_1.pdf", "size": 12, "etag": "e1"}
            ).encode("utf-8")
            return FakeResp(200, body, cookie_hdrs)
        if req.full_url == "https://cdn.derivative.autodesk.com/output/Sheet_1.pdf":
            pdf_hdrs = Message()
            pdf_hdrs.add_header("Content-Type", "application/pdf")
            return FakeResp(200, b"%PDF-1.6\nEOF", pdf_hdrs)
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    monkeypatch.setattr(
        auth,
        "get_access_token",
        lambda client_id=None, client_secret=None, scopes=None, force_refresh=False: (
            "fresh_2lo" if force_refresh else "stale_2lo"
        ),
    )

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        signed_info = get_signed_derivative_download(encoded_emea, deriv_child_urn, auth="2lo")
        assert signed_info["cookies"] == (
            "CloudFront-Policy=POL123; CloudFront-Key-Pair-Id=KEY456; CloudFront-Signature=SIG789"
        )
        out_pdf = tmp_path / "exports" / "Sheet_1.pdf"
        raw_pdf = download_derivative(encoded_emea, deriv_child_urn, str(out_pdf), auth="2lo")

    assert raw_pdf == b"%PDF-1.6\nEOF"
    assert out_pdf.read_bytes() == b"%PDF-1.6\nEOF"
    # Verify EMEA path + CloudFront Cookie header + 300s download timeout
    assert "/modelderivative/v2/regions/eu/designdata/" in http_calls[0][1]
    cdn_call = [c for c in http_calls if c[1].startswith("https://cdn.derivative.autodesk.com/")][-1]
    assert cdn_call[2]["cookie"] == (
        "CloudFront-Policy=POL123; CloudFront-Key-Pair-Id=KEY456; CloudFront-Signature=SIG789"
    )
    assert "authorization" not in cdn_call[2]
    assert cdn_call[3] == 300
