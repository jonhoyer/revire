"""
Tests for persistent configuration (`config.json`, `revit-rpc config`, `--configure`, `--save`),
server port auto-increment across multiple Revit instances, and cross-machine HTTP `/info`
autodetection (`discover_instances`, `revit-rpc status`, `--target`, and closed-port fallback).
"""
import io
import json
import threading
import time
from unittest.mock import patch

import pytest

from revit_rpc import (
    cli,
    client as client_module,
    configure,
    discover_instances,
    exec_code,
    load_config,
    reset_config,
    resolve_target_instance,
    save_config,
    server as server_module,
)


def test_persistent_config_save_load_reset_and_cli(tmp_path, monkeypatch):
    """Verify persistent config round-trips via Python API and CLI subcommands."""
    cfg_file = tmp_path / "user_config.json"
    monkeypatch.setenv("REVIT_RPC_CONFIG_PATH", str(cfg_file))

    assert load_config(include_project_local=False) == {}

    # 1. CLI `config set`
    buf = io.StringIO()
    with patch("sys.stdout", buf):
        cli.main(["config", "set", "host", "100.64.1.25"])
        cli.main(["config", "set", "port", "9004"])
        cli.main(["config", "set", "token", "my-secret"])

    loaded = load_config(include_project_local=False)
    assert loaded == {
        "host": "100.64.1.25",
        "port": 9004,
        "token": "my-secret",
    }

    # 2. Verify `_resolve_endpoint` uses persisted config when no explicit args/env are given
    monkeypatch.setattr(client_module, "HOST", "127.0.0.1")
    monkeypatch.setattr(client_module, "PORT", 9001)
    base_url, tok = client_module._resolve_endpoint()
    assert base_url == "http://100.64.1.25:9004"
    assert tok == "my-secret"

    # 3. CLI `config get host`
    get_buf = io.StringIO()
    with patch("sys.stdout", get_buf):
        cli.main(["config", "get", "host"])
    assert get_buf.getvalue().strip() == "100.64.1.25"

    # 4. Interactive `--configure`
    inputs = iter(["192.168.1.50", "9002", "updated-token"])
    with patch("builtins.input", lambda prompt="": next(inputs)):
        saved, _ = configure(interactive=True)
    assert saved["host"] == "192.168.1.50"
    assert saved["port"] == 9002
    assert saved["token"] == "updated-token"

    # 5. CLI `config reset`
    with patch("sys.stdout", io.StringIO()):
        cli.main(["config", "reset"])
    assert load_config(include_project_local=False) == {}


def _find_free_consecutive_ports(count=2, start=19200, end=19900):
    import socket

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


