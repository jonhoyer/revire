"""
Tests for persistent configuration (`config.json`, `revit-rpc config`, `--configure`, `--save`),
token redaction, server `bind_host` separation & mandatory non-loopback auth, concurrent
`start_background_server` synchronization, connect-refused-only fallback (no cross-instance replay),
and multi-instance `/info` discovery.
"""
import io
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from revit_rpc import (
    cli,
    client as client_module,
    configure,
    discover_instances,
    exec_code,
    load_config,
    resolve_target_instance,
    save_config,
    server as server_module,
)


def _find_free_consecutive_ports(count=2, start=19200, end=19900):
    for base in range(start, end - count):
        socks = []
        ok = True
        for offset in range(count):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                try:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                except OSError:
                    pass
            try:
                s.bind(("127.0.0.1", base + offset))
                socks.append(s)
            except OSError:
                ok = False
                break
        for s in socks:
            s.close()
        if ok:
            return base
    return start


def test_persistent_config_save_load_reset_and_cli_token_redaction(tmp_path, monkeypatch):
    """Verify persistent config round-trips and redacts tokens across `config set/get/show` and `--configure`."""
    cfg_file = tmp_path / "user_config.json"
    monkeypatch.setenv("REVIT_RPC_CONFIG_PATH", str(cfg_file))
    monkeypatch.delenv("REVIT_RPC_TOKEN", raising=False)

    assert load_config(include_project_local=False) == {}

    # 1. CLI `config set` — raw token must NEVER appear in stdout
    buf = io.StringIO()
    with patch("sys.stdout", buf):
        cli.main(["config", "set", "host", "100.64.1.25"])
        cli.main(["config", "set", "bind_host", "127.0.0.1"])
        cli.main(["config", "set", "port", "9004"])
        cli.main(["config", "set", "token", "my-super-secret-token"])

    set_out = buf.getvalue()
    assert "my-super-secret-token" not in set_out
    assert "token=***" in set_out
    assert "token_set=True" in set_out

    loaded = load_config(include_project_local=False)
    assert loaded == {
        "host": "100.64.1.25",
        "bind_host": "127.0.0.1",
        "port": 9004,
        "token": "my-super-secret-token",
    }

    # 2. Verify `_resolve_endpoint` uses persisted config when no explicit args/env are given
    monkeypatch.setattr(client_module, "HOST", "127.0.0.1")
    monkeypatch.setattr(client_module, "PORT", 9001)
    base_url, tok = client_module._resolve_endpoint()
    assert base_url == "http://100.64.1.25:9004"
    assert tok == "my-super-secret-token"

    # 3. CLI `config get host` & `config get token` (redacted)
    get_buf = io.StringIO()
    with patch("sys.stdout", get_buf):
        cli.main(["config", "get", "host"])
    assert get_buf.getvalue().strip() == "100.64.1.25"

    tok_buf = io.StringIO()
    with patch("sys.stdout", tok_buf):
        cli.main(["config", "get", "token"])
    assert tok_buf.getvalue().strip() == "***"
    assert "my-super-secret-token" not in tok_buf.getvalue()

    # 4. CLI `config show` — nested `saved.token` must be redacted and `token_set` reported
    show_buf = io.StringIO()
    with patch("sys.stdout", show_buf):
        cli.main(["config", "show"])
    raw_show = show_buf.getvalue()
    assert "my-super-secret-token" not in raw_show
    parsed_show = json.loads(raw_show)
    assert parsed_show["saved"]["token"] == "***"
    assert parsed_show["token_set"] is True
    assert parsed_show["effective"]["token_set"] is True
    assert parsed_show["effective"]["bind_host"] == "127.0.0.1"

    # 5. Interactive `--configure` via CLI redacts printed summary while persisting raw token
    inputs = iter(["192.168.1.50", "9002", "updated-secret-999"])
    cfg_out = io.StringIO()
    with patch("builtins.input", lambda prompt="": next(inputs)), patch("sys.stdout", cfg_out):
        cli.main(["--configure"])
    assert "updated-secret-999" not in cfg_out.getvalue()
    assert '"token": "***"' in cfg_out.getvalue()
    assert '"token_set": true' in cfg_out.getvalue()
    assert load_config(include_project_local=False)["token"] == "updated-secret-999"

    # 6. CLI `config reset`
    with patch("sys.stdout", io.StringIO()):
        cli.main(["config", "reset"])
    assert load_config(include_project_local=False) == {}


