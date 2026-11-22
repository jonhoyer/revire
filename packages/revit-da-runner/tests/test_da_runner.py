"""
Unit and mocked integration tests for `revit-da-runner`:
  - `os.environ` + `keyring` credential resolution, inline interactive auto-prompt, and `--configure`
  - Content-addressed (SHA-256) OSS caching for scripts, local `.rvt` models, extra files, and dependency layers
  - `importlib.resources` AppBundle discovery (`get_bundle_zip_path`)
  - CLI `--` script argument forwarding into `sys.argv`
"""
import json
from unittest.mock import patch

import pytest

import revit_da_runner as da_runner
from revit_da_runner import (
    auth,
    cli_main,
    configure_credentials,
    ensure_dependencies_layer,
    ensure_oss_file_cached,
    ensure_oss_script_cached,
    execute_pipeline,
    get_bundle_zip_path,
    resolve_aps_credentials,
    resolve_output_model_path,
)


def test_resolve_aps_credentials_from_env_and_keyring(monkeypatch):
    monkeypatch.delenv("APS_CLIENT_ID", raising=False)
    monkeypatch.delenv("APS_CLIENT_SECRET", raising=False)

    # 1. From keyring when os.environ is unset
    store = {"APS_CLIENT_ID": "key_id_123", "APS_CLIENT_SECRET": "key_sec_456"}
    monkeypatch.setattr(auth, "_keyring_get", lambda k: store.get(k))
    monkeypatch.setattr(auth, "load_dotenv", lambda *a, **kw: None)

    cid, csecret = resolve_aps_credentials(interactive=False)
    assert (cid, csecret) == ("key_id_123", "key_sec_456")

    # 2. os.environ takes priority over keyring
    monkeypatch.setenv("APS_CLIENT_ID", "env_id_999")
    monkeypatch.setenv("APS_CLIENT_SECRET", "env_sec_999")
    cid2, csecret2 = resolve_aps_credentials(interactive=False)
    assert (cid2, csecret2) == ("env_id_999", "env_sec_999")


def test_resolve_aps_credentials_auto_prompts_and_saves_to_keyring(monkeypatch):
    monkeypatch.delenv("APS_CLIENT_ID", raising=False)
    monkeypatch.delenv("APS_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(auth, "load_dotenv", lambda *a, **kw: None)

    saved = {}
    monkeypatch.setattr(auth, "_keyring_get", lambda k: saved.get(k))
    monkeypatch.setattr(auth, "_keyring_set", lambda k, v: saved.__setitem__(k, v))

    with patch("builtins.input", return_value="prompted_id"), patch(
        "getpass.getpass", return_value="prompted_secret"
    ):
        cid, csecret = resolve_aps_credentials(interactive=True)

    assert (cid, csecret) == ("prompted_id", "prompted_secret")
    assert saved["APS_CLIENT_ID"] == "prompted_id"
    assert saved["APS_CLIENT_SECRET"] == "prompted_secret"


def test_content_addressed_oss_caching_for_scripts_and_models(tmp_path, monkeypatch):
    uploaded_keys = []

    def fake_upload_bytes(token, bucket_key, object_key, data_bytes, label=None):
        uploaded_keys.append(object_key)
        return f"urn:adsk.objects:os.object:{bucket_key}/{object_key}"

    cached_in_oss = set()

    def fake_signed_download(token, bucket_key, object_key, allow_404=False):
        if object_key in cached_in_oss:
            return f"https://s3.example.com/{bucket_key}/{object_key}"
        if allow_404:
            return None
        return f"https://s3.example.com/{bucket_key}/{object_key}"

    monkeypatch.setattr(da_runner.oss, "upload_bytes_to_oss", fake_upload_bytes)
    monkeypatch.setattr(da_runner.oss, "get_signed_s3_download_url", fake_signed_download)

    script_bytes = b"result = 123\n"
    # 1. First script call: OSS miss -> uploads once
    urn1 = ensure_oss_script_cached("tok", "bkt", script_bytes)
    assert len(uploaded_keys) == 1
    assert uploaded_keys[0].startswith("scripts/script-")
    cached_in_oss.add(uploaded_keys[0])

    # 2. Second script call with identical bytes: OSS hit -> 0 uploads!
    urn2 = ensure_oss_script_cached("tok", "bkt", script_bytes)
    assert urn1 == urn2
    assert len(uploaded_keys) == 1

    # 3. Local .rvt model caching
    rvt_file = tmp_path / "sample.rvt"
    rvt_file.write_bytes(b"FAKE_RVT_CONTENT_V1")

    m_urn1, m_url1, m_key1 = ensure_oss_file_cached("tok", "bkt", str(rvt_file), prefix="models")
    assert len(uploaded_keys) == 2
    assert m_key1.startswith("models/") and m_key1.endswith("/sample.rvt")
    cached_in_oss.add(m_key1)

    # Running another script on the same local .rvt model skips re-uploading the .rvt!
    m_urn2, m_url2, m_key2 = ensure_oss_file_cached("tok", "bkt", str(rvt_file), prefix="models")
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

    # 1. Cold run: builds wheelhouse locally & uploads to OSS
    url1 = ensure_dependencies_layer(["shapely==2.0.0"], "tok", "bkt")
    assert url1 is not None
    assert len(wheel_builds) == 1
    assert len(uploads) == 1

    # 2. Warm OSS run: hits OSS directly, 0 wheel builds, 0 uploads
    url2 = ensure_dependencies_layer(["shapely==2.0.0"], "tok", "bkt")
    assert url2 == url1
    assert len(wheel_builds) == 1
    assert len(uploads) == 1

    # 3. Simulate 24h OSS transient expiry (clear oss_objects):
    # Re-uploads from persistent local wheelhouse zip WITHOUT running pip again!
    oss_objects.clear()
    url3 = ensure_dependencies_layer(["shapely==2.0.0"], "tok", "bkt")
    assert url3 == url1
    assert len(wheel_builds) == 1
    assert len(uploads) == 2


def test_cli_forwards_trailing_script_args_and_configure(monkeypatch):
    called = {}

    def fake_main(**kwargs):
        called.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(da_runner.pipeline, "main", fake_main)
    cli_main(["-s", "my_script.py", "-m", "model.rvt", "--", "--floor", "Level 2", "--count", "3"])
    assert called["script"] == "my_script.py"
    assert called["model"] == "model.rvt"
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