def test_multi_server_port_autoincrement_discovery_target_and_fallback(tmp_path, monkeypatch):
    """
    Verify:
      1. Starting a second server on an occupied base port auto-increments to `base_port + 1`.
      2. `discover_instances` and `revit-rpc status` find both active instances over HTTP `/info`.
      3. `--target` selects a specific instance by port, version, or document substring.
      4. When the primary server shuts down, the client automatically falls back to `base_port + 1`.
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
        # Second server requested on the same base_port must auto-increment to port1 + 1!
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

        # Discover both active instances concurrently over HTTP `/info`
        instances = discover_instances(host="127.0.0.1", start_port=base_port, count=4)
        discovered_ports = [inst["port"] for inst in instances]
        assert discovered_ports == [port1, port2]
        assert instances[0]["service"] == "revit-rpc"
        assert instances[0]["version"] == "2025"
        assert instances[0]["document"] == "Hospital_Central.rvt"

        # Verify `revit-rpc status` output
        status_buf = io.StringIO()
        with patch("sys.stdout", status_buf):
            cli.main(["status", "--host", "127.0.0.1", "--port", str(port1)])
        assert f"127.0.0.1:{port1}" in status_buf.getvalue()
        assert "Hospital_Central.rvt" in status_buf.getvalue()

        # Verify `resolve_target_instance` matches by port, version, and document substring
        assert resolve_target_instance(str(port2), host="127.0.0.1", start_port=base_port, count=4) == port2
        assert resolve_target_instance("2025", host="127.0.0.1", start_port=base_port, count=4) == port1
        assert resolve_target_instance("Hospital", host="127.0.0.1", start_port=base_port, count=4) == port1

        # Save base_port (9210) in persistent config, then shut down server #1 (9210)
        save_config({"host": "127.0.0.1", "port": port1})
        httpd1.shutdown()
        httpd1.server_close()
        httpd1 = None
        time.sleep(0.1)

        # Client configured for 9210 should automatically discover and fall back to 9211!
        # Wait: let's patch server_module._dispatch so /exec returns immediately without needing Revit UI thread
        with patch.object(
            server_module,
            "_dispatch",
            return_value={"status": "success", "result": 42, "stdout": "", "stderr": ""},
        ):
            res = exec_code("21 * 2", stream=False) if "stream" in exec_code.__code__.co_varnames else None
            # `exec_code` uses streaming NDJSON by default; let's test via `_post` or full `_run_job`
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


def test_live_dynamic_port_token_and_multi_session_hot_rebind(tmp_path, monkeypatch):
    """
    Verify running Revit RPC server session(s) automatically detect `config.json` edits made
    via CLI (`revit-rpc config set ...`) and hot-rebind without restarting Revit:
      1. Two concurrent sessions bind `9240` and `9241` from initial config.
      2. `revit-rpc config set port 9250` migrates both live sessions to `9250` and `9251` and closes `9240`/`9241`.
      3. `revit-rpc config set token <secret>` enforces Bearer auth live without a rebind.
      4. Setting a non-local IP (`192.0.2.1`) rolls back cleanly so local sessions remain reachable.
    """
    cfg_file = tmp_path / "live_config.json"
    monkeypatch.setenv("REVIT_RPC_CONFIG_PATH", str(cfg_file))
    monkeypatch.setattr(client_module, "HOST", "127.0.0.1")
    monkeypatch.setattr(client_module, "PORT", 9001)
    monkeypatch.setattr(server_module, "CONFIG_WATCH_INTERVAL", 0.05)
    server_module._stop_server.clear()

    save_config({"host": "127.0.0.1", "port": 9240})

    stop_evt = threading.Event()
    t1 = threading.Thread(
        target=server_module._serve,
        kwargs={"auto_increment": True, "stop_event": stop_evt, "poll_interval": 0.05},
        daemon=True,
    )
    t2 = threading.Thread(
        target=server_module._serve,
        kwargs={"auto_increment": True, "stop_event": stop_evt, "poll_interval": 0.05},
        daemon=True,
    )
    t1.start()
    time.sleep(0.08)
    t2.start()

    def wait_for_ports(expected_ports, start_port, token=None, timeout_s=3.0):
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            found = [
                i["port"]
                for i in discover_instances(host="127.0.0.1", start_port=start_port, count=4, token=token, timeout=0.15)
            ]
            if found == expected_ports:
                return True
            time.sleep(0.05)
        return False

    try:
        assert wait_for_ports([9240, 9241], start_port=9240)

        # 1. Dynamically change port via CLI -> both running sessions hot-rebind to 9250 & 9251
        with patch("sys.stdout", io.StringIO()):
            cli.main(["config", "set", "port", "9250"])

        assert wait_for_ports([9250, 9251], start_port=9250)
        assert client_module.probe_instance("127.0.0.1", 9240, timeout=0.1) is None
        assert client_module.probe_instance("127.0.0.1", 9241, timeout=0.1) is None
        assert exec_code("20 + 22") == 42

        # 2. Dynamically set Bearer token via CLI -> enforced live without socket restart
        with patch("sys.stdout", io.StringIO()):
            cli.main(["config", "set", "token", "hot-secret-xyz"])
        time.sleep(0.15)

        assert client_module.probe_instance("127.0.0.1", 9250, token=None, timeout=0.15) is None
        assert client_module.probe_instance("127.0.0.1", 9250, token="hot-secret-xyz", timeout=0.15) is not None
        assert exec_code("100 + 23") == 123

        # 3. Setting a non-local remote IP (TEST-NET-1 `192.0.2.1`) rolls back cleanly to 127.0.0.1:9250/9251
        with patch("sys.stdout", io.StringIO()):
            cli.main(["config", "set", "host", "192.0.2.1"])
        time.sleep(0.25)

        assert client_module.probe_instance("127.0.0.1", 9250, token="hot-secret-xyz", timeout=0.15) is not None
        assert client_module.probe_instance("127.0.0.1", 9251, token="hot-secret-xyz", timeout=0.15) is not None

        # 4. Switching back to 127.0.0.1 on a new port 9260 migrates cleanly again
        with patch("sys.stdout", io.StringIO()):
            cli.main(["config", "set", "host", "127.0.0.1"])
            cli.main(["config", "set", "port", "9260"])

        assert wait_for_ports([9260, 9261], start_port=9260, token="hot-secret-xyz")
    finally:
        stop_evt.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)