def test_multi_server_port_autoincrement_discovery_target_and_fallback(tmp_path, monkeypatch):
    """
    Verify:
      1. Starting a second server on an occupied base port auto-increments to `base_port + 1`.
      2. `discover_instances` and `revit-rpc status` find both active instances over HTTP `/info`.
      3. `--target` selects a specific instance by port, version, or document substring.
      4. When the primary server shuts down (connection refused), the client falls back to `base_port + 1`.
    """
    cfg_file = tmp_path / "config.json"
    monkeypatch.setenv("REVIT_RPC_CONFIG_PATH", str(cfg_file))
    monkeypatch.setattr(client_module, "HOST", "127.0.0.1")
    monkeypatch.setattr(client_module, "PORT", 9001)
    client_module._autodetected_port_by_host.clear()

    base_port = _find_free_consecutive_ports(2)
    httpd1 = None
    httpd2 = None

    try:
        httpd1, _, port1 = server_module._bind_http_server("127.0.0.1", base_port, auto_increment=True)
        httpd2, _, port2 = server_module._bind_http_server("127.0.0.1", port1, auto_increment=True)

        assert port1 == base_port
        assert port2 == port1 + 1

        t1 = threading.Thread(target=httpd1.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t2 = threading.Thread(target=httpd2.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t1.start()
        t2.start()
        time.sleep(0.15)

        monkeypatch.setitem(server_module._host_metadata, "version", "2025")
        monkeypatch.setitem(server_module._host_metadata, "document", "Hospital_Central.rvt")

        instances = discover_instances(host="127.0.0.1", start_port=base_port, count=4)
        discovered_ports = [inst["port"] for inst in instances]
        assert discovered_ports == [port1, port2]
        assert instances[0]["service"] == "revit-rpc"
        assert instances[0]["version"] == "2025"
        assert instances[0]["document"] == "Hospital_Central.rvt"

        status_buf = io.StringIO()
        with patch("sys.stdout", status_buf):
            cli.main(["status", "--host", "127.0.0.1", "--port", str(port1)])
        assert f"127.0.0.1:{port1}" in status_buf.getvalue()
        assert "Hospital_Central.rvt" in status_buf.getvalue()

        assert resolve_target_instance(str(port2), host="127.0.0.1", start_port=base_port, count=4) == port2
        assert resolve_target_instance("2025", host="127.0.0.1", start_port=base_port, count=4) == port1
        assert resolve_target_instance("Hospital", host="127.0.0.1", start_port=base_port, count=4) == port1

        save_config({"host": "127.0.0.1", "port": port1})
        httpd1.shutdown()
        httpd1.server_close()
        httpd1 = None
        time.sleep(0.1)

        with patch.object(
            server_module,
            "_dispatch",
            return_value={"status": "success", "result": 42, "stdout": "", "stderr": ""},
        ):
            post_res = client_module._post("/exec", {"code": "21 * 2"}, stream=False)
            assert post_res == 42
            assert client_module._autodetected_port_by_host.get("127.0.0.1") == port2
    finally:
        if httpd1 is not None:
            httpd1.shutdown()
            httpd1.server_close()
        if httpd2 is not None:
            httpd2.shutdown()
            httpd2.server_close()
        client_module._autodetected_port_by_host.clear()


def test_no_cross_instance_replay_on_timeout_or_connection_reset(tmp_path, monkeypatch):
    """
    Count outgoing execution requests in `client._post` (Issue 2.1):
      - `ConnectionRefusedError` may trigger discovery and retry on a live port.
      - `TimeoutError` and `ConnectionResetError` send ONLY 1 execution request and never replay.
    """
    cfg_file = tmp_path / "replay_cfg.json"
    monkeypatch.setenv("REVIT_RPC_CONFIG_PATH", str(cfg_file))
    save_config({"host": "127.0.0.1", "port": 19310})
    client_module._autodetected_port_by_host.clear()

    calls = []

    class FakeResp:
        headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"status": "success", "result": "ok", "stdout": "", "stderr": ""}'

    # 1. Definite ConnectionRefusedError -> triggers discovery and sends 2 requests (19310 -> 19311)
    def refused_then_ok(base_url, path, body, headers, timeout):
        calls.append((base_url, path))
        if base_url.endswith(":19310"):
            raise urllib.error.URLError(ConnectionRefusedError(10061, "Connection refused"))
        return FakeResp()

    with patch.object(client_module, "_open_rpc_request", side_effect=refused_then_ok), patch.object(
        client_module, "discover_instances", return_value=[{"port": 19311}]
    ) as disc_mock:
        assert client_module._post("/exec", {"code": "1+1"}, stream=False) == "ok"
        assert len(calls) == 2
        assert disc_mock.call_count == 1

    # 2. TimeoutError after submission -> sends strictly 1 execution request and zero discovery calls!
    calls.clear()
    client_module._autodetected_port_by_host.clear()

    def timeout_mid_flight(base_url, path, body, headers, timeout):
        calls.append((base_url, path))
        raise TimeoutError("Read timed out after server accepted request")

    with patch.object(client_module, "_open_rpc_request", side_effect=timeout_mid_flight), patch.object(
        client_module, "discover_instances", return_value=[{"port": 19311}]
    ) as disc_mock:
        with pytest.raises(TimeoutError):
            client_module._post("/exec", {"code": "mutate_model()"}, stream=False)
        assert len(calls) == 1
        assert disc_mock.call_count == 0

    # 3. ConnectionResetError after submission -> sends strictly 1 execution request and zero discovery calls!
    calls.clear()

    def reset_mid_flight(base_url, path, body, headers, timeout):
        calls.append((base_url, path))
        raise ConnectionResetError(10054, "Connection reset by peer")

    with patch.object(client_module, "_open_rpc_request", side_effect=reset_mid_flight), patch.object(
        client_module, "discover_instances", return_value=[{"port": 19311}]
    ) as disc_mock:
        with pytest.raises(ConnectionResetError):
            client_module._post("/call", {"file": "edit.py"}, stream=False)
        assert len(calls) == 1
        assert disc_mock.call_count == 0


def test_wildcard_host_normalization_in_client(tmp_path, monkeypatch):
    """Verify server wildcard bind hosts (`0.0.0.0`, `::`) normalize to loopback on client connect."""
    cfg_file = tmp_path / "wildcard_config.json"
    monkeypatch.setenv("REVIT_RPC_CONFIG_PATH", str(cfg_file))
    monkeypatch.setattr(client_module, "HOST", "127.0.0.1")
    monkeypatch.setattr(client_module, "PORT", 9001)

    save_config({"host": "0.0.0.0", "port": 9235})
    base_url, _ = client_module._resolve_endpoint()
    assert base_url == "http://127.0.0.1:9235"
    assert client_module._is_remote_endpoint() is False

    save_config({"host": "::", "port": 9236})
    base_url_v6, _ = client_module._resolve_endpoint()
    assert base_url_v6 == "http://[::1]:9236"
    assert client_module._is_remote_endpoint() is False


def test_live_bind_host_separation_mandatory_lan_auth_token_rotation_and_fallback(tmp_path, monkeypatch, capsys):
    """
    Exercise Issue 3 acceptance criteria on a live server:
      1. Changing client-only `host` does NOT rebind or disturb the local server.
      2. Setting `bind_host` to `0.0.0.0` without a token refuses non-loopback bind and stays on `127.0.0.1`.
      3. Setting `bind_host` to `0.0.0.0` WITH a token binds `0.0.0.0` and requires Bearer auth.
      4. Rotating the token immediately invalidates the old token and accepts the new one.
      5. Removing the token immediately rejects requests (`401`) on `0.0.0.0` and falls back to `127.0.0.1`.
      6. If loopback fallback rebind fails, the non-loopback listener keeps authentication in force (`401`).
    """
    cfg_file = tmp_path / "live_config.json"
    monkeypatch.setenv("REVIT_RPC_CONFIG_PATH", str(cfg_file))
    monkeypatch.delenv("REVIT_RPC_BIND_HOST", raising=False)
    monkeypatch.delenv("REVIT_RPC_TOKEN", raising=False)
    monkeypatch.setattr(client_module, "HOST", "127.0.0.1")
    monkeypatch.setattr(client_module, "PORT", 9001)
    monkeypatch.setattr(server_module, "CONFIG_WATCH_INTERVAL", 0.05)
    monkeypatch.setattr(server_module, "_server_token", None)
    server_module._stop_server.clear()

    base_port = _find_free_consecutive_ports(3, start=19480)
    save_config({"host": "127.0.0.1", "port": base_port})

    stop_evt = threading.Event()
    ready_evt = threading.Event()
    t = threading.Thread(
        target=server_module._serve,
        kwargs={
            "auto_increment": False,
            "stop_event": stop_evt,
            "poll_interval": 0.04,
            "ready_event": ready_evt,
        },
        daemon=True,
    )
    t.start()
    assert ready_evt.wait(timeout=3.0)

    def http_status(port, token=None):
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(f"http://127.0.0.1:{port}/info", headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                return resp.status
        except urllib.error.HTTPError as e:
            return e.code
        except (urllib.error.URLError, OSError):
            return None

    def wait_until(pred, timeout_s=3.0):
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if pred():
                return True
            time.sleep(0.04)
        return False

    try:
        assert server_module._httpd.server_address == ("127.0.0.1", base_port)
        initial_httpd = server_module._httpd

        # 1. Client-only `host` change must NOT rebind the local server!
        with patch("sys.stdout", io.StringIO()):
            cli.main(["config", "set", "host", "192.0.2.1"])
        time.sleep(0.18)
        assert server_module._httpd is initial_httpd
        assert server_module._httpd.server_address == ("127.0.0.1", base_port)
        assert http_status(base_port) == 200

        # 2. Setting `bind_host` to `0.0.0.0` WITHOUT a token refuses non-loopback bind and stays on 127.0.0.1
        with patch("sys.stdout", io.StringIO()):
            cli.main(["config", "set", "bind_host", "0.0.0.0"])
        time.sleep(0.18)
        assert server_module._httpd.server_address == ("127.0.0.1", base_port)
        err_text = capsys.readouterr().err
        assert "Refusing to bind Revit RPC server on non-loopback address 0.0.0.0" in err_text

        # 3. Adding a Bearer token allows `0.0.0.0` bind and enforces auth
        with patch("sys.stdout", io.StringIO()):
            cli.main(["config", "set", "host", "127.0.0.1"])
            cli.main(["config", "set", "token", "lan-secret-alpha"])
        assert wait_until(
            lambda: server_module._httpd is not None
            and server_module._httpd.server_address == ("0.0.0.0", base_port)
        )
        assert http_status(base_port, token=None) == 401
        assert http_status(base_port, token="wrong") == 401
        assert http_status(base_port, token="lan-secret-alpha") == 200

        # 4. Token rotation on live non-loopback listener takes effect immediately
        with patch("sys.stdout", io.StringIO()):
            cli.main(["config", "set", "token", "lan-secret-beta"])
        assert http_status(base_port, token="lan-secret-alpha") == 401
        assert http_status(base_port, token="lan-secret-beta") == 200

        # 5. Simulate fallback failure first: block 127.0.0.1 bind when token is cleared -> 0.0.0.0 must STILL return 401!
        real_bind = server_module._bind_http_server

        def fail_loopback_bind(host=None, port=None, **kw):
            if host == "127.0.0.1":
                raise OSError("Simulated loopback fallback bind failure")
            return real_bind(host=host, port=port, **kw)

        with patch.object(server_module, "_bind_http_server", side_effect=fail_loopback_bind):
            with patch("sys.stdout", io.StringIO()):
                cli.main(["config", "set", "token", ""])
            # Immediately and after attempted fallback recovery, unauthenticated requests are rejected (401)!
            assert wait_until(lambda: http_status(base_port, token=None) == 401)
            time.sleep(0.15)
            assert wait_until(
                lambda: server_module._httpd is not None and http_status(base_port, token=None) == 401
            )
            assert http_status(base_port, token="lan-secret-beta") == 401

        # 6. Now restore token -> `0.0.0.0` accepts new token, then remove token cleanly -> falls back to `127.0.0.1`!
        with patch("sys.stdout", io.StringIO()):
            cli.main(["config", "set", "token", "lan-secret-gamma"])
        assert wait_until(lambda: http_status(base_port, token="lan-secret-gamma") == 200)

        with patch("sys.stdout", io.StringIO()):
            cli.main(["config", "set", "token", ""])
        assert wait_until(
            lambda: server_module._httpd is not None
            and server_module._httpd.server_address == ("127.0.0.1", base_port)
        )
        assert http_status(base_port, token=None) == 200
    finally:
        stop_evt.set()
        t.join(timeout=2.0)


def test_concurrent_start_background_server_shares_single_listener_and_retries_after_bind_failure(
    tmp_path, monkeypatch, capsys
):
    """
    Verify `start_background_server` (Issue 3.2):
      - Exposes initial bind failure (`returns False`, logs to `stderr`) and permits a subsequent retry.
      - Concurrent startup calls before initial bind finishes share 1 listener and 1 set of event registrations.
    """
    monkeypatch.setenv("REVIT_RPC_CONFIG_PATH", str(tmp_path / "bg_cfg.json"))
    monkeypatch.setattr(server_module, "REVIT_API_AVAILABLE", True)

    server_module._cleanup_server()

    class FakeEventHook:
        def __init__(self):
            self.handlers = []

        def __iadd__(self, handler):
            self.handlers.append(handler)
            return self

        def __isub__(self, handler):
            if handler in self.handlers:
                self.handlers.remove(handler)
            return self

    fake_app = SimpleNamespace(
        VersionNumber="2026",
        Documents=SimpleNamespace(Size=0),
        DocumentOpened=FakeEventHook(),
        DocumentClosed=FakeEventHook(),
        FailuresProcessing=FakeEventHook(),
    )
    fake_uiapp = SimpleNamespace(
        Application=fake_app,
        ActiveUIDocument=None,
        ApplicationClosing=FakeEventHook(),
        ViewActivated=FakeEventHook(),
    )

    ext_create_calls = []

    def fake_ext_create(handler):
        ext_create_calls.append(handler)
        return SimpleNamespace(Raise=lambda: None, Dispose=lambda: None)

    monkeypatch.setattr(server_module, "ExternalEvent", SimpleNamespace(Create=fake_ext_create))

    base_port = _find_free_consecutive_ports(2, start=19620)
    real_bind = server_module._bind_http_server

    try:
        # 1. Initial bind failure returns False, logs to stderr, and leaves server retryable
        with patch.object(server_module, "_bind_http_server", side_effect=OSError("Port blocked")):
            ok_fail = server_module.start_background_server(
                fake_uiapp, host="127.0.0.1", port=base_port, auto_increment=False
            )
        assert ok_fail is False
        assert "Failed to bind Revit RPC server" in capsys.readouterr().err
        assert server_module._httpd is None

        # 2. Two concurrent calls before initial bind completes share ONE listener and ONE event registration!
        bind_calls = []

        def slow_bind(host=None, port=None, **kw):
            bind_calls.append((host, port))
            time.sleep(0.15)
            return real_bind(host=host, port=port, **kw)

        results = [None, None]
        with patch.object(server_module, "_bind_http_server", side_effect=slow_bind):
            def caller(idx):
                results[idx] = server_module.start_background_server(
                    fake_uiapp, host="127.0.0.1", port=base_port, auto_increment=True
                )

            c1 = threading.Thread(target=caller, args=(0,))
            c2 = threading.Thread(target=caller, args=(1,))
            c1.start()
            time.sleep(0.02)
            c2.start()
            c1.join(timeout=3.0)
            c2.join(timeout=3.0)

        assert results == [True, True]
        assert len(bind_calls) == 1
        assert len(ext_create_calls) == 1
        assert len(fake_uiapp.ApplicationClosing.handlers) == 1
        assert len(fake_uiapp.ViewActivated.handlers) == 1
        assert len(fake_app.DocumentOpened.handlers) == 1
        assert len(fake_app.FailuresProcessing.handlers) == 1
    finally:
        server_module._cleanup_server()
